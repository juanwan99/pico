"""Offline regressions for #1506 B1-2a; no upstream calls or live containers."""
import ast
import json
import os
import select
import site
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pico_deep_eval_stack as d
import pytest


@pytest.mark.parametrize("method", ["workspace", "_workspace_key"])
def test_api_probe_command(client, monkeypatch, method):
    client.release_by = time.monotonic() + 5
    script = d._WORKSPACE_PROBE if method == "workspace" else d._WORKSPACE_KEY + "print(key.path())"
    def execute(args, **kw):
        assert args == ["docker", "exec", "-e", "PYTHONPATH=/app/services/orchestrator",
                        "ruler-offline-api", "python", "-c", script, client.uid, "conversation"]
        assert kw["text"] is True and 0 < kw["timeout"] <= 5
        return '{"idle": true, "files": []}' if method == "workspace" else "workspace-key\n"
    monkeypatch.setattr(d.subprocess, "check_output", execute)
    result = getattr(d._StackPico, method)(client, "conversation")
    assert result == ({"idle": True, "files": []} if method == "workspace" else "workspace-key")


@pytest.mark.parametrize("probe", ["_WORKSPACE_KEY", "_WORKSPACE_PROBE", "_LIST_OUTPUTS", "_READ_FILE"])
@pytest.mark.parametrize("with_path", [False, True])
def test_probe_imports_clean_subprocess(tmp_path, probe, with_path):
    import pico_deep_eval_special as special
    source = getattr(d if probe.startswith("_WORKSPACE") else special, probe)
    imports = "\n".join(ast.unparse(node) for node in ast.walk(ast.parse(source))
                        if isinstance(node, ast.ImportFrom) and node.module.startswith("pico_orchestrator"))
    assert imports
    # Mirror dependencies without Pico or .pth hooks: editable and wheel installs cannot leak in.
    deps = tmp_path / "deps"; deps.mkdir()
    entries = {p.name: p for directory in site.getsitepackages() for p in Path(directory).glob("*")
               if p.name != "pico_orchestrator" and p.suffix != ".pth"}
    for name, entry in entries.items():
        (deps / name).symlink_to(entry, target_is_directory=entry.is_dir())
    env = {**os.environ, "PYTHONPATH": str(d.ROOT / "services/orchestrator") if with_path else ""}
    result = subprocess.run([sys.executable, "-S", "-c",
        "import sys; sys.path.append(sys.argv[1]); exec(sys.argv[2])", str(deps), imports],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15, check=False)
    if with_path:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "ModuleNotFoundError: No module named 'pico_orchestrator'" in result.stderr


@pytest.fixture
def e(): return {"error_message": "", "run_ids": ["1"], "login_attempted": False, "sandbox_session_ids": []}
@pytest.fixture
def client():
    c = object.__new__(d._StackPico); c.__dict__.update(base="http://127.0.0.1:18800", headers={}, stack="offline", uid="synthetic", workspace_keys={})
    c._workspace_key = lambda conv: c.workspace_keys.setdefault(conv, "school/member/conversation"); c.monitor, c.running, c.closed, c.cancelled = c, False, [], []
    def cancel(*a, **kw):
        c.running = False; c.cancelled.append(True); return httpx.Response(200)
    c.client = NS(close=lambda: c.closed.append(True), post=cancel); c.events = lambda rid: []; c.tasks = lambda conv: [{"latest_run": None}, {"latest_run": {"id": "1"}}]
    c.run = lambda rid: {"id": rid, "status": "running" if c.running else "succeeded"}
    c.container_runs = lambda conv: {"box": "1"} if c.running else {}; c.workspace = lambda conv: {"idle": not c.running, "files": []}
    c.close_sandbox = lambda ids, deadline: {sid: {"absent": True} for sid in ids}
    return c
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("expired,count", [(True, 1), (False, 1), (False, 2), (None, 1)])
def test_checker_absolute_deadline_and_isolation(tmp_path, monkeypatch, expired, count, explicit):
    calls, processes, real_run, real_popen = [], [], subprocess.run, subprocess.Popen
    def launch(args, **kw):
        p = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw); processes.append(p); return p
    def docker(args, **kw):
        calls.append(args)
        if args[:2] == ["docker", "run"]:
            return NS(stdout='{"points":1,"pass":true}', returncode=0) if expired is None else real_run(args, **kw)
        assert 0 < kw["timeout"] <= 10
        return NS(stdout=args[-1].split("=")[-1], returncode=0)
    monkeypatch.setattr(d.lte.subprocess, "Popen", launch); monkeypatch.setattr(d.lte.subprocess, "run", docker); deadline = None if expired is None else time.monotonic() + (-1 if expired else .4)
    def check(_):
        with nullcontext() if expired is None else pytest.raises(TimeoutError, match="checker deadline"):
            d.lte.score_case({"expect": {"check": {"script": "lh1_gradebook.py"}}}, [],
                NS(checker_deadline=deadline), d.lte.CaseResult(case="LH1"), "image", "runsc",
                **({"deadline": deadline} if explicit else {}))
    with ThreadPoolExecutor(max_workers=count) as pool: list(pool.map(check, range(count)))
    names = [a[a.index("--name") + 1] for a in calls if a[:2] == ["docker", "run"]]; assert len(set(names)) == len(names) == (0 if expired else count)
    assert sorted(a[-1] for a in calls if a[:3] == ["docker", "rm", "-f"]) == sorted(names); assert all(p.poll() is not None for p in processes)
@pytest.mark.parametrize("port,key", [(18765, "synthetic"), (18800, ""), (18800, "synthetic"), (18810, "synthetic"), (18820, "synthetic")])
def test_stack_factory(tmp_path, monkeypatch, port, key):
    (tmp_path / "src").mkdir(); (tmp_path / "src/REVISION").write_text("revision-fixture"); env = tmp_path / "api.env"; env.write_text(f"PICO_OPENAI_PROXY_KEY={key}\n")
    def info(args, **kw):
        assert args[0] == "bash" and args[2:] == ["info", "offline", "0"]
        return json.dumps({"base": f"http://127.0.0.1:{port}", "env": str(env), "dir": str(tmp_path), "db": "isolated.db", "page": "http://offline/"})
    monkeypatch.setattr(d.subprocess, "check_output", info)
    if port == 18765 or not key:
        with pytest.raises(ValueError, match="18765|PICO_OPENAI_PROXY_KEY"):
            d.stack_factory("offline", 0, "pico-deep")
    else:
        factory = d.stack_factory("offline", 0, "pico-deep"); c = factory({
            "estimated_minutes": 1, "allowed_domains": ["www.gov.cn"]}, "own")
        try:
            assert c.headers["X-Pico-Membership-Id"] == "deep-eval:own"; assert factory.snapshot["revision"] == "revision-fixture"; assert key not in json.dumps(factory.snapshot)
            assert c.monitor.allowed_domains == ["www.gov.cn"]
        finally: c.client.close(); c.monitor.client.close()
def test_workspace_real_infozip(tmp_path, monkeypatch, capsys, client):
    import hashlib
    import struct

    from pico_orchestrator.artifact_types import zip_with_utf8_flag
    from pico_orchestrator.true_pi import runner
    (tmp_path / "春游.csv").write_text("synthetic,100\n"); subprocess.run(["zip", "-q", "project.zip", "春游.csv"], cwd=tmp_path, check=True); raw = bytearray((tmp_path / "project.zip").read_bytes())
    # Reproduce the workspace Info-ZIP variant that omits the UTF-8 flag.
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = raw.index(signature) + offset; struct.pack_into("<H", raw, pos, struct.unpack_from("<H", raw, pos)[0] & ~0x800)
    raw = bytes(raw); delivered = zip_with_utf8_flag(raw); assert raw != delivered
    def get(url, **kw):
        assert kw["trust_env"] is False and kw["timeout"] <= 5
        return httpx.Response(200, request=httpx.Request("GET", url), **(
            {"json": {"files": [{"path": "outputs/project.zip", "sha256": "original"}]}}
            if url.endswith("/outputs") else {"content": raw}))
    monkeypatch.setattr(httpx, "get", get); monkeypatch.setattr(runner, "runner_token", lambda: "synthetic"); monkeypatch.setattr(sys, "argv", ["probe", "own", "conversation"])
    exec(d._WORKSPACE_PROBE, {})  # noqa: S102 — repository probe with offline HTTP
    file = json.loads(capsys.readouterr().out)["files"][0]; assert file == {"path": "outputs/project.zip", "sha256": "original", "delivery_sha256": hashlib.sha256(delivered).hexdigest()}
@pytest.mark.parametrize("absent", [True, False])
def test_sandbox_destroy_verify(monkeypatch, capsys, absent):
    monkeypatch.setenv("PICO_SANDBOX_PORT", "18801"); monkeypatch.setenv("PICO_SANDBOX_URL", "http://offline")
    from pico_orchestrator import sandbox_sidecar
    from pico_orchestrator.gateway import ToolError
    calls = []
    async def sidecar(method, path, **kw):
        assert sandbox_sidecar.sandbox_url() == "http://127.0.0.1:18801"; assert kw["params"] == {"school_id": "deep-eval", "membership_id": "own"}; calls.append((method, path))
        if method == "GET" and absent: raise ToolError("sandbox.session_not_found", "closed")
        return {"ok": True}
    monkeypatch.setattr(sandbox_sidecar, "sidecar_json", sidecar); monkeypatch.setattr(sys, "argv", ["close", "own", '["sbox_own"]', "1"])
    with nullcontext() if absent else pytest.raises(RuntimeError, match="still present"):
        exec(d._SANDBOX_CLOSE, {})  # noqa: S102 — repository probe with offline sidecar
    assert [m for m, _ in calls] == ["POST", "GET"]
    if absent: assert json.loads(capsys.readouterr().out) == {"sbox_own": {"absent": True}}
def test_grade_kills_process_group(client, tmp_path, monkeypatch):
    case = next(c for c in json.loads((d.ROOT / "testdata/deep-eval/cases.json").read_text())["cases"] if c["id"] == "FB1")
    assert d._StackPico.grade(client, case, tmp_path, None, {}, time.monotonic() + 5)["case_id"] == "FB1"; real_popen, processes, fds = subprocess.Popen, [], []
    code = ("import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c'," "'import time; time.sleep(30)']); print(p.pid,flush=True); time.sleep(30)")
    def launch(args, **kw):
        assert kw["start_new_session"]; p = real_popen([sys.executable, "-c", code], **kw); processes.append(p)
        fds.append(os.pidfd_open(int(p.stdout.readline()))); return p
    monkeypatch.setattr(d.subprocess, "Popen", launch)
    with pytest.raises(TimeoutError, match="grade deadline"):
        d._StackPico.grade(client, {}, tmp_path, None, {}, time.monotonic() + .4)
    assert all(p.poll() is not None and p.pid != os.getpgrp() for p in processes)
    for fd in fds:
        try:
            poll = select.poll(); poll.register(fd, select.POLLIN); assert poll.poll(1000)
        finally: os.close(fd)
@pytest.mark.parametrize("status,tokens,events", [("succeeded", "1", []),
    ("failed", None, []), ("cancelled", None, []), ("canceled", None, []),
    ("failed", None, [{"run_id": "1"}]), ("succeeded", None, [])])
def test_billing(client, monkeypatch, status, tokens, events):
    now, calls, client.release_by = [0], [], .3; monkeypatch.setattr(d.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(d.threading, "Event", lambda: NS(wait=lambda s: now.__setitem__(0, now[0]+s)))
    def get(url, **kw):
        calls.append(url); assert 0 < kw["timeout"] <= .3
        return httpx.Response(200, request=httpx.Request("GET", url), json=( {"events": events + [{"run_id": "other"}]} if url.endswith("/events") else {"phase": "settled" if tokens else "pending", "total_tokens": tokens}))
    client.client.get = get; expected = tokens is not None or status != "succeeded" and not events
    with nullcontext() if expected else pytest.raises(TimeoutError, match="billing unknown"):
        bill = d._StackPico.billing(client, "1", status=status, no_usage_grace_s=.1)
        assert bill["total_tokens"] == tokens
        if tokens is None: assert bill == {"phase": "none", "total_tokens": None, "run_id": "1", "events": 0}
    assert any(u.endswith("/events") for u in calls) is (tokens is None and status != "succeeded")


@pytest.fixture
def billing_clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(d.time, "monotonic", lambda: now[0])
    def wait(seconds):
        now[0] = round(now[0] + seconds, 9)
    monkeypatch.setattr(d.threading, "Event", lambda: NS(wait=wait))
    return now


@pytest.mark.parametrize("status", ["failed", "cancelled", "canceled"])
@pytest.mark.parametrize("count", [1, 3])
def test_billing_only_fail_without_usage(client, billing_clock, status, count):
    client.release_by = 90
    event_calls = []
    def get(url, **kw):
        if url.endswith("/events"):
            event_calls.append(billing_clock[0])
            assert kw["params"] == {"limit": 200}
            body = {"events": [
                {"run_id": "1", "total_tokens": None, "extra": {"fail_without_usage": True}}
                for _ in range(count)
            ] + [{"run_id": "other", "total_tokens": 120}]}
        else:
            assert kw["params"] == {"run_id": "1"}
            body = {"phase": "pending", "total_tokens": None}
        return httpx.Response(200, request=httpx.Request("GET", url), json=body)
    client.client.get = get
    bill = client.billing("1", status=status)
    assert bill == {"phase": "none", "total_tokens": None,
                    "run_id": "1", "events": count}
    assert event_calls == [5.0]
    assert billing_clock[0] == 5.0


@pytest.mark.parametrize("event", [
    {"phase": "pending", "total_tokens": None},
    {"total_tokens": None, "extra": None},
    {"total_tokens": None, "extra": {"fail_without_usage": False}},
    {"total_tokens": None, "extra": {"fail_without_usage": 1}},
    {"total_tokens": "0", "extra": {"fail_without_usage": True}},
    {"total_tokens": 120, "extra": {"fail_without_usage": True}},
], ids=["missing-extra", "null-extra", "false", "not-bool", "priced-zero", "priced"])
@pytest.mark.parametrize("mixed", [False, True])
def test_billing_waits_for_billable_events(client, billing_clock, event, mixed):
    client.release_by = 90
    matched = [{"run_id": "1", **event}]
    if mixed:
        matched.insert(0, {"run_id": "1", "total_tokens": None,
                           "extra": {"fail_without_usage": True}})
    def get(url, **kw):
        body = {"events": matched} if url.endswith("/events") else {"phase": "pending", "total_tokens": None}
        return httpx.Response(200, request=httpx.Request("GET", url), json=body)
    client.client.get = get
    with pytest.raises(TimeoutError, match="^billing unknown$"):
        client.billing("1", status="failed")
    assert billing_clock[0] == 60


def test_billing_succeeded_does_not_skip_usage(client, billing_clock):
    client.release_by = 90
    event_calls = []
    def get(url, **kw):
        body = {"phase": "pending", "total_tokens": None}
        if url.endswith("/events"):
            event_calls.append(url)
            body = {"events": [{"run_id": "1", "total_tokens": None,
                                "extra": {"fail_without_usage": True}}]}
        return httpx.Response(200, request=httpx.Request("GET", url), json=body)
    client.client.get = get
    with pytest.raises(TimeoutError, match="^billing unknown$"):
        client.billing("1", status="succeeded")
    assert billing_clock[0] == 60
    assert event_calls == []


@pytest.mark.parametrize("endpoint", ["tokens", "events"])
@pytest.mark.parametrize("elapsed", [1, .5])
def test_billing_timeout_near_deadline(client, billing_clock, endpoint, elapsed):
    client.release_by = 60
    timeouts = []
    def get(url, **kw):
        if url.endswith("/" + endpoint) and billing_clock[0] > 59:
            timeouts.append(kw["timeout"])
            assert kw["timeout"] == pytest.approx(.003)
            billing_clock[0] += kw["timeout"] * elapsed
            raise httpx.ReadTimeout("timed out")
        billing_clock[0] = 59.897 if endpoint == "tokens" else 59.997
        return httpx.Response(200, request=httpx.Request("GET", url), json={"phase": "pending", "total_tokens": None})
    client.client.get = get
    with pytest.raises(TimeoutError, match="^billing unknown$"):
        client.billing("1", status="failed" if endpoint == "events" else "succeeded")
    assert len(timeouts) == 1
    assert billing_clock[0] == 60


@pytest.mark.parametrize("endpoint", ["tokens", "events"])
@pytest.mark.parametrize("persistent", [False, True])
def test_billing_retries_request_timeouts(client, billing_clock, endpoint, persistent):
    client.release_by = 60
    attempts = []
    def get(url, **kw):
        if url.endswith("/" + endpoint):
            attempts.append(billing_clock[0])
            if persistent or len(attempts) == 1:
                billing_clock[0] = round(billing_clock[0] + kw["timeout"], 9)
                raise httpx.ReadTimeout("timed out")
        tokens = 120 if attempts and not persistent else None
        return httpx.Response(200, request=httpx.Request("GET", url), json={"phase": "settled" if tokens else "pending", "total_tokens": tokens})
    client.client.get = get
    with nullcontext() if not persistent else pytest.raises(TimeoutError, match="^billing unknown$"):
        assert client.billing("1", status="failed", no_usage_grace_s=0)["total_tokens"] == 120
    assert attempts[:2] == ([0, 5.1] if persistent or endpoint == "tokens" else [0])
    assert billing_clock[0] == (60 if persistent else 5.1)


def test_billing_deadline_before_events(client, billing_clock):
    client.release_by = 60
    def get(url, **kw):
        assert url.endswith("/tokens")
        billing_clock[0] = 60
        return httpx.Response(200, request=httpx.Request("GET", url), json={"phase": "pending", "total_tokens": None})
    client.client.get = get
    with pytest.raises(TimeoutError, match="^billing unknown$"):
        client.billing("1", status="failed")


@pytest.mark.parametrize("seconds,retry", [(1850, 0), (3650, 0), (1850, 120), (3650, 180)])
@pytest.mark.asyncio
async def test_raw_timing_and_observe(tmp_path, e, client, seconds, retry):
    from pico_orchestrator.true_pi.runtime import _FailoverGate
    from pico_orchestrator.true_pi.timing import TurnTiming
    events, now = [], [0]
    async def emit(kind, payload):
        events.append({"type": kind, "payload": payload, "created_at": (datetime(2026, 12, 4, tzinfo=UTC)+timedelta(seconds=now[0])).isoformat()})
    timing, gate = TurnTiming(0), _FailoverGate(emit, ""); timing.see("turn_start", {}, 0); await gate.emit("agent.step", {"phase": "model"})
    now[0] = 90; await gate.emit("message.delta", {"text": "draft"}); now[0] = 100; await gate.emit("model.retry", {"delay_ms": retry * 1000}); now[0] = seconds; await gate.emit("agent.settled", {})
    now[0] += 120; timing.see("turn_start", {}, now[0]); await gate.emit("agent.step", {"phase": "model"})
    now[0] += 20; await gate.emit("tool.call", {"tool": "ask_user", "call_id": "ask"})
    now[0] += 60; await gate.emit("tool.result", {"call_id": "ask"}); await gate.emit("tool.call", {"tool": "read", "arguments": {"path": "/outputs/page.png"}, "call_id": "a"})
    now[0] += 5; await gate.emit("tool.call", {"tool": "bash", "call_id": "b"})
    now[0] += 5; await gate.emit("tool.result", {"call_id": "a"})
    now[0] += 5; await gate.emit("tool.result", {"call_id": "b"}); await gate.emit("run.look_check", {}); await gate.emit("agent.settled", {}); await gate.emit("run.timing", timing.payload(now[0]))
    await gate.emit("compaction.end", {}); await gate.emit("compaction.failed", {}); await gate.emit("run.model", {"backend_model": "synthetic"})
    await gate.emit("sandbox.session", {"session_id": "own", "url": "sandbox://docx/report",
        "has_password_input": True, "windows": [{"url": u} for u in [
            "https://www.gov.cn/a", "http://www.stats.gov.cn/b", "about:blank"]]})
    await gate.emit("tool.call", {"tool": "sandbox_browser_type", "call_id": "login"}); client.events = lambda rid: events
    d._observe(client, "conv", e, tmp_path); d._observe(client, "conv", e, tmp_path); assert e["active_work_seconds"] == seconds - retry + 35
    assert e["visited_urls"] == ["https://www.gov.cn/a", "http://www.stats.gov.cn/b"]; assert e["compactions"] == e["compaction_failed"] == 1 and e["login_attempted"]
    assert json.loads((tmp_path / "observations.json").read_text())["1"]["events"] == events; assert d._active_seconds([]) is None and e["look_reads"] == e["look_checks"] == 1
    assert e["model"] == "synthetic"
def web_result(tool, result, *, ok=True):
    return {"type": "tool.result", "payload": {
        "tool": tool, "ok": ok, "result": json.dumps(result)}}


@pytest.mark.parametrize("ok,retrieved,url,count", [
    (True, True, "https://www.gov.cn/final", 1),
    (False, True, "https://www.gov.cn/final", 0),
    (True, False, "https://www.gov.cn/final", 0),
    (False, False, "https://www.gov.cn/final", 0),
    (True, True, "https://www.stats.gov.cn/final", 0),
    (True, True, "https://www.gov.cn.example.com/final", 0),
    (True, True, "ftp://www.gov.cn/final", 0),
])
def test_observe_fetch_final_url(client, e, tmp_path, ok, retrieved, url, count):
    client.allowed_domains = ["www.gov.cn"]
    client.events = lambda rid: [
        {"type": "tool.call", "payload": {"tool": "web_fetch", "call_id": "fetch",
            "arguments": {"url": "https://www.gov.cn/requested"}}},
        web_result("web_fetch", {"url": url, "retrieved": retrieved,
            "text": "正文链接 https://www.gov.cn/body",
            "sources": [{"url": "https://www.gov.cn/citation"}]}, ok=ok),
    ]
    d._observe(client, "conv", e, tmp_path)
    assert e["visited_urls"] == ([url] if count else [])


@pytest.mark.parametrize("mode", ["no-tools", "search", "bash", "assistant", "browser",
                                  "fetch-twice", "browser-and-fetch"])
def test_observe_page_sources(client, e, tmp_path, mode):
    url = "https://www.gov.cn/page"
    client.allowed_domains = ["www.gov.cn"]
    browser = {"type": "sandbox.session", "payload": {
        "session_id": "own", "url": url, "windows": [{"url": url}]}}
    fetch = web_result("web_fetch", {"url": url, "retrieved": True})
    events = {
        "no-tools": [],
        "search": [web_result("web_search", {"retrieved": True, "sources": [
            {"url": url, "title": "candidate"}, {"url": url, "title": "duplicate"},
            {"url": "https://www.stats.gov.cn/candidate", "title": "other domain"}]}),
            {"type": "search.sources", "payload": {
                "tool": "web_search", "retrieved": True, "sources": [{"url": url}]}}],
        "bash": [{"type": "tool.call", "payload": {"tool": "bash", "call_id": "bash",
            "arguments": {"command": f"curl {url}"}}},
            web_result("bash", {"stdout": url, "url": url, "retrieved": True})],
        "assistant": [{"type": "message.delta", "payload": {"text": f"已读 {url}"}}],
        "browser": [browser],
        "fetch-twice": [fetch, fetch],
        "browser-and-fetch": [browser, fetch],
    }[mode]
    client.events = lambda rid: events
    d._observe(client, "conv", e, tmp_path)
    assert e["visited_urls"] == ([url] if mode in {
        "browser", "fetch-twice", "browser-and-fetch"} else [])
    assert e["search_candidates"] == ([url, "https://www.stats.gov.cn/candidate"]
                                      if mode == "search" else [])


def test_observe_rebuilds_all_runs_and_keeps_callers_separate(client, e, tmp_path):
    client.allowed_domains = ["www.gov.cn"]
    events = [web_result("web_fetch", {"url": "https://www.gov.cn/first", "retrieved": True}),
              web_result("web_search", {"sources": [{"url": "https://www.gov.cn/search"}]})]
    client.events = lambda rid: events if rid == "1" else []
    first = tmp_path / "first"; first.mkdir()
    d._observe(client, "conv", e, first)
    client.tasks = lambda conv: [{"latest_run": {"id": "2"}}]
    for _ in range(2):
        d._observe(client, "conv", e, first)
        assert e["visited_urls"] == ["https://www.gov.cn/first"]
        assert e["search_candidates"] == ["https://www.gov.cn/search"]
        assert e["run_ids"] == ["1", "2"]
    other = tmp_path / "other"; other.mkdir()
    state = {"run_ids": [], "login_attempted": False, "error_message": ""}
    d._observe(client, "other-conv", state, other)
    assert state["visited_urls"] == state["search_candidates"] == []
    assert state["run_ids"] == ["2"]


@pytest.mark.parametrize("failure", ["tasks", "run", "cancel", "nonterminal", "discovery"])
def test_quiesce_independent_cleanup(client, e, monkeypatch, failure):
    now, removed, closed = [0], [], []; e["sandbox_session_ids"] = ["own_browser", "own_office"]; client.running = True; monkeypatch.setattr(d.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(d.threading, "Event", lambda: NS(wait=lambda s: now.__setitem__(0, now[0]+s)))
    def broken(*a, **kw): raise OSError("monitor 502/timeout")
    def remove(args, **kw): removed.extend(args[3:]); client.running = False; return b""
    def close(ids, deadline): closed.extend(sorted(ids)); return {sid: {"absent": True} for sid in ids}
    client.close_sandbox = close
    if failure == "cancel": client.client.post = broken
    elif failure == "nonterminal":
        client.run = lambda rid: {"id": rid, "status": "running"}
        client.container_runs = lambda conv: {}
    else: setattr(client, "container_runs" if failure == "discovery" else failure, broken)
    monkeypatch.setattr(d.subprocess, "check_output", remove)
    with nullcontext() if failure == "cancel" else pytest.raises(TimeoutError):
        d._quiesce(client, "conv", e, .3, cancel=True)
    assert set(closed) == {"own_browser", "own_office"}; assert bool(client.cancelled) is (failure != "cancel")
    if failure == "nonterminal": assert e["hung_or_zombies"] == 1
    elif failure == "discovery": assert e["hung_or_zombies"] is None
    else: assert removed == ["box"] and e["crashes"] == 1
@pytest.mark.parametrize("mode", ["heartbeat", "exception", "late_timer", "cleanup_crosses"])
def test_execution_guard(client, e, monkeypatch, mode):
    client.running = True; stop = threading.Event()
    if mode in {"late_timer", "cleanup_crosses"}:
        monkeypatch.setattr(d.threading, "Timer", lambda *a: NS( start=lambda: None, cancel=lambda: None, join=lambda: None))
    deadline = time.monotonic() + (.03 if mode != "late_timer" else -1)
    if mode == "cleanup_crosses":
        now = [0]; deadline = 1; original = d._quiesce
        monkeypatch.setattr(d.time, "monotonic", lambda: now[0])
        def cleanup(*args, **kw): original(*args, **kw); now[0] = 2
        monkeypatch.setattr(d, "_quiesce", cleanup)
        client.running = False
    with (pytest.raises(OSError) if mode == "exception" else nullcontext()), d.execution_guard(client, "conv", e, deadline, stop):
        if mode == "exception": raise OSError("stream timeout")
        if mode == "heartbeat": assert stop.wait(1)
    assert (client.cancelled or mode == "cleanup_crosses") and client.closed; assert mode == "exception" or stop.is_set(); assert e["hung_or_zombies"] == e["lock_leaks"] == 0 and "conv" in client.workspace_keys

@pytest.mark.parametrize("mode", ["api_dead", "vanished", "inspect_error"])
def test_review_container_cleanup(client, e, monkeypatch, mode):
    calls, alive, cached = [], {"own", "other"}, False; client.release_by = time.monotonic() + .2
    def docker(args, **kw):
        calls.append(args)
        if args[1] == "exec":
            if args[2:5] == ["-e", "PYTHONPATH=/app/services/orchestrator", "ruler-offline-api"]:
                if cached: raise subprocess.CalledProcessError(1, args, stderr="API stopped")
                return "school/member/conversation\n"
            assert args[2] == "ruler-offline-sb" and "sbox_own" in args[-2]
            return '{"sbox_own":{"absent":true}}'
        if args[1] == "ps":
            if args[-1] == "id=other": return "other" if mode == "inspect_error" else ""
            assert "label=pico.ws=ruler-offline" in args
            return "own\nother\n"
        if args[1] == "rm": alive.discard("own"); return ""
        if "other" in args[4:] and mode != "api_dead":
            raise subprocess.CalledProcessError(1, args, stderr="inspect failed")
        return "\n".join(json.dumps({"id": box, "run_id": "1", "mounts": [{
            "Destination": "/workspace", "Source": "root/school/member/" + (
                "conversation" if box == "own" else "foreign")} ]}) for box in args[4:])
    monkeypatch.setattr(d.subprocess, "check_output", docker)
    if mode == "api_dead":
        del client._workspace_key
        assert d._StackPico.container_runs(client, "conversation") == {"own": "1"}
        cached = True
        e["sandbox_session_ids"] = ["sbox_own"]
        client.container_runs = lambda conv: d._StackPico.container_runs(client, conv)
        client.close_sandbox = lambda ids, deadline: d._StackPico.close_sandbox(client, ids, deadline)
        def broken(*a, **kw): raise OSError("API stopped")
        client.tasks = client.run = client.events = client.workspace = broken
        client.client.post = broken
        with pytest.raises(TimeoutError):
            d._quiesce(client, "conversation", e, client.release_by, cancel=True)
        assert "own" not in alive and "other" in alive
        assert e["cleanup"]["sandbox"] == {"sbox_own": {"absent": True}}
        assert sum(a[:5] == ["docker", "exec", "-e", "PYTHONPATH=/app/services/orchestrator", "ruler-offline-api"] for a in calls) == 1
    else:
        client._workspace_key = lambda conv: "school/member/conversation"
        with pytest.raises(subprocess.CalledProcessError) if mode == "inspect_error" else nullcontext():
            assert d._StackPico.container_runs(client, "conversation") == {"own": "1"}

@pytest.mark.parametrize("buffered,retries", [(True, 1), (False, 1), (True, 2), (False, 2)])
@pytest.mark.asyncio
async def test_review_preoutput_retry(buffered, retries):
    from pico_orchestrator.true_pi.runtime import _FailoverGate
    from pico_orchestrator.true_pi.timing import TurnTiming
    events, now = [], [0]
    async def emit(kind, payload):
        events.append({"type": kind, "payload": payload, "created_at": ( datetime(2026, 12, 4, tzinfo=UTC) + timedelta(seconds=now[0])).isoformat()})
    gate, timing = _FailoverGate(emit, ""), TurnTiming(0); timing.see("turn_start", {}, 0); await gate.emit("agent.step", {"phase": "model"})
    if not buffered: await gate.flush()
    for _ in range(retries):
        now[0] += 10; await gate.emit("agent.step", {"phase": "turn_end"}); await gate.emit("model.retry", {"delay_ms": 60000})
        now[0] += 60; timing.see("turn_start", {}, now[0]); await gate.emit("agent.step", {"phase": "model"})
    now[0] += 20; await gate.emit("message.delta", {"text": "answer"})
    await gate.emit("agent.step", {"phase": "turn_end"}); await gate.emit("agent.settled", {}); await gate.emit("run.timing", timing.payload(now[0])); assert d._active_seconds(events) == 10 * retries + 20
