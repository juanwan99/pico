"""Local HTTP acceptance for #1506 A1; never calls New API or Docker."""

from __future__ import annotations

import importlib.util
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("pico_fault_upstream", ROOT / "scripts/pico-fault-upstream.py")
fault = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fault)


@pytest.fixture
def upstream():
    class Echo(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            payload = json.dumps({"path": self.path, "body": body.decode(),
                                  "marker": self.headers.get("X-Marker")}).encode()
            self.send_response(418 if self.path == "/error" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Upstream", "local")
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST

    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.fixture
def relay(tmp_path, upstream, monkeypatch):
    state_path, log_path = tmp_path / "state.json", tmp_path / "requests.jsonl"
    ready = queue.Queue()
    original = fault.ThreadingHTTPServer

    class Capture(original):
        def __init__(self, address, handler):
            super().__init__(address, handler)
            ready.put(self)

        def serve_forever(self, poll_interval=0.01):
            super().serve_forever(poll_interval=poll_interval)

    # Exercise the unchanged CLI as well as the handler, including on the old implementation.
    monkeypatch.setattr(fault, "ThreadingHTTPServer", Capture)
    monkeypatch.setattr(sys, "argv", ["relay", "--listen", "127.0.0.1:0", "--target", upstream,
                                      "--state", str(state_path), "--log", str(log_path)])
    thread = threading.Thread(target=fault.main)
    thread.start()
    server = ready.get(timeout=2)

    def state(**values):
        pending = tmp_path / "next.json"
        pending.write_text(json.dumps({"mode": "502", "head": "head", **values}), encoding="utf-8")
        pending.replace(state_path)

    def call(model="provider/head", *, path="/v1/chat/completions", stream=False, method="POST"):
        data = {"stream": stream}
        if model is not None:
            data["model"] = model
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            conn.request(method, path, json.dumps(data), {"X-Marker": "unchanged"})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    state()
    try:
        yield SimpleNamespace(server=server, state=state, call=call, state_path=state_path,
                              log_path=log_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize(("mode", "status", "code"), [
    ("502", 502, "bad_response_status_code"), ("429", 429, "rate_limit_exceeded"),
    ("suspended", 403, ""),
])
def test_original_faults_and_nonmatching_forward(relay, mode, status, code):
    relay.state(mode=mode)
    actual, _, body = relay.call()
    assert actual == status
    assert json.loads(body)["error"]["code"] == code
    assert json.loads(body) == fault.FAULTS[mode][1]
    actual, headers, body = relay.call("backup", path=fault.PREFIX + "/v1/responses")
    assert actual == 200 and headers["X-Upstream"] == "local"
    assert json.loads(body) == {"path": "/v1/responses", "body": json.dumps({
        "stream": False, "model": "backup"}), "marker": "unchanged"}


@pytest.mark.parametrize("state_text", ["", "{invalid", '{"mode":"off","head":"*"}', None])
def test_empty_invalid_missing_and_off_state_forward(relay, state_text):
    if state_text is None:
        relay.state_path.unlink()
    else:
        relay.state_path.write_text(state_text, encoding="utf-8")
    for model in ("head", "backup", "", None):
        assert relay.call(model)[0] == 200


def test_forward_preserves_upstream_error(relay):
    status, headers, body = relay.call("backup", path="/error")
    assert status == 418 and headers["Content-Type"] == "application/json"
    assert json.loads(body)["path"] == "/error"


@pytest.mark.parametrize(("path", "stream"), [
    ("/v1/responses", True), ("/v1/chat/completions", True), ("/v1/chat/completions", False),
])
def test_empty_shapes(relay, path, stream):
    relay.state(mode="empty")
    status, headers, body = relay.call(path=path, stream=stream)
    assert status == 200
    if not stream:
        assert headers["Content-Type"] == "application/json"
        payload = json.loads(body)
        assert payload["choices"][0]["message"]["content"] == ""
    else:
        assert headers["Content-Type"] == "text/event-stream"
        payload = json.loads(next(line[6:] for line in body.decode().splitlines()
                                  if line.startswith("data: ")))
        if "responses" in path:
            assert body.startswith(b"event: response.completed\n")
            assert payload["type"] == "response.completed"
            payload = payload["response"]
            assert payload["id"] == "resp_empty" and payload["status"] == "completed"
            assert payload["output"] == []
        else:
            assert payload["choices"][0]["delta"] == {}
            assert payload["choices"][0]["finish_reason"] == "stop"
            assert body.endswith(b"data: [DONE]\n\n")
    expected_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0} \
        if "responses" in path else {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    assert payload["usage"] == expected_usage


def test_timeout_waits_before_headers_and_returns_504(relay):
    relay.state(mode="timeout", timeout_s=0.15)
    conn = HTTPConnection("127.0.0.1", relay.server.server_port, timeout=2)
    try:
        started = time.monotonic()
        conn.request("POST", "/v1/responses", json.dumps({"model": "head"}))
        response = conn.getresponse()
        assert time.monotonic() - started >= 0.14
        assert response.status == 504
        body = response.read()
    finally:
        conn.close()
    assert json.loads(body) == {"error": {"message": "upstream timeout", "type": "new_api_error",
                                         "code": "upstream_timeout"}}


def test_skip_then_finite_injection_and_automatic_recovery(relay):
    relay.state(skip_first=5, inject_count=2)
    statuses = []
    for _ in range(10):
        assert relay.call("backup")[0] == 200  # Nonmatches do not consume the first five.
        statuses.append(relay.call()[0])
    assert statuses == [200] * 5 + [502] * 2 + [200] * 3


@pytest.mark.parametrize("selector", [{"match_any_model": True}, {"head": "*"}])
@pytest.mark.parametrize("count", [0, -1])
def test_all_models_continuous_and_model_less_post(relay, selector, count):
    relay.state(inject_count=count, **selector)
    for _ in range(2):
        for model in ("head", "backup", "third/model", None):
            assert relay.call(model)[0] == 502
    assert relay.call("")[0] == 200  # Explicit empty model is not a model to intercept.
    assert relay.call(None, method="GET")[0] == 200


def test_default_selector_does_not_inject_missing_or_empty_model(relay):
    assert relay.call(None)[0] == 200
    assert relay.call("")[0] == 200


def test_jsonl_fields_on_injection_forward_and_upstream_error(relay):
    assert relay.call()[0] == 502
    assert relay.call("backup")[0] == 200
    assert relay.call("backup", path="/error")[0] == 418
    rows = [json.loads(line) for line in relay.log_path.read_text().splitlines()]
    assert [row["action"] for row in rows] == ["inject_502", "forward", "upstream_418"]
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert [row["injected"] for row in rows] == [1, 1, 1]
    for row in rows:
        assert {"t", "seq", "injected", "action", "model", "path"} <= row.keys()
    assert rows[1]["status"] == 200 and rows[2]["status"] == 418


def test_concurrent_counts_and_log_snapshots(relay):
    relay.state(skip_first=5, inject_count=7)
    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda _: relay.call()[0], range(32)))
    assert statuses.count(502) == 7 and statuses.count(200) == 25
    rows = [json.loads(line) for line in relay.log_path.read_text().splitlines()]
    rows.sort(key=lambda row: row["seq"])
    assert [row["seq"] for row in rows] == list(range(1, 33))
    assert [row["injected"] for row in rows] == [0] * 5 + list(range(1, 8)) + [7] * 20
    for row in rows:
        assert {"t", "seq", "injected", "action", "model", "path"} <= row.keys()
        assert row["model"] == "head" and row["path"] == "/v1/chat/completions"
        assert row["action"] == ("inject_502" if 6 <= row["seq"] <= 12 else "forward")
        if row["action"] == "forward":
            assert row["status"] == 200


def test_reset_token_and_hot_mode_switch(relay):
    relay.state(skip_first=1, inject_count=1, reset_token="case-a")
    assert [relay.call()[0] for _ in range(3)] == [200, 502, 200]
    relay.state(mode="429", skip_first=1, inject_count=1, reset_token="case-a")
    assert relay.call()[0] == 200  # Same token retains the exhausted budget.
    relay.state(mode="429", skip_first=1, inject_count=1, reset_token="case-b")
    assert [relay.call()[0] for _ in range(3)] == [200, 429, 200]
    rows = [json.loads(line) for line in relay.log_path.read_text().splitlines()]
    assert [row["seq"] for row in rows] == [1, 2, 3, 4, 1, 2, 3]
    assert [row["injected"] for row in rows] == [0, 1, 1, 1, 0, 1, 1]


@pytest.mark.parametrize("state_text", ["", "{invalid", None])
@pytest.mark.parametrize("completed", [1, 3, 4], ids=["skipping", "injecting", "recovered"])
def test_unreadable_state_preserves_token_and_counts(relay, state_text, completed):
    config = {"skip_first": 2, "inject_count": 2, "reset_token": "same-case"}
    statuses = [200, 200, 502, 502, 200, 200]
    relay.state(**config)
    assert [relay.call()[0] for _ in range(completed)] == statuses[:completed]
    injected = max(0, completed - 2)
    if state_text is None:
        relay.state_path.unlink()
    else:
        relay.state_path.write_text(state_text, encoding="utf-8")
    assert relay.call()[0] == 200
    interrupted = json.loads(relay.log_path.read_text().splitlines()[-1])
    assert interrupted["action"] == "forward" and interrupted["injected"] == injected
    relay.state(**config)
    assert [relay.call()[0] for _ in statuses[completed:]] == statuses[completed:]
    resumed = [json.loads(line) for line in relay.log_path.read_text().splitlines()[completed + 1:]]
    assert [row["seq"] for row in resumed] == list(range(completed + 1, 7))
    assert [row["injected"] for row in resumed] == [min(2, max(0, n - 2))
                                                  for n in range(completed + 1, 7)]


@pytest.mark.parametrize("mode", ["timeout", "empty", "502", "off"])
def test_client_disconnect_finishes_and_next_request_works(relay, capsys, mode):
    relay.state(mode=mode, timeout_s=2)
    finished = threading.Event()
    handler = relay.server.RequestHandlerClass
    original = handler.finish

    def finish(self):
        try:
            original(self)
        finally:
            finished.set()

    handler.finish = finish
    with socket.create_connection(relay.server.server_address, timeout=2) as client:
        body = b'{"model":"head","stream":true}'
        client.sendall(b"POST /v1/responses HTTP/1.1\r\nHost: local\r\nContent-Length: "
                       + str(len(body)).encode() + b"\r\n\r\n" + body)
    assert finished.wait(0.8), "Disconnected client kept the timeout handler blocked"
    relay.state(mode="off")
    assert relay.call()[0] == 200
    assert "Traceback" not in capsys.readouterr().err


def test_factory_random_port_and_shutdown_interrupts_timeout(tmp_path, upstream, capsys):
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"mode": "timeout", "head": "head"}))
    server = fault.make_server("127.0.0.1", 0, upstream, state_path, tmp_path / "log.jsonl")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    entered, finished = threading.Event(), threading.Event()
    handler = server.RequestHandlerClass
    original = handler.do_POST

    def post(self):
        entered.set()
        try:
            original(self)
        finally:
            finished.set()

    handler.do_POST = post
    try:
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=0.1)
        try:
            client.request("POST", "/v1/responses", '{"model":"head"}')
            assert entered.wait(1)
            with pytest.raises(TimeoutError):
                client.getresponse()  # Default timeout has not sent even the response headers.
            server.shutdown()
            assert finished.wait(0.8), "Shutdown did not release the default 120s timeout"
        finally:
            client.close()
    finally:
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()
    assert "Traceback" not in capsys.readouterr().err


def test_ruler_limits_and_shell_syntax():
    script = ROOT / "scripts/pico-ruler-stack.sh"
    source = script.read_text()
    assert "www/api/v1/pico/membership/allowance" in source
    assert 'PICO_EDU_BASE_URL="http://127.0.0.1:$PAGE"' in source
    for name, default in (("SANDBOX_MAX_SESSIONS", 10), ("RUNNER_MAX_SESSIONS", 2),
                          ("RUNNER_MAX_PER_SCHOOL", 2)):
        assert f'-e PICO_{name}="${{PICO_RULER_{name}:-{default}}}"' in source
    subprocess.run(["bash", "-n", str(script)], check=True)


@pytest.mark.parametrize("script,variable", [
    ("pico-ruler-stack.sh", "PICO_RULER_LIVE_API"),
    ("pico-brain-failover-check.sh", "PICO_API_CONTAINER"),
])
@pytest.mark.parametrize(("names", "override", "ps_rc", "expected"), [
    ("pico-pico-api-26\n", "", 0, "pico-pico-api-26"),
    ("pico-pico-api-26\npico-pico-api-27\n", "", 0, "pico-pico-api-26"),
    ("", "", 0, ""),
    ("pico-pico-api-26\n", "", 1, ""),
    ("", "custom-api", 1, "custom-api"),
])
def test_shell_ops_discovers_live_api(tmp_path, script, variable, names, override, ps_rc, expected):
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/bash\nprintf "%s\\n" "$*" >>"$TEST_DOCKER_LOG"\n'
        'if [[ "$1" == ps ]]; then printf "%s" "$TEST_NAMES"; exit "$TEST_PS_RC"; fi\n'
        'echo DEEPSEEK_BASE_URL=http://fixture/v1\n'
    )
    docker.chmod(0o755)
    env = {**os.environ, variable: override, "HOME": str(tmp_path),
           "PATH": f"{tmp_path}:{os.environ['PATH']}", "TEST_NAMES": names,
           "TEST_PS_RC": str(ps_rc), "TEST_DOCKER_LOG": str(tmp_path / "docker.log")}
    source = (ROOT / "scripts" / script).read_text()
    if script == "pico-ruler-stack.sh":
        # Run api_env with its real inspection pipeline, stopping before any stack is started.
        source = source[:source.index('case "$cmd" in')]
        source += '\nmkdir -p "$D"\npython3() { return 0; }\napi_env\n'
        env["PICO_RULER_ROOT"] = str(tmp_path / "stacks")
        args = ["up", "fixture", str(ROOT)]
    else:
        # The rest starts a relay and stack; only exercise live env discovery here.
        source = source[:source.index("echo '{\"mode\":\"off\"}'")]
        source += '\nprintf "%s\n" "$TARGET"\n'
        args = [str(ROOT)]
    result = subprocess.run(["bash", "-c", source, str(ROOT / "scripts" / script), *args],
                            env=env, capture_output=True, text=True, check=False)
    commands = (tmp_path / "docker.log").read_text().splitlines()
    assert (result.returncode == 0) == bool(expected), result.stderr
    if not override:
        assert commands[0] == (
            "ps --filter label=com.docker.compose.project=pico "
            "--filter label=com.docker.compose.service=pico-api "
            "--filter status=running --format {{.Names}}"
        )
    if expected:
        assert any(c.startswith(f"inspect {expected} --format ") for c in commands)
    else:
        assert len(commands) == 1 and "no running pico-api container" in result.stderr
    if override:
        assert len(commands) == 1


@pytest.mark.parametrize("command", ["down", "info"])
def test_ruler_down_info_do_not_resolve_live_api(tmp_path, command):
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/bash\nprintf "%s\\n" "$*" >>"$TEST_DOCKER_LOG"\nexit 0\n'
    )
    docker.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
           "PICO_RULER_ROOT": str(tmp_path / "stacks"), "PICO_RULER_LIVE_API": "",
           "TEST_DOCKER_LOG": str(tmp_path / "docker.log")}
    result = subprocess.run(["bash", ROOT / "scripts/pico-ruler-stack.sh", command, "fixture"],
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    log = tmp_path / "docker.log"
    assert not log.exists() or "com.docker.compose" not in log.read_text()
