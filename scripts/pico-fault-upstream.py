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
"""

from __future__ import annotations

import argparse
import json
import select
import socket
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


def make_server(host, port, target, state_path, log_path) -> ThreadingHTTPServer:
    """Build a local relay; port=0 lets tests bind a free port without a race."""
    target = target.rstrip("/")
    state_path, log_path = Path(state_path), Path(log_path)
    lock, stopping = threading.Lock(), threading.Event()
    request_seq = matched_seq = injected_count = 0
    reset_token = ""

    class Server(ThreadingHTTPServer):
        def shutdown(self):
            stopping.set()
            super().shutdown()

        def server_close(self):
            stopping.set()
            super().server_close()

    def state() -> dict | None:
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
                self._handle()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                log({**self.row, "action": "client_closed"})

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
    ap.add_argument("--target", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--log", required=True)
    args = ap.parse_args()
    host, port = args.listen.rsplit(":", 1)
    with make_server(host, int(port), args.target, args.state, args.log) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
