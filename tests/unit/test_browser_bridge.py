"""Browser extension bridge: ownership, origin, CDP relay and disconnect hooks."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))

from app import browser_bridge as bridge
from app.edu_sso import WebTicket
from app.settings import Settings, get_settings

SCHOOL = "school-a"
MEMBER_A = "member-a"
MEMBER_B = "member-b"


class FakeSocket:
    def __init__(self) -> None:
        self.closed: list[tuple[int, str]] = []
        self.sent: list[tuple[str, str | bytes]] = []
        self.close_sent = asyncio.Event()
        self.accept = AsyncMock()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))
        self.close_sent.set()

    async def send_text(self, message: str) -> None:
        self.sent.append(("text", message))

    async def send_bytes(self, message: bytes) -> None:
        self.sent.append(("bytes", message))


class FailingSocket(FakeSocket):
    async def send_text(self, _message: str) -> None:
        raise RuntimeError("socket already closed")


class FailingAfterFirstSocket(FakeSocket):
    def __init__(self) -> None:
        super().__init__()
        self._sends = 0

    async def send_text(self, message: str) -> None:
        self._sends += 1
        if self._sends > 1:
            raise RuntimeError("socket already closed")
        await super().send_text(message)


class NullSessionContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_args):
        return None


def ticket(member: str) -> WebTicket:
    return WebTicket(SCHOOL, member, f"jti-{member}", 2_000_000_000, "edu")


async def _register_with_engine(registry, plugin, callback, member=MEMBER_A):
    record = await registry.register(ticket(member), plugin)
    engine = FakeSocket()
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, member, engine)
    assert attached is record and error is None
    assert registry.set_disconnect_callback(record.connection_id, engine, callback)
    return record


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", [False, True])
async def test_busy_engine_cannot_replace_or_clear_owner_callback(clear) -> None:
    registry = bridge.BrowserBridgeRegistry()
    record = await registry.register(ticket(MEMBER_A), FakeSocket())
    owner, other = FakeSocket(), FakeSocket()
    notified, rejected = [], []
    cid = record.connection_id
    assert await registry.attach_engine(cid, SCHOOL, MEMBER_A, owner) == (record, None)
    assert registry.set_disconnect_callback(cid, owner, notified.append)
    changed = registry.set_disconnect_callback(cid, other, None if clear else rejected.append)
    attached, error = await registry.attach_engine(cid, SCHOOL, MEMBER_A, other)
    assert attached is None and error == "bridge.engine_busy"
    await registry.plugin_disconnected(record, "disconnected")
    assert notified == ["disconnected"] and rejected == []
    assert not changed


@pytest.mark.asyncio
async def test_failed_engine_handshake_releases_callback_with_occupancy() -> None:
    registry = bridge.BrowserBridgeRegistry()
    record = await registry.register(ticket(MEMBER_A), FakeSocket())
    first, second = FakeSocket(), FakeSocket()
    calls = []
    cid = record.connection_id
    assert not registry.set_disconnect_callback(cid, first, calls.append)
    await registry.attach_engine(cid, SCHOOL, MEMBER_A, first)
    assert registry.set_disconnect_callback(cid, first, calls.append)
    await registry.detach_engine(record, first)
    assert record.disconnect_callback is None
    await registry.attach_engine(cid, SCHOOL, MEMBER_A, second)
    assert not registry.set_disconnect_callback(cid, first, calls.append)
    assert registry.set_disconnect_callback(cid, second, calls.append)
    assert registry.set_disconnect_callback(cid, second, None)
    await registry.plugin_disconnected(record, "disconnected")
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["plugin", "engine"])
async def test_reconnect_waits_for_disconnect_callback_only_for_same_person(end) -> None:
    registry = bridge.BrowserBridgeRegistry()
    started, release = asyncio.Event(), asyncio.Event()

    async def callback(reason):
        started.set()
        await release.wait()

    old = await _register_with_engine(registry, FakeSocket(), callback)
    disconnect = asyncio.create_task(
        registry.plugin_disconnected(old, "disconnected")
        if end == "plugin"
        else registry.engine_disconnected(old, old.engine, "engine_closed")
    )
    await asyncio.wait_for(started.wait(), 2)
    new = FakeSocket()
    attempted = asyncio.Event()

    async def register_again():
        attempted.set()
        await registry.register(ticket(MEMBER_A), new)

    reconnect = asyncio.create_task(register_again())
    try:
        await asyncio.wait_for(attempted.wait(), 2)
        other = await asyncio.wait_for(registry.register(ticket(MEMBER_B), FakeSocket()), 2)
        assert registry.connection_for(SCHOOL, MEMBER_B) is other
        new.accept.assert_not_awaited()
        assert registry.connection_for(SCHOOL, MEMBER_A) is None
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(disconnect, reconnect), 2)
    assert registry.connection_for(SCHOOL, MEMBER_A).plugin is new


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["plugin", "engine"])
async def test_disconnect_notifies_and_allows_reconnect_while_peer_close_waits(end) -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin, engine = FakeSocket(), FakeSocket()
    closing, release, notified = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_close(code, reason):
        closing.set()
        await release.wait()

    peer = engine if end == "plugin" else plugin
    peer.close = slow_close
    record = await registry.register(ticket(MEMBER_A), plugin)
    await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert registry.set_disconnect_callback(record.connection_id, engine, lambda _: notified.set())
    task = asyncio.create_task(
        registry.plugin_disconnected(record, "disconnected")
        if end == "plugin"
        else registry.engine_disconnected(record, engine, "engine_closed")
    )
    try:
        await asyncio.wait_for(closing.wait(), 2)
        await asyncio.wait_for(notified.wait(), 2)
        new = await asyncio.wait_for(registry.register(ticket(MEMBER_A), FakeSocket()), 2)
        assert registry.connection_for(SCHOOL, MEMBER_A) is new
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_peer", ["plugin", "engine"])
async def test_reconnect_waits_for_notification_but_not_close(monkeypatch, slow_peer) -> None:
    app, _ = _test_app(monkeypatch)
    registry = bridge.registry
    closing, closed = asyncio.Event(), asyncio.Event()
    notified, release = asyncio.Event(), asyncio.Event()
    relaying, stop = asyncio.Event(), asyncio.Event()

    async def slow_close(code, reason):
        closing.set()
        await closed.wait()

    async def callback(reason):
        assert reason == "replaced"
        notified.set()
        await release.wait()

    async def receive():
        relaying.set()
        await stop.wait()
        return {"type": "websocket.disconnect"}

    old, new = FakeSocket(), FakeSocket()
    record = await _register_with_engine(registry, old, callback)
    getattr(record, slow_peer).close = slow_close
    new.scope = {}
    new.headers = {"origin": "chrome-extension://allowed"}
    new.receive = receive
    settings = app.dependency_overrides[get_settings]()
    task = asyncio.create_task(bridge.browser_bridge_ws(new, "t", settings))
    try:
        await asyncio.wait_for(closing.wait(), 2)
        new.accept.assert_not_awaited()
        await asyncio.wait_for(notified.wait(), 2)
        new.accept.assert_not_awaited()
        assert registry.connection_for(SCHOOL, MEMBER_A) is None
        release.set()
        await asyncio.wait_for(relaying.wait(), 2)
        new.accept.assert_awaited_once()
        assert registry.connection_for(SCHOOL, MEMBER_A).plugin is new
    finally:
        closed.set()
        release.set()
        stop.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_registry_replaces_only_same_person_and_calls_disconnect_once() -> None:
    registry = bridge.BrowserBridgeRegistry()
    calls: list[tuple[str, str]] = []
    one = FakeSocket()
    two = FakeSocket()
    other = FakeSocket()
    await _register_with_engine(registry, one, lambda reason: calls.append((MEMBER_A, reason)))
    await _register_with_engine(registry, other, lambda r: calls.append((MEMBER_B, r)), MEMBER_B)
    replacement = await registry.register(ticket(MEMBER_A), two)
    await asyncio.wait_for(one.close_sent.wait(), 2)
    assert one.closed and "replaced" in one.closed[0][1]
    assert other.closed == []
    assert registry.connection_for(SCHOOL, MEMBER_A).plugin is two
    assert registry.connection_for(SCHOOL, MEMBER_B).plugin is other
    assert registry.get(replacement.connection_id).status == "connected"
    assert calls == [(MEMBER_A, "replaced")]


@pytest.mark.asyncio
async def test_plugin_disconnect_marks_record_and_notifies_once() -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin = FakeSocket()
    reasons: list[str] = []
    record = await _register_with_engine(registry, plugin, reasons.append)
    await registry.plugin_disconnected(record, "network_lost")
    await registry.plugin_disconnected(record, "network_lost_again")
    assert record.state == "disconnected"
    assert registry.get(record.connection_id) is record
    assert registry.connection_for(SCHOOL, MEMBER_A) is None
    assert reasons == ["network_lost"]


@pytest.mark.asyncio
async def test_initial_plugin_messages_are_flushed_to_first_engine_only() -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin = FakeSocket()
    engine = FakeSocket()
    record = await registry.register(ticket(MEMBER_A), plugin)
    queued = {"type": "websocket.receive", "text": "queued"}
    await registry.queue_plugin_message(record, queued)
    assert list(record.pending) == [queued]
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    await registry.activate_engine(record, engine)
    assert list(record.pending) == []
    assert record.engine is engine
    assert engine.sent == [("text", "queued")]


@pytest.mark.asyncio
async def test_engine_disconnect_closes_plugin_and_cannot_reconnect() -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin = FakeSocket()
    engine = FakeSocket()
    reasons: list[str] = []
    record = await registry.register(ticket(MEMBER_A), plugin)
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    assert registry.set_disconnect_callback(record.connection_id, engine, reasons.append)
    await registry.engine_disconnected(record, engine, "engine_closed")
    assert record.state == "disconnected"
    assert plugin.closed == [(4002, "bridge.engine_closed")]
    assert reasons == ["engine_closed"]
    second, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, FakeSocket())
    assert second is None and error == "bridge.no_connection"


@pytest.mark.asyncio
async def test_plugin_send_failure_closes_plugin_and_marks_connection_disconnected() -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin = FakeSocket()
    engine = FailingSocket()
    reasons: list[str] = []
    record = await registry.register(ticket(MEMBER_A), plugin)
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    assert registry.set_disconnect_callback(record.connection_id, engine, reasons.append)
    await registry.activate_engine(record, engine)
    await registry.queue_plugin_message(record, {"type": "websocket.receive", "text": "x"})
    assert record.engine is None
    assert record.state == "disconnected"
    assert plugin.closed == [(4002, "bridge.engine_closed")]
    assert reasons == ["engine_closed"]
    second, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, FakeSocket())
    assert second is None and error == "bridge.no_connection"


@pytest.mark.asyncio
async def test_queued_send_failure_closes_plugin_and_notifies_once() -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin = FakeSocket()
    engine = FailingAfterFirstSocket()
    reasons: list[str] = []
    record = await registry.register(ticket(MEMBER_A), plugin)
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    assert registry.set_disconnect_callback(record.connection_id, engine, reasons.append)
    await registry.queue_plugin_message(record, {"type": "websocket.receive", "text": "x"})
    await registry.queue_plugin_message(record, {"type": "websocket.receive", "text": "y"})
    await registry.activate_engine(record, engine)
    assert engine.sent == [("text", "x")]
    assert record.state == "disconnected"
    assert plugin.closed == [(4002, "bridge.engine_closed")]
    assert reasons == ["engine_closed"]


@pytest.mark.asyncio
async def test_replacement_callback_failure_does_not_revive_old_record() -> None:
    registry = bridge.BrowserBridgeRegistry()
    old_plugin = FakeSocket()
    new_plugin = FakeSocket()
    async def fail(_reason: str) -> None:
        raise RuntimeError("callback failed")

    old = await _register_with_engine(registry, old_plugin, fail)
    with pytest.raises(RuntimeError, match="callback failed"):
        await registry.register(ticket(MEMBER_A), new_plugin)
    assert old.state == "replaced"
    assert registry.get(old.connection_id) is old
    assert registry.connection_for(SCHOOL, MEMBER_A) is None
    new_plugin.accept.assert_not_awaited()
    assert new_plugin.closed == [(4003, "bridge.registration_failed")]


@pytest.mark.asyncio
async def test_replacement_not_available_until_old_callback_succeeds(monkeypatch) -> None:
    registry = bridge.BrowserBridgeRegistry()
    started, release = asyncio.Event(), asyncio.Event()

    async def fail(reason: str) -> None:
        started.set()
        await release.wait()
        raise RuntimeError("callback failed")

    old = await _register_with_engine(registry, FakeSocket(), fail)
    old_engine = old.engine
    monkeypatch.setattr(bridge.secrets, "token_urlsafe", Mock(side_effect=["new-id", "other-id"]))
    replacement = asyncio.create_task(registry.register(ticket(MEMBER_A), FakeSocket()))
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        # Both old relays can finish while the replacement is still stopping the task.
        await asyncio.wait_for(
            asyncio.gather(
                registry.plugin_disconnected(old, "disconnected"),
                registry.engine_disconnected(old, old_engine, "engine_closed"),
            ),
            2,
        )
        current = registry.connection_for(SCHOOL, MEMBER_A)
        attached, error = await registry.attach_engine("new-id", SCHOOL, MEMBER_A, FakeSocket())
        other = await asyncio.wait_for(registry.register(ticket(MEMBER_B), FakeSocket()), 2)
    finally:
        release.set()
        with pytest.raises(RuntimeError, match="callback failed"):
            await replacement
    assert attached is None and error == "bridge.no_connection"
    assert current is None and registry.get("new-id") is None
    assert registry.connection_for(SCHOOL, MEMBER_B) is other
    assert old.state == "replaced" and old.disconnect_callback is None


@pytest.mark.asyncio
async def test_plugin_send_disconnect_closes_engine_before_notification(monkeypatch) -> None:
    _test_app(monkeypatch)
    plugin, engine = FakeSocket(), FakeSocket()
    plugin.send_text = AsyncMock(side_effect=WebSocketDisconnect(1006))
    engine.headers = {
        "x-pico-runner-token": "r" * 32,
        "x-pico-school-id": SCHOOL,
        "x-pico-membership-id": MEMBER_A,
    }
    engine.receive = AsyncMock(return_value={"type": "websocket.receive", "text": "command"})
    calls = []

    async def callback(reason: str) -> None:
        calls.append((reason, list(engine.closed)))

    record = await bridge.registry.register(ticket(MEMBER_A), plugin)

    async def accept():
        assert bridge.registry.set_disconnect_callback(record.connection_id, engine, callback)

    engine.accept = accept
    await bridge.browser_bridge_cdp(engine, record.connection_id)
    await bridge.registry.plugin_disconnected(record, "disconnected")
    assert calls == [("disconnected", [(4000, "browser plugin disconnected")])]
    assert record.state == "disconnected"


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["plugin", "engine", "replacement"])
async def test_ended_record_releases_sockets_callback_and_frames(end: str) -> None:
    registry = bridge.BrowserBridgeRegistry()
    engine = FakeSocket()
    calls = []
    record = await registry.register(ticket(MEMBER_A), FakeSocket())
    await registry.queue_plugin_message(record, {"text": "early"})
    await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert registry.set_disconnect_callback(record.connection_id, engine, calls.append)
    if end == "plugin":
        await registry.plugin_disconnected(record, "disconnected")
    elif end == "engine":
        await registry.engine_disconnected(record, engine, "engine_closed")
    else:
        await registry.register(ticket(MEMBER_A), FakeSocket())
    assert registry.get(record.connection_id) is record
    assert record.plugin is None and record.engine is None
    assert record.disconnect_callback is None and len(calls) == 1
    assert not record.pending


@pytest.mark.asyncio
async def test_ended_history_evicts_oldest_without_evicting_live_person() -> None:
    registry = bridge.BrowserBridgeRegistry()
    live = await registry.register(ticket(MEMBER_B), FakeSocket())
    first = await registry.register(ticket(MEMBER_A), FakeSocket())
    await registry.plugin_disconnected(first, "disconnected")
    for _ in range(bridge.MAX_ENDED_CONNECTIONS):
        latest = await registry.register(ticket(MEMBER_A), FakeSocket())
        await registry.plugin_disconnected(latest, "disconnected")
    assert registry.get(first.connection_id) is None
    assert registry.get(latest.connection_id) is latest
    assert registry.get(live.connection_id) is live


@pytest.mark.asyncio
async def test_failed_handshake_keeps_frames_for_first_accepted_engine(monkeypatch) -> None:
    _test_app(monkeypatch)
    registry = bridge.registry
    record = await registry.register(ticket(MEMBER_A), FakeSocket())
    await registry.queue_plugin_message(record, {"text": "before"})
    failed = FakeSocket()
    failed.headers = {
        "x-pico-runner-token": "r" * 32,
        "x-pico-school-id": SCHOOL,
        "x-pico-membership-id": MEMBER_A,
    }

    async def reject() -> None:
        await registry.queue_plugin_message(record, {"bytes": b"during"})
        raise WebSocketDisconnect(1006)

    failed.accept = reject
    with pytest.raises(WebSocketDisconnect):
        await bridge.browser_bridge_cdp(failed, record.connection_id)
    await registry.queue_plugin_message(record, {"text": "retry"})
    engine = FakeSocket()
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    await registry.activate_engine(record, engine)
    assert engine.sent == [("text", "before"), ("bytes", b"during"), ("text", "retry")]
    assert not failed.sent and not record.pending


@pytest.mark.asyncio
async def test_new_frame_during_flush_stays_behind_pending_frames() -> None:
    registry = bridge.BrowserBridgeRegistry()
    record = await registry.register(ticket(MEMBER_A), FakeSocket())

    class SlowEngine(FakeSocket):
        async def send_text(self, message: str) -> None:
            await super().send_text(message)
            if message == "1":
                await registry.queue_plugin_message(record, {"text": "3"})

    engine = SlowEngine()
    for frame in ("1", "2"):
        await registry.queue_plugin_message(record, {"text": frame})
    await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    await registry.activate_engine(record, engine)
    await registry.queue_plugin_message(record, {"text": "4"})
    assert engine.sent == [("text", str(i)) for i in range(1, 5)]


@contextmanager
def _running_uvicorn(server):
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = monotonic() + 5
        while not server.started:
            if not thread.is_alive():
                raise RuntimeError("Uvicorn exited during startup")
            if monotonic() >= deadline:
                raise TimeoutError("Uvicorn startup timed out")
            thread.join(timeout=0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_uvicorn_startup_thread_exit_fails_promptly(monkeypatch) -> None:
    server = uvicorn.Server(uvicorn.Config(FastAPI(), log_config=None))
    monkeypatch.setattr(server, "run", lambda: None)
    with pytest.raises(RuntimeError, match="exited"), _running_uvicorn(server):
        pytest.fail("server never started")


def test_uvicorn_startup_timeout(monkeypatch) -> None:
    server = uvicorn.Server(uvicorn.Config(FastAPI(), log_config=None))
    monkeypatch.setattr(sys.modules[__name__], "monotonic", Mock(side_effect=[0, 60]))
    monkeypatch.setattr(threading, "Thread", Mock())
    with pytest.raises(TimeoutError), _running_uvicorn(server):
        pytest.fail("server never started")


def test_real_uvicorn_rejection_preserves_websocket_close_reason(caplog, monkeypatch) -> None:
    import websockets.asyncio.client as wsc
    from websockets.exceptions import ConnectionClosedError, InvalidStatus

    settings = Settings(
        pico_browser_extension_origins="chrome-extension://allowed",
        pico_openai_proxy_key="x" * 64,
    )
    app = FastAPI()
    app.include_router(bridge.router)
    app.dependency_overrides[get_settings] = lambda: settings
    bridge.registry.clear()
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    monkeypatch.setattr(logging.getLogger("uvicorn"), "propagate", True)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None)
    server = uvicorn.Server(config)
    with _running_uvicorn(server) as port:

        async def check() -> None:
            uri = f"ws://127.0.0.1:{port}/v1/browser-bridge/ws"
            with pytest.raises(ConnectionClosedError) as closed:
                async with wsc.connect(
                    uri, additional_headers={"Origin": "chrome-extension://allowed"}
                ) as socket:
                    await socket.recv()
            assert closed.value.rcvd.code == 4401
            assert closed.value.rcvd.reason.startswith("auth.missing:")
            with pytest.raises(InvalidStatus) as denied:
                await wsc.connect(
                    uri + "?ticket=unused-browser-ticket", origin="https://teacher.test"
                )
            assert denied.value.response.status_code == 403
            settings.pico_browser_extension_origins = ""
            for origin in ("https://teacher.test", None):
                with pytest.raises(InvalidStatus) as denied:
                    async with wsc.connect(uri, origin=origin):
                        pytest.fail("unexpected handshake with disabled bridge")
                assert denied.value.response.status_code == 403
            async with wsc.connect(
                uri + "?ticket=misdirected-ticket", origin="chrome-extension://allowed"
            ) as socket:
                with pytest.raises(ConnectionClosedError) as disabled:
                    await socket.recv()
                assert disabled.value.rcvd.code == 4403
                assert disabled.value.rcvd.reason.startswith("bridge.disabled:")

        asyncio.run(check())
    assert caplog.text.count("WebSocket /v1/browser-bridge/ws") >= 3
    assert "unused-browser-ticket" not in caplog.text
    assert "misdirected-ticket" not in caplog.text


def _test_app(monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, TestClient]:
    settings = Settings(
        pico_browser_extension_origins="chrome-extension://allowed",
        pico_openai_proxy_key="x" * 64,
    )
    app = FastAPI()
    app.include_router(bridge.router)
    app.dependency_overrides[get_settings] = lambda: settings
    monkeypatch.setattr(bridge, "request_on_loopback_socket", lambda request: True)
    monkeypatch.setenv("PICO_RUNNER_TOKEN", "r" * 32)
    async def fake_consume(token, session, settings):
        return ticket(MEMBER_A)
    monkeypatch.setattr(bridge, "consume_browser_ticket", fake_consume)
    monkeypatch.setattr(bridge, "session_factory", lambda: lambda: NullSessionContext())
    bridge.registry.clear()
    return app, TestClient(app)


def test_origin_and_empty_configuration_are_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    app, client = _test_app(monkeypatch)
    with pytest.raises(WebSocketDisconnect) as denied:
        client.websocket_connect(
            "/v1/browser-bridge/ws?ticket=t", headers={"origin": "https://teacher.test"}
        ).__enter__()
    assert denied.value.code == 4403
    with pytest.raises(WebSocketDisconnect) as denied:
        client.websocket_connect("/v1/browser-bridge/ws?ticket=t").__enter__()
    assert denied.value.code == 4403
    with client.websocket_connect(
        "/v1/browser-bridge/ws", headers={"origin": "chrome-extension://allowed"}
    ) as socket:
        with pytest.raises(WebSocketDisconnect) as denied:
            socket.receive_text()
        assert denied.value.code == 4401
    settings = Settings(pico_browser_extension_origins="", pico_openai_proxy_key="x" * 64)
    app.dependency_overrides[get_settings] = lambda: settings
    with client.websocket_connect(
        "/v1/browser-bridge/ws?ticket=t", headers={"origin": "chrome-extension://allowed"}
    ) as socket:
        with pytest.raises(WebSocketDisconnect) as denied:
            socket.receive_text()
        assert denied.value.code == 4403


@pytest.mark.parametrize(
    "origins,origin",
    [
        ("chrome-extension://allowed,https://teacher.test", "https://teacher.test"),
        ("chrome-extension://allowed,https://teacher.test", "chrome-extension://other"),
        ("", "https://teacher.test"),
        ("", None),
    ],
)
def test_denied_origin_never_completes_handshake(monkeypatch, origins, origin) -> None:
    app, client = _test_app(monkeypatch)
    settings = app.dependency_overrides[get_settings]()
    settings.pico_browser_extension_origins = origins
    consume = AsyncMock(return_value=ticket(MEMBER_A))
    monkeypatch.setattr(bridge, "consume_browser_ticket", consume)
    with pytest.raises(WebSocketDisconnect) as denied, client.websocket_connect(
        "/v1/browser-bridge/ws?ticket=t", headers={"origin": origin} if origin else {}
    ):
        pytest.fail("unexpected handshake")
    assert denied.value.reason.startswith("auth.origin_denied:")
    consume.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail,error", [("unexpected", TypeError), ({"code": "auth.expired"}, KeyError)]
)
async def test_malformed_ticket_error_is_not_masked(monkeypatch, detail, error) -> None:
    app, _ = _test_app(monkeypatch)
    plugin = FakeSocket()
    plugin.scope = {}
    plugin.headers = {"origin": "chrome-extension://allowed"}
    monkeypatch.setattr(
        bridge, "consume_browser_ticket", AsyncMock(side_effect=HTTPException(401, detail))
    )
    with pytest.raises(error):
        await bridge.browser_bridge_ws(plugin, "t", app.dependency_overrides[get_settings]())
    plugin.accept.assert_not_awaited()


def test_cdp_relay_is_raw_and_engine_closure_ends_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    _app, client = _test_app(monkeypatch)
    headers = {"origin": "chrome-extension://allowed"}
    with client.websocket_connect("/v1/browser-bridge/ws?ticket=t", headers=headers) as plugin:
        record = bridge.registry.connection_for(SCHOOL, MEMBER_A)
        assert record is not None
        internal = {
            "x-pico-runner-token": "r" * 32,
            "x-pico-school-id": SCHOOL,
            "x-pico-membership-id": MEMBER_A,
        }
        with client.websocket_connect(
            f"/internal/browser-bridge/cdp/{record.connection_id}", headers=internal
        ) as engine:
            with pytest.raises(WebSocketDisconnect) as busy:
                client.websocket_connect(
                    f"/internal/browser-bridge/cdp/{record.connection_id}", headers=internal
                ).__enter__()
            assert busy.value.code == 4403
            plugin.send_text('{"id":1,"method":"Target.getTargets"}')
            assert engine.receive_text() == '{"id":1,"method":"Target.getTargets"}'
            engine.send_text('{"method":"Target.attachedToTarget"}')
            assert plugin.receive_text() == '{"method":"Target.attachedToTarget"}'
        with pytest.raises(WebSocketDisconnect) as denied:
            client.websocket_connect(
                f"/internal/browser-bridge/cdp/{record.connection_id}", headers=internal
            ).__enter__()
        assert denied.value.code == 4403

def test_internal_cdp_requires_token_and_matching_person(monkeypatch: pytest.MonkeyPatch) -> None:
    _app, client = _test_app(monkeypatch)
    with client.websocket_connect(
        "/v1/browser-bridge/ws?ticket=t", headers={"origin": "chrome-extension://allowed"}
    ):
        record = bridge.registry.connection_for(SCHOOL, MEMBER_A)
        assert record is not None
        for headers in (
            {},
            {"x-pico-runner-token": "r" * 32, "x-pico-school-id": SCHOOL, "x-pico-membership-id": MEMBER_B},
        ):
            with pytest.raises(WebSocketDisconnect) as denied:
                client.websocket_connect(
                    f"/internal/browser-bridge/cdp/{record.connection_id}", headers=headers
                ).__enter__()
            assert denied.value.code in {4401, 4403}


@pytest.mark.asyncio
async def test_registry_kind_isolates_browser_and_desk_for_same_person() -> None:
    registry = bridge.BrowserBridgeRegistry()
    browser_sock = FakeSocket()
    desk_sock = FakeSocket()
    desk_sock_2 = FakeSocket()
    browser_calls: list[str] = []
    desk_calls: list[str] = []

    browser_rec = await _register_with_engine(registry, browser_sock, browser_calls.append)
    desk_rec = await registry.register(
        ticket(MEMBER_A),
        desk_sock,
        kind="desk",
        accept=False,
        caps=("computer",),
        screen={"w": 1280, "h": 720},
    )
    desk_sock.accept.assert_not_awaited()
    assert desk_rec.kind == "desk"
    assert desk_rec.caps == ("computer",)
    assert desk_rec.screen == {"w": 1280, "h": 720}
    assert registry.connection_for(SCHOOL, MEMBER_A) is browser_rec
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="browser") is browser_rec
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is desk_rec

    # Cross-kind attach is rejected
    assert await registry.attach_engine(
        desk_rec.connection_id, SCHOOL, MEMBER_A, FakeSocket(), kind="browser"
    ) == (None, "bridge.kind_mismatch")
    assert await registry.attach_engine(
        browser_rec.connection_id, SCHOOL, MEMBER_A, FakeSocket(), kind="desk"
    ) == (None, "bridge.kind_mismatch")

    desk_engine = FakeSocket()
    assert await registry.attach_engine(
        desk_rec.connection_id, SCHOOL, MEMBER_A, desk_engine, kind="desk"
    ) == (desk_rec, None)
    assert registry.set_disconnect_callback(desk_rec.connection_id, desk_engine, desk_calls.append)

    # Replacing desk does not disturb browser
    desk_rec_2 = await registry.register(
        ticket(MEMBER_A), desk_sock_2, kind="desk", accept=False
    )
    await asyncio.wait_for(desk_sock.close_sent.wait(), 2)
    assert desk_rec.state == "replaced"
    assert desk_calls == ["replaced"]
    assert browser_calls == []
    assert browser_rec.state == "connected"
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="browser") is browser_rec
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is desk_rec_2


@pytest.mark.asyncio
async def test_slow_browser_disconnect_does_not_block_same_person_desk_register() -> None:
    registry = bridge.BrowserBridgeRegistry()
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_cb(_reason: str) -> None:
        started.set()
        await release.wait()

    old_browser = await _register_with_engine(registry, FakeSocket(), slow_cb)
    disc = asyncio.create_task(registry.plugin_disconnected(old_browser, "disconnected"))
    await asyncio.wait_for(started.wait(), 2)
    try:
        desk = await asyncio.wait_for(
            registry.register(ticket(MEMBER_A), FakeSocket(), kind="desk", accept=False), 2
        )
        assert registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is desk
    finally:
        release.set()
        await asyncio.wait_for(disc, 2)


@pytest.mark.asyncio
async def test_release_engine_keeps_desk_connected_and_sends_stop() -> None:
    registry = bridge.BrowserBridgeRegistry()
    desk_sock = FakeSocket()
    engine1 = FakeSocket()
    engine2 = FakeSocket()
    calls: list[str] = []

    record = await registry.register(
        ticket(MEMBER_A), desk_sock, kind="desk", accept=False, caps=("computer",)
    )
    await registry.queue_plugin_message(record, {"text": "stale"})
    assert await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, engine1, kind="desk"
    ) == (record, None)
    assert registry.set_disconnect_callback(record.connection_id, engine1, calls.append)
    await registry.release_engine(record, engine1)

    assert record.state == "connected"
    assert record.engine is None
    assert not record.engine_ready
    assert record.disconnect_callback is None
    assert not record.pending
    assert calls == []
    assert desk_sock.sent == [("text", '{"t": "stop"}')]

    assert await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, engine2, kind="desk"
    ) == (record, None)


@pytest.mark.asyncio
async def test_release_engine_blocks_second_caller_until_stop_sent_and_dedups_stop() -> None:
    registry = bridge.BrowserBridgeRegistry()
    desk_sock = FakeSocket()
    engine1, engine2 = FakeSocket(), FakeSocket()
    sending, allow_finish = asyncio.Event(), asyncio.Event()
    orig_send = desk_sock.send_text

    async def slow_send(message: str) -> None:
        sending.set()
        await allow_finish.wait()
        await orig_send(message)

    desk_sock.send_text = slow_send  # type: ignore[method-assign]
    record = await registry.register(
        ticket(MEMBER_A), desk_sock, kind="desk", accept=False, caps=("computer",)
    )
    assert await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, engine1, kind="desk"
    ) == (record, None)

    first_release = asyncio.create_task(registry.release_engine(record, engine1))
    await asyncio.wait_for(sending.wait(), 2)
    second_release = asyncio.create_task(registry.release_engine(record, engine1))
    try:
        # While stop is still in flight, a second caller cannot cut in ahead of stop.
        await registry.queue_plugin_message(record, {"text": '{"t":"result","id":"late"}'})
        assert not record.pending
        assert await registry.attach_engine(
            record.connection_id, SCHOOL, MEMBER_A, engine2, kind="desk"
        ) == (None, "bridge.engine_busy")
    finally:
        allow_finish.set()
        await asyncio.wait_for(asyncio.gather(first_release, second_release), 2)

    await registry.queue_plugin_message(record, {"text": '{"t":"event","kind":"idle"}'})
    assert not record.pending and desk_sock.sent == [("text", '{"t": "stop"}')]
    assert await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, engine2, kind="desk"
    ) == (record, None)
    await registry.activate_engine(record, engine2)
    assert engine2.sent == []


@pytest.mark.asyncio
async def test_release_engine_notifies_callback_when_stop_send_fails() -> None:
    registry, desk_sock, engine1 = bridge.BrowserBridgeRegistry(), FakeSocket(), FakeSocket()
    desk_sock.send_text = AsyncMock(side_effect=RuntimeError("closed"))  # type: ignore[method-assign]
    calls: list[str] = []
    rec = await registry.register(ticket(MEMBER_A), desk_sock, kind="desk", accept=False)
    assert await registry.attach_engine(rec.connection_id, SCHOOL, MEMBER_A, engine1, kind="desk") == (rec, None)
    assert registry.set_disconnect_callback(rec.connection_id, engine1, calls.append)
    await registry.release_engine(rec, engine1)
    assert rec.state == "disconnected" and calls == ["disconnected"]
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is None
    await registry.plugin_disconnected(rec, "disconnected")
    assert calls == ["disconnected"]


