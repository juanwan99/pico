"""Browser extension bridge: ownership, origin, CDP relay and disconnect hooks."""

from __future__ import annotations

import sys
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

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))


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
    with pytest.raises(WebSocketDisconnect) as denied:
        client.websocket_connect(
            "/v1/browser-bridge/ws", headers={"origin": "chrome-extension://allowed"}
        ).__enter__()
    assert denied.value.code == 4401
    settings = Settings(pico_browser_extension_origins="", pico_openai_proxy_key="x" * 64)
    app.dependency_overrides[get_settings] = lambda: settings
    with pytest.raises(WebSocketDisconnect) as denied:
        client.websocket_connect(
            "/v1/browser-bridge/ws?ticket=t", headers={"origin": "chrome-extension://allowed"}
        ).__enter__()
    assert denied.value.code == 4403


def test_cdp_relay_is_raw_and_engine_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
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
        with client.websocket_connect(
            f"/internal/browser-bridge/cdp/{record.connection_id}", headers=internal
        ) as second:
            second.send_bytes(b"raw-cdp")
            assert plugin.receive_bytes() == b"raw-cdp"
            plugin.close()
            with pytest.raises(WebSocketDisconnect):
                second.receive_text()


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
