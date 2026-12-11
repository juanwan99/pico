#!/usr/bin/env python3
"""Fault-injecting relay in front of New API, for pico#1336 only (throwaway stacks).

    python3 scripts/pico-fault-upstream.py --listen 127.0.0.1:18807 \
        --target http://127.0.0.1:3000 --state <dir>/fault.json --log <dir>/fault.jsonl

Every request is forwarded to --target unchanged, except: when the state file says
{"mode": "502" | "429" | "suspended" | "empty" | "timeout", "head": "<model id>"} and the request body's
"model" is that head model, the relay answers with that failure instead (the same
body shapes New API sends). Other models pass through, so the backup can answer.
The state file is re-read per request, so the check flips modes without a restart.
Optional state: skip_first=0, inject_count=0 (<=0 means continuous),
match_any_model=false (or head="*"), reset_token="", timeout_s=120.
Changing reset_token resets matched/injected counts; other state edits retain them.
Pico recognises New API by "127.0.0.1:3000" in DEEPSEEK_BASE_URL, so the stack points
at http://127.0.0.1:<port>/127.0.0.1:3000/v1 (same code path as live); the relay drops
that path prefix before forwarding.
Stdlib only; one line per request goes to --log.

Script mode (pico#1597, replay tests): ``--script <scenario dir>`` forwards nothing.
Each POST to .../chat/completions consumes the next line of ``<dir>/script.jsonl``:

    {"kind": "text", "text": "..."}                    answer text, finish "stop"
    {"kind": "tool", "calls": [{"name": "...", "arguments": {...}}], "text": "..."}
    {"kind": "tool_call_cut", "calls": [{"name": "...", "arguments": {...}}]}
                                                        tool-call arguments, then drop;
                                                        optional cut_at picks the character position
    {"kind": "empty"}                                  200, no content (same body as mode empty)
    {"kind": "status", "status": 503}                  SCRIPT_STATUS: 403 / 429 / 500 / 502 / 503
    {"kind": "cut_before_first"}                       200 head, then the connection drops
    {"kind": "cut_after_first", "text": "..."}         one content chunk, then the connection drops
    {"kind": "headers_only", "hold_s": 30}             200 head, no data until hold_s or hang-up

Any line may add ``delay_s`` (slow answer: wait before the head) and ``usage``
({"prompt_tokens", "completion_tokens"}; default 100 / 10, 0 for empty). Streams are
chunked like New API, so a drop is an incomplete body, not a clean end. A request
after the last line gets 500 and is recorded; ``problems()`` reports that (脚本用完)
and lines left unused (脚本没用完).
"""

from __future__ import annotations

import argparse
import json
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FAULTS: dict[str, tuple[int, dict]] = {
    "502": (502, {"error": {"message": "upstream 502: bad gateway", "type": "new_api_error", "code": "bad_response_status_code"}}),
    "429": (429, {"error": {"message": "当前分组上游负载已饱和，请稍后再试", "type": "new_api_error", "code": "rate_limit_exceeded"}}),
    "suspended": (403, {"error": {"message": "API密钥已被暂停，请联系管理员", "type": "permission_error", "param": "", "code": ""}}),
}
PREFIX = "/127.0.0.1:3000"
HOP = {"host", "content-length", "connection", "transfer-encoding", "keep-alive", "accept-encoding"}


SCRIPT_KINDS = frozenset({"text", "tool", "empty", "status", "cut_before_first",
                          "cut_after_first", "headers_only", "tool_call_cut"})
SCRIPT_KEYS = frozenset({"kind", "text", "calls", "status", "delay_s", "hold_s", "usage", "cut_at", "note"})
# Script mode only (the state-file modes keep FAULTS as it was): the FAULTS bodies + 500 / 503.
SCRIPT_STATUS: dict[int, dict] = {status: body for status, body in FAULTS.values()} | {
    code: {"error": {"message": f"upstream {code}: {text}", "type": "new_api_error", "code": "bad_response_status_code"}}
    for code, text in ((500, "internal server error"), (503, "service unavailable"))}
SCRIPT_USAGE = {"prompt_tokens": 100, "completion_tokens": 10}


def load_script(path) -> list[dict]:
    """script.jsonl -> one step per model call; a bad line fails before any request."""
    path = Path(path)
    steps = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        step = json.loads(raw)
        if not isinstance(step, dict) or step.get("kind") not in SCRIPT_KINDS:
            raise ValueError(f"{path.name}:{n}: kind must be one of {sorted(SCRIPT_KINDS)}")
        if unknown := set(step) - SCRIPT_KEYS:
            raise ValueError(f"{path.name}:{n}: unknown keys {sorted(unknown)}")
        if step["kind"] == "status" and step.get("status") not in SCRIPT_STATUS:
            raise ValueError(f"{path.name}:{n}: status must be one of {sorted(SCRIPT_STATUS)}")
        if step["kind"] == "tool" and not step.get("calls"):
            raise ValueError(f"{path.name}:{n}: tool needs calls")
        steps.append(step)
    return steps


def _sse(model: str, line: int, delta: dict | None = None, finish: str | None = None,
         usage: dict | None = None) -> str:
    """One chat.completion.chunk; ids and created are fixed so replays are byte-identical."""
    choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    payload = {"id": f"chatcmpl-replay-{line}", "object": "chat.completion.chunk",
               "created": 0, "model": model, "choices": choices}
    if usage is not None:
        payload["usage"] = usage
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def make_server(host, port, target, state_path, log_path, *, script=None) -> ThreadingHTTPServer:
    """Build a local relay; port=0 lets tests bind a free port without a race.

    ``script`` (a scenario dir) switches to script mode: target and state are unused.
    """
    steps = load_script(Path(script) / "script.jsonl") if script is not None else None
    target = (target or "").rstrip("/")
    state_path = Path(state_path) if state_path else None
    log_path = Path(log_path)
    lock, stopping = threading.Lock(), threading.Event()
    request_seq = matched_seq = injected_count = 0
    reset_token = ""
    script_used = script_over = script_stray = 0

    class Server(ThreadingHTTPServer):
        def shutdown(self):
            stopping.set()
            super().shutdown()

        def server_close(self):
            stopping.set()
            super().server_close()

        def problems(self) -> list[str]:
            """Script mode: what did not go by the script (empty = every line used once)."""
            if steps is None:
                return []
            with lock:
                out = []
                if script_over:
                    out.append(f"脚本用完：脚本共 {len(steps)} 行，之后又来了 {script_over} 次模型调用")
                if script_used < len(steps):
                    out.append(f"脚本没用完：脚本共 {len(steps)} 行，只用了 {script_used} 行")
                if script_stray:
                    out.append(f"脚本外请求 {script_stray} 次（不是 POST chat/completions）")
                return out

    def state() -> dict | None:
        if state_path is None:
            return None
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # swallow-ok: forward this request without changing case state
            return None

    def log(row: dict) -> None:
        with lock, log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(time.time(), 3), **row}, ensure_ascii=False) + "\n")

    class Relay(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a) -> None:
            return

        def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _timeout(self, seconds: float) -> bool:
            deadline = time.monotonic() + seconds
            while not stopping.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return True
                ready, _, _ = select.select([self.connection], [], [], min(remaining, 0.05))
                if ready and not self.connection.recv(1, socket.MSG_PEEK):
                    log({**self.row, "action": "client_closed"})
                    return False
            log({**self.row, "action": "server_stopped"})
            return False

        def _empty(self, stream: bool) -> None:
            usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            if stream and "/responses" in self.path:
                response = {"id": "resp_empty", "status": "completed", "output": [],
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}}
                payload = {"type": "response.completed", "response": response}
                body = "event: response.completed\ndata: " + json.dumps(payload) + "\n\n"
            elif stream and "/chat/completions" in self.path:
                payload = {"id": "chatcmpl_empty", "object": "chat.completion.chunk",
                           "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                           "usage": usage}
                body = "data: " + json.dumps(payload) + "\n\ndata: [DONE]\n\n"
            else:
                payload = {"choices": [{"message": {"role": "assistant", "content": ""},
                                        "finish_reason": "stop", "index": 0}], "usage": usage}
                self._send(200, json.dumps(payload).encode())
                return
            self._send(200, body.encode(), "text/event-stream")

        def _relay(self) -> None:
            nonlocal request_seq
            self.close_connection = True
            with lock:
                request_seq += 1
                self.row = {"seq": request_seq, "injected": injected_count,
                            "model": "", "path": self.path}
            try:
                self._script() if steps is not None else self._handle()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                log({**self.row, "action": "client_closed"})

        def _head(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()

        def _chunk(self, text: str) -> None:
            data = text.encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        def _drop(self) -> None:
            # No terminating chunk: the client reads an incomplete body, as on a relay cut.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)

        def _script(self) -> None:
            nonlocal script_used, script_over, script_stray
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            payload = json.loads(body or b"{}")
            model = str(payload.get("model") or "").split("/")[-1]
            path = self.path.removeprefix(PREFIX)
            step, line = None, 0
            with lock:
                if self.command != "POST" or not path.rstrip("/").endswith("/chat/completions"):
                    script_stray += 1
                    action = "script_stray"
                elif script_used < len(steps):
                    script_used += 1
                    line, step = script_used, steps[script_used - 1]
                    action = f"script_{step['kind']}"
                else:
                    script_over += 1
                    action = "script_exhausted"
            self.row = {"seq": self.row["seq"], "line": line, "model": model, "path": path}
            log({**self.row, "action": action})
            if step is None:
                status = 404 if action == "script_stray" else 500
                error = {"message": f"replay {action}", "type": "new_api_error", "code": action}
                self._send(status, json.dumps({"error": error}).encode())
                return
            if step.get("delay_s") and not self._timeout(float(step["delay_s"])):
                return
            kind = step["kind"]
            if kind == "status":
                status, error = step["status"], SCRIPT_STATUS[step["status"]]
                self._send(status, json.dumps(error, ensure_ascii=False).encode())
                return
            if kind == "empty":
                self._empty(payload.get("stream") is True)
                return
            self._head()
            if kind == "cut_before_first":
                self._drop()
                return
            if kind == "headers_only":
                if self._timeout(float(step.get("hold_s", 30))):
                    log({**self.row, "action": "hold_expired"})
                self._drop()
                return
            delta: dict = {"role": "assistant"}
            if step.get("text"):
                delta["content"] = step["text"]
            if kind == "cut_after_first":
                self._chunk(_sse(model, line, delta))
                self._drop()
                return
            calls = [{"index": i, "id": f"call_replay_{line}_{i}", "type": "function",
                      "function": {"name": call["name"], "arguments": json.dumps(
                          call.get("arguments") or {}, ensure_ascii=False)}}
                     for i, call in enumerate(step.get("calls") or [])]
            if calls:
                delta["tool_calls"] = calls
            if kind == "tool_call_cut":
                # Send a syntactically incomplete arguments fragment with no
                # finish_reason, matching a relay cut during tool-call streaming.
                call = calls[0]
                arguments = call["function"]["arguments"]
                cut_at = int(step.get("cut_at") or max(1, len(arguments) // 2))
                call["function"]["arguments"] = arguments[:cut_at]
                self._chunk(_sse(model, line, delta))
                self._drop()
                return
            usage = {**SCRIPT_USAGE, **(step.get("usage") or {})}
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            self._chunk(_sse(model, line, delta))
            self._chunk(_sse(model, line, {}, "tool_calls" if calls else "stop"))
            self._chunk(_sse(model, line, usage=usage))
            self._chunk("data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")

        def _handle(self) -> None:
            nonlocal matched_seq, injected_count, reset_token
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            payload = {}
            try:
                payload = json.loads(body or b"{}")
            except ValueError:  # swallow-ok: malformed request bodies are forwarded unchanged
                pass
            model = str(payload.get("model") or "").split("/")[-1]
            with lock:
                st = state()
                inject = False
                if st is not None:
                    token = st.get("reset_token", "")
                    if token != reset_token:
                        matched_seq = injected_count = 0
                        reset_token = token
                    head = str(st.get("head") or "")
                    any_model = st.get("match_any_model", False) or head == "*"
                    matches = bool(model) and (any_model or model == head)
                    matches = matches or (any_model and "model" not in payload
                                          and self.command == "POST")
                    if matches:
                        matched_seq += 1
                        self.row["seq"] = matched_seq
                    mode = str(st.get("mode") or "off")
                    count = int(st.get("inject_count", 0))
                    inject = (matches and mode in {*FAULTS, "empty", "timeout"}
                              and matched_seq > int(st.get("skip_first", 0))
                              and (count <= 0 or injected_count < count))
                    if inject:
                        injected_count += 1
                self.row.update(model=model, injected=injected_count)
            if inject:
                log({**self.row, "action": f"inject_{mode}"})
                if mode == "empty":
                    self._empty(payload.get("stream") is True)
                    return
                if mode == "timeout":
                    if not self._timeout(float(st.get("timeout_s", 120))):
                        return
                    status, error = 504, {"error": {"message": "upstream timeout",
                                                  "type": "new_api_error",
                                                  "code": "upstream_timeout"}}
                else:
                    status, error = FAULTS[mode]
                self._send(status, json.dumps(error, ensure_ascii=False).encode())
                return
            path = self.path.removeprefix(PREFIX)
            req = urllib.request.Request(target + path, data=body or None, method=self.command)
            for k, v in self.headers.items():
                if k.lower() not in HOP:
                    req.add_header(k, v)
            try:
                resp = urllib.request.urlopen(req, timeout=600)
            except urllib.error.HTTPError as exc:
                log({**self.row, "action": f"upstream_{exc.code}", "status": exc.code})
                self._send(exc.code, exc.read(), exc.headers.get("Content-Type") or "application/json")
                return
            except OSError as exc:
                log({**self.row, "action": "upstream_unreachable", "err": type(exc).__name__})
                self._send(502, b'{"error":{"message":"relay: upstream unreachable"}}')
                return
            log({**self.row, "action": "forward", "status": resp.status})
            with resp:
                self.send_response(resp.status)
                for k, v in resp.headers.items():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()

        do_POST = _relay
        do_GET = _relay

    return Server((host, int(port)), Relay)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", required=True)
    ap.add_argument("--target")
    ap.add_argument("--state")
    ap.add_argument("--log", required=True)
    ap.add_argument("--script", help="scenario dir with script.jsonl; forwards nothing")
    args = ap.parse_args()
    if not args.script and not (args.target and args.state):
        ap.error("--target and --state are required unless --script is given")
    host, port = args.listen.rsplit(":", 1)
    with make_server(host, int(port), args.target, args.state, args.log,
                     script=args.script) as server:
        if not args.script:
            server.serve_forever()
            return
        try:
            server.serve_forever()
        except KeyboardInterrupt:  # swallow-ok: Ctrl-C ends a manual replay; report below
            pass
    problems = server.problems()
    for problem in problems:
        print(problem, file=sys.stderr)
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
