"""Browser extension bridge: ownership, origin, CDP relay and disconnect hooks."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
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

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))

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


@pytest.mark.asyncio
async def test_registry_replaces_only_same_person_and_calls_disconnect_once() -> None:
    registry = bridge.BrowserBridgeRegistry()
    calls: list[tuple[str, str]] = []
    one = FakeSocket()
    two = FakeSocket()
    other = FakeSocket()
    await registry.register(ticket(MEMBER_A), one, lambda reason: calls.append((MEMBER_A, reason)))
    await registry.register(ticket(MEMBER_B), other, lambda reason: calls.append((MEMBER_B, reason)))
    replacement = await registry.register(
        ticket(MEMBER_A), two, lambda reason: calls.append((MEMBER_A, reason))
    )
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
    record = await registry.register(ticket(MEMBER_A), plugin, reasons.append)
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
    record = await registry.register(ticket(MEMBER_A), plugin, reasons.append)
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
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
    record = await registry.register(ticket(MEMBER_A), plugin, reasons.append)
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    await registry.activate_engine(record, engine)
    await registry.queue_plugin_message(record, {"type": "websocket.receive", "text": "x"})
    assert record.engine is None
    assert record.state == "disconnected"
    assert plugin.closed == [(4002, "bridge.engine_closed")]
    assert reasons == ["engine_closed"]
    second, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, FakeSocket())
    assert second is None and error == "bridge.no_connection"


@pytest.mark.asyncio
async def test_active_engine_send_failure_closes_plugin_and_notifies_once() -> None:
    registry = bridge.BrowserBridgeRegistry()
    plugin = FakeSocket()
    engine = FailingAfterFirstSocket()
    reasons: list[str] = []
    record = await registry.register(ticket(MEMBER_A), plugin, reasons.append)
    attached, error = await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine)
    assert attached is record and error is None
    await registry.activate_engine(record, engine)
    await registry.queue_plugin_message(record, {"type": "websocket.receive", "text": "x"})
    await registry.queue_plugin_message(record, {"type": "websocket.receive", "text": "y"})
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

    old = await registry.register(ticket(MEMBER_A), old_plugin, fail)
    with pytest.raises(RuntimeError, match="callback failed"):
        await registry.register(ticket(MEMBER_A), new_plugin)
    assert old.state == "replaced"
    assert registry.get(old.connection_id) is old
    assert registry.connection_for(SCHOOL, MEMBER_A) is None
    assert new_plugin.closed == [(4003, "bridge.registration_failed")]


def test_real_uvicorn_rejection_preserves_websocket_close_reason() -> None:
    import asyncio

    import uvicorn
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
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        while not server.started:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]

        async def check() -> None:
            uri = f"ws://127.0.0.1:{port}/v1/browser-bridge/ws"
            with pytest.raises(ConnectionClosedError) as closed:
                async with wsc.connect(
                    uri, additional_headers={"Origin": "chrome-extension://allowed"}
                ) as socket:
                    await socket.recv()
            assert closed.value.code == 4401
            assert closed.value.reason.startswith("auth.missing:")
            with pytest.raises(InvalidStatus) as denied:
                await wsc.connect(uri, additional_headers={"Origin": "https://teacher.test"})
            assert denied.value.response.status_code == 403

        asyncio.run(check())
    finally:
        server.should_exit = True
        thread.join(timeout=5)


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
