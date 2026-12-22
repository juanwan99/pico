"""Disconnect propagation across pi-runner and ws-proxy (pico#1588)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import sys
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services"))
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app import llm_pass_router as lp
from app import ws_proxy_router as wpr
from pi_runner import app as pi_app
from pi_runner.policy import RunnerSettings
from pico_orchestrator import llm_file_pass as lfp
from pico_orchestrator import upstream
from pico_orchestrator.true_pi.runner import ProxyEntry, register_proxy, unregister_proxy
from pico_orchestrator.true_pi.tool_server import ToolServer

RUNNER_TOKEN = "t" * 32
LLM_TOKEN = "l" * 24
MODEL = "test-model"


class _Principal:
    def __init__(self, school_id: str = "school-a", member: str = "member-a") -> None:
        self.school_id = school_id
        self.membership_id = member
        self.scopes = ["ai:run"]


class _SlowGateway:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.completed: list[str] = []

    async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("q") or "")
        if mode == "fast":
            self.completed.append(mode)
            return {"ok": True, "q": mode}
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        self.completed.append(mode)
        return {"ok": True, "q": mode}


def _bind_loopback() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    sock.setblocking(False)
    return sock, int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _serve_asgi(app: FastAPI) -> AsyncIterator[str]:
    sock, port = _bind_loopback()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(task, timeout=2.0)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        sock.close()


async def _send_raw_post(
    port: int, path: str, token: str, payload: bytes
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    req = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + payload
    writer.write(req)
    await writer.drain()
    return reader, writer


async def _wait_peer_eof(reader: asyncio.StreamReader, event: asyncio.Event) -> None:
    try:
        with contextlib.suppress(OSError):
            while await reader.read(1):
                pass
    finally:
        event.set()


@contextlib.asynccontextmanager
async def _proxy_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[pi_app.Runner, str, int]]:
    monkeypatch.setenv("PICO_RUNNER_TOKEN", RUNNER_TOKEN)
    upstream.reset()
    api_app = FastAPI()
    api_app.include_router(wpr.router)
    api_app.include_router(lp.router)
    async with _serve_asgi(api_app) as api_url:
        settings = RunnerSettings(
            token=RUNNER_TOKEN,
            workspace_root=tmp_path / "ws",
            min_free_mb=0,
        )
        monkeypatch.setenv("PICO_API_BACKEND_PORT", api_url.rsplit(":", 1)[1])
        runner = pi_app.Runner(settings)
        async with _serve_asgi(pi_app.build_proxy_app(runner)) as proxy_url:
            port = int(proxy_url.rsplit(":", 1)[1])
            try:
                yield runner, proxy_url, port
            finally:
                runner.sessions.clear()
                upstream.reset()


async def _wait_until(pred: Any, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < deadline, "condition timed out"
        await asyncio.sleep(0.01)


async def _wait_eof_or_unblock(
    reader: asyncio.StreamReader, eof_event: asyncio.Event, unblock: asyncio.Event
) -> None:
    eof_task = asyncio.create_task(_wait_peer_eof(reader, eof_event))
    wait_task = asyncio.create_task(unblock.wait())
    await asyncio.wait({eof_task, wait_task}, return_when=asyncio.FIRST_COMPLETED)
    eof_task.cancel()
    wait_task.cancel()
    await asyncio.gather(eof_task, wait_task, return_exceptions=True)


def _http_reply(status: str, content_type: str, body: bytes) -> bytes:
    return (
        f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii") + body


def _attach_run(
    runner: pi_app.Runner,
    run_id: str,
    *,
    tool_url: str = "",
    tool_token: str = "",
    llm_upstream: str = "http://127.0.0.1:1/v1",
    slots: int = 1,
) -> tuple[SimpleNamespace, ProxyEntry]:
    session = SimpleNamespace(
        proxy_slots=asyncio.Semaphore(slots), proxy_waiting=0, api_port=int(lfp.api_port())
    )
    runner.sessions[run_id] = session  # type: ignore[assignment]
    entry = ProxyEntry(
        run_id=run_id,
        llm_token=LLM_TOKEN,
        llm_upstream=llm_upstream,
        llm_key="relay-key-1",
        tool_url=tool_url,
        tool_token=tool_token,
        model=MODEL,
        slots=asyncio.Semaphore(slots),
    )
    register_proxy(entry)
    return session, entry


async def _read_http_request(reader: asyncio.StreamReader) -> None:
    raw = await reader.readuntil(b"\r\n\r\n")
    cl = 0
    for line in raw.decode("latin-1").split("\r\n"):
        if line.lower().startswith("content-length:"):
            cl = int(line.split(":", 1)[1].strip())
    if cl:
        await reader.readexactly(cl)


async def test_a_run_goes_back_to_the_api_that_started_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release hands over with runs going: two APIs, each knows only its own runs."""

    async def api(name: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_http_request(reader)
        writer.write(_http_reply("200 OK", "text/plain", name))
        await writer.drain()
        writer.close()

    old = await asyncio.start_server(partial(api, b"old"), "127.0.0.1", 0)
    new = await asyncio.start_server(partial(api, b"new"), "127.0.0.1", 0)
    async with old, new, _proxy_stack(tmp_path, monkeypatch) as (runner, proxy_url, _):
        for run_id, srv in (("run-old", old), ("run-new", new)):
            monkeypatch.setenv("PICO_API_BACKEND_PORT", str(srv.sockets[0].getsockname()[1]))
            _attach_run(runner, run_id)
        async with httpx.AsyncClient(timeout=3.0) as client:
            said = [
                (await client.post(f"{proxy_url}/{path}", json={})).text
                for path in ("l/run-old/v1/responses", "l/run-new/v1/responses", "t/run-old/v1/tool")
            ]
        unregister_proxy("run-old")
        unregister_proxy("run-new")
    assert said == ["old", "new", "old"]


async def test_tool_disconnect_before_headers_cancels_tool_server_and_releases_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _SlowGateway()
    ts = ToolServer(principal=_Principal(), gateway=gw, run_id="run-disc-1")  # type: ignore[arg-type]
    tool_url = await ts.start()
    try:
        async with _proxy_stack(tmp_path, monkeypatch) as (runner, proxy_url, port):
            session, _ = _attach_run(runner, "run-disc-1", tool_url=tool_url, tool_token=ts.token)
            try:
                body = json.dumps({"tool": "web_search", "arguments": {"q": "slow"}}).encode()
                _, writer = await _send_raw_post(port, "/t/run-disc-1/v1/tool", ts.token, body)
                await asyncio.wait_for(gw.started.wait(), timeout=2.0)
                writer.close()
                await writer.wait_closed()

                await asyncio.wait_for(gw.cancelled.wait(), timeout=2.0)
                await _wait_until(lambda: len(ts.invocations) == 1)
                await _wait_until(lambda: session.proxy_slots._value == 1)
                assert gw.completed == []
                assert ts.invocations == [("web_search", {"q": "slow"}, False)]

                # Single proxy slot is back immediately; next call succeeds (not 429).
                async with httpx.AsyncClient(timeout=3.0) as client:
                    r = await client.post(
                        f"{proxy_url}/t/run-disc-1/v1/tool",
                        headers={"authorization": f"Bearer {ts.token}"},
                        json={"tool": "web_search", "arguments": {"q": "fast"}},
                    )
                assert r.status_code == 200
                assert ts.invocations[-1] == ("web_search", {"q": "fast"}, True)
                assert session.proxy_slots._value == 1
            finally:
                gw.release.set()
                unregister_proxy("run-disc-1")
    finally:
        await ts.stop()


@pytest.mark.parametrize("via_llm_pass", [False, True])
async def test_llm_disconnect_before_first_byte_releases_entry_and_relay_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_llm_pass: bool
) -> None:
    monkeypatch.setenv("PICO_UPSTREAM_KEY_MAX", "1")
    seen = 0
    head_sent = asyncio.Event()
    upstream_eof = asyncio.Event()
    unblock = asyncio.Event()

    async def fake_llm(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal seen
        try:
            await _read_http_request(reader)
            seen += 1
            if seen == 1:
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                await writer.drain()
                head_sent.set()
                await _wait_eof_or_unblock(reader, upstream_eof, unblock)
            else:
                writer.write(_http_reply("200 OK", "text/event-stream", b"data: ok\n\n"))
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    srv = await asyncio.start_server(fake_llm, "127.0.0.1", 0)
    llm_port = srv.sockets[0].getsockname()[1]
    run_id = "run-llm-pass" if via_llm_pass else "run-llm-1"
    try:
        async with _proxy_stack(tmp_path, monkeypatch) as (runner, proxy_url, port):
            if via_llm_pass:
                monkeypatch.setattr(lp, "_upstream_v1", lambda _s: f"http://127.0.0.1:{llm_port}/v1")
                target_up = lfp.pass_base_url(run_id)
            else:
                target_up = f"http://127.0.0.1:{llm_port}/v1"
            session, entry = _attach_run(runner, run_id, llm_upstream=target_up)
            try:
                payload = json.dumps({"model": MODEL, "messages": []}).encode()
                _, writer = await _send_raw_post(
                    port, f"/l/{run_id}/v1/chat/completions", LLM_TOKEN, payload
                )
                await asyncio.wait_for(head_sent.wait(), timeout=2.0)
                writer.close()
                await writer.wait_closed()

                await asyncio.wait_for(upstream_eof.wait(), timeout=2.0)
                await _wait_until(
                    lambda: (
                        session.proxy_slots._value == 1
                        and entry.slots._value == 1
                        and upstream.run_state(run_id).llm_started_at is None
                    )
                )
                assert upstream._COUNTS.get(("pi_step", "unreachable"), 0) == 0
                assert upstream._COUNTS.get(("pi_pass", "unreachable"), 0) == 0
                assert upstream.upstream_error(run_id) == ""
                assert upstream.llm_calls(run_id) == []
                async with httpx.AsyncClient(timeout=3.0) as client:
                    r = await client.post(
                        f"{proxy_url}/l/{run_id}/v1/chat/completions",
                        headers={"authorization": f"Bearer {LLM_TOKEN}"},
                        json={"model": MODEL, "messages": []},
                    )
                assert r.status_code == 200
                assert b"data: ok" in r.content
                assert upstream.upstream_error(run_id) == ""
                assert len(upstream.llm_calls(run_id)) == 1
            finally:
                unblock.set()
                unregister_proxy(run_id)
    finally:
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_open_request_ledger_records_retry_failures_and_pre_chunk_cancel() -> None:
    upstream.reset()
    run_id = "run-stop-ledger"
    modes = iter(("429", "504", "ok", "cancel"))
    head_sent = asyncio.Event()
    unblock = asyncio.Event()

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_http_request(reader)
            mode = next(modes)
            if mode in {"429", "504"}:
                writer.write(_http_reply(f"{mode} Error", "application/json", b"{}"))
            elif mode == "ok":
                writer.write(_http_reply("200 OK", "text/event-stream", b"data: ok\n\n"))
            else:
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
            await writer.drain()
            if mode == "cancel":
                head_sent.set()
                await asyncio.wait_for(unblock.wait(), timeout=5.0)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    srv = await asyncio.start_server(relay, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    target = f"http://127.0.0.1:{port}/v1/chat/completions"
    try:
        for status in (429, 504):
            with pytest.raises(wpr._Status) as err:
                await wpr._open(
                    "POST", target, {"content-type": "application/json"}, b"{}",
                    key="test-key", purpose="pi_step", bill_run=run_id,
                )
            assert err.value.status == status
        opened = await wpr._open(
            "POST", target, {"content-type": "application/json"}, b"{}",
            key="test-key", purpose="pi_step", bill_run=run_id,
        )
        assert opened[2].startswith(b"data: ok")
        await wpr._close_upstream(opened[0], opened[1], opened[4])
        task = asyncio.create_task(
            wpr._open(
                "POST", target, {"content-type": "application/json"}, b"{}",
                key="test-key", purpose="pi_step", bill_run=run_id,
            )
        )
        await asyncio.wait_for(head_sent.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        unblock.set()
        rows = upstream.llm_requests(run_id)
        assert [(r["outcome"], r["status"]) for r in rows] == [
            ("http", 429), ("http", 504), ("ok", 200), ("cancelled", None),
        ]
        assert all(isinstance(r["at"], float) and isinstance(r["mono"], float) for r in rows)
        assert rows[2]["first_mono"] is not None
    finally:
        unblock.set()
        srv.close()
        await srv.wait_closed()
        upstream.reset()


async def test_slow_response_and_error_statuses_pass_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = False
    gw = _SlowGateway()
    ts = ToolServer(
        principal=_Principal(),
        gateway=gw,  # type: ignore[arg-type]
        run_id="run-pass-1",
        spend_gate=lambda: blocked,
    )
    tool_url = await ts.start()

    next_status = ("400 Bad Request", b'{"error":"bad_upstream"}')

    async def status_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await _read_http_request(reader)
            writer.write(_http_reply(next_status[0], "application/json", next_status[1]))
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    srv = await asyncio.start_server(status_upstream, "127.0.0.1", 0)
    up_port = srv.sockets[0].getsockname()[1]
    try:
        async with _proxy_stack(tmp_path, monkeypatch) as (runner, proxy_url, _port):
            _attach_run(
                runner,
                "run-pass-1",
                tool_url=tool_url,
                tool_token=ts.token,
                llm_upstream=f"http://127.0.0.1:{up_port}/v1",
            )
            _attach_run(
                runner, "run-pass-5xx", tool_url=f"http://127.0.0.1:{up_port}", tool_token="tok"
            )
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    req = asyncio.create_task(
                        client.post(
                            f"{proxy_url}/t/run-pass-1/v1/tool",
                            headers={"authorization": f"Bearer {ts.token}"},
                            json={"tool": "web_search", "arguments": {"q": "slow"}},
                        )
                    )
                    await asyncio.wait_for(gw.started.wait(), timeout=2.0)
                    await asyncio.sleep(0.15)
                    gw.release.set()
                    ok_resp = await req
                    assert ok_resp.status_code == 200
                    assert ok_resp.json()["result"] == {"ok": True, "q": "slow"}

                    blocked = True
                    r409 = await client.post(
                        f"{proxy_url}/t/run-pass-1/v1/tool",
                        headers={"authorization": f"Bearer {ts.token}"},
                        json={"tool": "web_search", "arguments": {"q": "fast"}},
                    )
                    assert r409.status_code == 409
                    assert r409.json()["code"] == "spend.stop"

                    r403 = await client.post(
                        f"{proxy_url}/t/run-pass-1/v1/tool",
                        headers={"authorization": f"Bearer {ts.token}"},
                        json={"tool": "not_allowed", "arguments": {}},
                    )
                    assert r403.status_code == 403

                    r400 = await client.post(
                        f"{proxy_url}/l/run-pass-1/v1/chat/completions",
                        headers={"authorization": f"Bearer {LLM_TOKEN}"},
                        json={"model": MODEL, "messages": []},
                    )
                    assert r400.status_code == 400
                    assert r400.json() == {"error": "bad_upstream"}

                    next_status = ("503 Service Unavailable", b'{"error":"tool_down"}')
                    r503 = await client.post(
                        f"{proxy_url}/t/run-pass-5xx/v1/tool",
                        headers={"authorization": "Bearer tok"},
                        json={"tool": "web_search", "arguments": {}},
                    )
                    assert r503.status_code == 503
                    assert r503.json() == {"error": "tool_down"}
            finally:
                gw.release.set()
                unregister_proxy("run-pass-1")
                unregister_proxy("run-pass-5xx")
    finally:
        srv.close()
        await srv.wait_closed()
        await ts.stop()


async def test_disconnect_after_first_byte_closes_upstream_and_releases_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PICO_UPSTREAM_KEY_MAX", "1")
    seen = 0
    upstream_eof = asyncio.Event()
    unblock = asyncio.Event()

    async def stream_llm(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal seen
        try:
            await _read_http_request(reader)
            seen += 1
            if seen == 1:
                first = b"data: chunk1\n\n"
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                    + f"{len(first):x}\r\n".encode("ascii")
                    + first
                    + b"\r\n"
                )
                await writer.drain()
                await _wait_eof_or_unblock(reader, upstream_eof, unblock)
            else:
                writer.write(_http_reply("200 OK", "text/event-stream", b"data: chunk2\n\n"))
                await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    srv = await asyncio.start_server(stream_llm, "127.0.0.1", 0)
    llm_port = srv.sockets[0].getsockname()[1]
    try:
        async with _proxy_stack(tmp_path, monkeypatch) as (runner, proxy_url, port):
            session, entry = _attach_run(
                runner, "run-mid-1", llm_upstream=f"http://127.0.0.1:{llm_port}/v1"
            )
            try:
                payload = json.dumps({"model": MODEL, "messages": []}).encode()
                reader, writer = await _send_raw_post(
                    port, "/l/run-mid-1/v1/chat/completions", LLM_TOKEN, payload
                )
                buf = b""
                while b"chunk1" not in buf:
                    piece = await asyncio.wait_for(reader.read(4096), timeout=2.0)
                    assert piece, f"stream ended early: {buf!r}"
                    buf += piece
                writer.close()
                await writer.wait_closed()

                await asyncio.wait_for(upstream_eof.wait(), timeout=2.0)
                await _wait_until(
                    lambda: session.proxy_slots._value == 1 and entry.slots._value == 1
                )
                async with httpx.AsyncClient(timeout=3.0) as client:
                    r = await client.post(
                        f"{proxy_url}/l/run-mid-1/v1/chat/completions",
                        headers={"authorization": f"Bearer {LLM_TOKEN}"},
                        json={"model": MODEL, "messages": []},
                    )
                assert r.status_code == 200
                assert b"chunk2" in r.content
            finally:
                unblock.set()
                unregister_proxy("run-mid-1")
    finally:
        srv.close()
        await srv.wait_closed()


async def test_upstream_unreachable_and_concurrent_runs_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw_a, gw_b = _SlowGateway(), _SlowGateway()
    ts_a = ToolServer(
        principal=_Principal("school-a", "m-a"),
        gateway=gw_a,  # type: ignore[arg-type]
        run_id="run-iso-a",
    )
    ts_b = ToolServer(
        principal=_Principal("school-b", "m-b"),
        gateway=gw_b,  # type: ignore[arg-type]
        run_id="run-iso-b",
    )
    url_a, url_b = await ts_a.start(), await ts_b.start()
    dead_sock, dead_port = _bind_loopback()
    dead_sock.close()
    try:
        async with _proxy_stack(tmp_path, monkeypatch) as (runner, proxy_url, port):
            _attach_run(runner, "run-iso-a", tool_url=url_a, tool_token=ts_a.token)
            _attach_run(runner, "run-iso-b", tool_url=url_b, tool_token=ts_b.token)
            sess_dead, _ = _attach_run(
                runner, "run-dead", tool_url=f"http://127.0.0.1:{dead_port}", tool_token="tok"
            )
            try:
                body = json.dumps({"tool": "web_search", "arguments": {"q": "slow"}}).encode()
                _, writer_a = await _send_raw_post(port, "/t/run-iso-a/v1/tool", ts_a.token, body)
                async with httpx.AsyncClient(timeout=3.0) as client:
                    task_b = asyncio.create_task(
                        client.post(
                            f"{proxy_url}/t/run-iso-b/v1/tool",
                            headers={"authorization": f"Bearer {ts_b.token}"},
                            json={"tool": "web_search", "arguments": {"q": "slow"}},
                        )
                    )
                    await asyncio.wait_for(
                        asyncio.gather(gw_a.started.wait(), gw_b.started.wait()), timeout=2.0
                    )
                    writer_a.close()
                    await writer_a.wait_closed()
                    await asyncio.wait_for(gw_a.cancelled.wait(), timeout=2.0)
                    await _wait_until(lambda: len(ts_a.invocations) == 1)
                    assert not gw_b.cancelled.is_set()

                    gw_b.release.set()
                    resp_b = await task_b
                    assert resp_b.status_code == 200
                    assert ts_b.invocations == [("web_search", {"q": "slow"}, True)]
                    assert ts_a.invocations == [("web_search", {"q": "slow"}, False)]

                    r_dead = await client.post(
                        f"{proxy_url}/t/run-dead/v1/tool",
                        headers={"authorization": "Bearer tok"},
                        json={"tool": "web_search", "arguments": {"q": "fast"}},
                    )
                    assert r_dead.status_code == 502
                    assert r_dead.json()["code"] == "proxy.upstream_unreachable"
                    assert sess_dead.proxy_slots._value == 1
            finally:
                gw_a.release.set()
                gw_b.release.set()
                unregister_proxy("run-iso-a")
                unregister_proxy("run-iso-b")
                unregister_proxy("run-dead")
    finally:
        await ts_a.stop()
        await ts_b.stop()


@pytest.mark.parametrize("mod", [pi_app, wpr])
async def test_predisconnected_skips_work_and_same_tick_race_discards(mod: Any) -> None:
    class _FakeReq:
        def __init__(self, initial: bool) -> None:
            self._initial = initial

        async def is_disconnected(self) -> bool:
            return self._initial

        async def receive(self) -> dict[str, str]:
            return {"type": "http.disconnect"}

    started = False
    discarded: list[str] = []

    async def work() -> str:
        nonlocal started
        started = True
        return "opened-handle"

    async def discard(value: str) -> None:
        discarded.append(value)

    assert await mod._await_or_disconnect(_FakeReq(True), work(), discard) == (False, None)
    assert not started and discarded == []
    assert await mod._await_or_disconnect(_FakeReq(False), work(), discard) == (False, None)
    assert started and discarded == ["opened-handle"]


async def test_stream_predisconnected_preserves_relay_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream.reset()
    upstream.note_upstream_error("run-pre", 403, "forbidden")
    done_calls: list[int] = []

    async def boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("upstream.race must not start when already disconnected")

    monkeypatch.setattr(upstream, "race", boom)
    req = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=True))
    resp = await wpr._stream(
        "POST",
        "http://127.0.0.1:1/v1/chat/completions",
        {},
        b"{}",
        on_done=lambda: done_calls.append(1),
        call=upstream.Call("pi_step", run_id="run-pre"),
        run_id="run-pre",
        request=req,  # type: ignore[arg-type]
    )
    assert resp.status_code == 499 and len(done_calls) == 1
    assert upstream.upstream_error("run-pre") == "upstream 403 forbidden"
    upstream.reset()
