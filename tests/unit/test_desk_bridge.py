"""Desk bridge: pico-desk ticket, hello scaling, kind isolation, ops relay and disconnect."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import jwt
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosedError
from websockets.sync.client import connect as ws_connect

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))

from app import browser_bridge as bridge
from app import db as dbmod
from app import desk_bridge
from app.edu_sso import (
    BROWSER_AUD,
    DESK_AUD,
    WEB_AUD,
    WebTicket,
    consume_desk_ticket,
    decode_web_ticket,
)
from app.edu_sso import router as edu_sso_router
from app.settings import Settings, get_settings

EDU_ISS = "https://edu.example.test/iss/pico"
EDU_SECRET = "desk-test-secret-at-least-32-bytes!!"
RUNNER_TOKEN = "r" * 32
SCHOOL = "627bcf3a-a9a8-4047-afcc-3d4878e2a7af"
MEMBER_A = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
MEMBER_B = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"


def _settings(**kwargs) -> Settings:
    base = {
        "pico_jwt_secret": "test-secret-at-least-32-bytes-long!!",
        "pico_jwt_iss": "pico-test-issuer",
        "pico_jwt_aud": "pico-api",
        "pico_edu_iss": EDU_ISS,
        "pico_edu_jwt_secret": EDU_SECRET,
        "pico_accept_test_issuer": False,
        "pico_env": "production",
        "pico_openai_proxy_key": "x" * 64,
        "pico_browser_extension_origins": "chrome-extension://allowed",
    }
    base.update(kwargs)
    return Settings(**base)


def _mint_ticket(
    *,
    aud: object = DESK_AUD,
    jti: str = "jti-desk-1",
    member: str = MEMBER_A,
    exp_offset: int = 90,
    iat_offset: int = 0,
    include_aud: bool = True,
) -> str:
    now = int(time.time())
    payload: dict[str, object] = {
        "iss": EDU_ISS,
        "iat": now + iat_offset,
        "exp": now + exp_offset,
        "school_id": SCHOOL,
        "membership_id": member,
        "sub": f"{SCHOOL}:{member}",
        "jti": jti,
    }
    if include_aud:
        payload["aud"] = aud
    return jwt.encode(payload, EDU_SECRET, algorithm="HS256")


def _hello(
    *,
    w: int = 1920,
    h: int = 1080,
    caps: list[str] | None = None,
    **overrides: object,
) -> dict[str, object]:
    frame: dict[str, object] = {
        "t": "hello",
        "proto": 1,
        "app": "0.1.0",
        "os": "win11",
        "caps": ["computer"] if caps is None else caps,
        "screen": {"w": w, "h": h},
    }
    frame.update(overrides)
    return frame


def _internal_headers(member: str = MEMBER_A, token: str = RUNNER_TOKEN) -> dict[str, str]:
    headers = {
        "x-pico-school-id": SCHOOL,
        "x-pico-membership-id": member,
    }
    if token:
        headers["x-pico-runner-token"] = token
    return headers


def _pack_binary_frame(header: dict[str, object], payload: bytes) -> bytes:
    head = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(head)) + head + payload


class _FakeSocket:
    def __init__(self) -> None:
        self.closed: list[tuple[int, str]] = []
        self.sent: list[tuple[str, str | bytes]] = []
        self.accept = AsyncMock()
        self.scope: dict[str, object] = {}
        self.headers: dict[str, str] = {}

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))

    async def send_text(self, message: str) -> None:
        self.sent.append(("text", message))

    async def send_bytes(self, message: bytes) -> None:
        self.sent.append(("bytes", message))

    async def send_json(self, data: dict[str, object]) -> None:
        self.sent.append(("text", json.dumps(data)))


class _FailingSocket(_FakeSocket):
    async def send_text(self, _message: str) -> None:
        raise RuntimeError("socket closed")


@pytest.fixture
def desk_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/desk-bridge.db")
    monkeypatch.setenv("PICO_RUNNER_TOKEN", RUNNER_TOKEN)
    monkeypatch.setattr(bridge, "request_on_loopback_socket", lambda _req: True)
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    bridge.registry.clear()
    settings = _settings()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await dbmod.init_db()
        yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(edu_sso_router)
    app.include_router(bridge.router)
    app.include_router(desk_bridge.router)
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as client:
        yield client, settings
    bridge.registry.clear()
    dbmod._engine = None
    dbmod._Session = None
    get_settings.cache_clear()


# 1. Valid desk ticket + hello + 5 screen sizes


@pytest.mark.parametrize(
    "raw_w,raw_h,expected",
    [
        (1920, 1080, {"w": 1280, "h": 720}),
        (1920, 1200, {"w": 1280, "h": 800}),
        (1366, 768, {"w": 1280, "h": 720}),
        (1024, 768, {"w": 1024, "h": 768}),
        (3840, 2160, {"w": 1280, "h": 720}),
    ],
)
def test_scale_screen_five_canonical_sizes(
    raw_w: int, raw_h: int, expected: dict[str, int]
) -> None:
    assert desk_bridge.scale_screen(raw_w, raw_h) == expected


@pytest.mark.parametrize(
    "raw_w,raw_h",
    [
        (0, 1080),
        (-1, 1080),
        (1920, 0),
        (1920, -720),
        (1920.0, 1080),
        (1920, 1080.5),
        (True, 1080),
        (1920, False),
        (None, 1080),
        ("1920", 1080),
    ],
)
def test_scale_screen_rejects_non_positive_or_non_int(raw_w: object, raw_h: object) -> None:
    with pytest.raises(ValueError):
        desk_bridge.scale_screen(raw_w, raw_h)


@pytest.mark.parametrize(
    "raw_w,raw_h,expected,headers",
    [
        (1920, 1080, {"w": 1280, "h": 720}, {}),
        (1920, 1200, {"w": 1280, "h": 800}, {"origin": "https://any.example.test"}),
        (1366, 768, {"w": 1280, "h": 720}, {}),
        (1024, 768, {"w": 1024, "h": 768}, {}),
        (3840, 2160, {"w": 1280, "h": 720}, {}),
    ],
)
def test_valid_desk_ticket_and_hello_registers_kind_and_screen(
    desk_client, raw_w: int, raw_h: int, expected: dict[str, int], headers: dict[str, str]
) -> None:
    client, _ = desk_client
    token = _mint_ticket(jti=f"desk-{raw_w}x{raw_h}")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={token}", headers=headers) as ws:
        ws.send_json(_hello(w=raw_w, h=raw_h, caps=["computer", "fs.read"]))
        reply = ws.receive_json()
        assert reply["t"] == "hello_ok"
        assert reply["proto"] == 1
        assert reply["screen"] == expected
        record = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        assert record is not None
        assert record.connection_id == reply["conn"]
        assert record.kind == "desk"
        assert record.school_id == SCHOOL
        assert record.membership_id == MEMBER_A
        assert record.caps == ("computer", "fs.read")
        assert record.screen == expected
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="browser") is None


# 2. Ticket negative cases & post-handshake expiry


def test_desk_ticket_leeway_is_zero_and_ttl_error_label() -> None:
    settings = _settings()
    expired_1s = _mint_ticket(jti="exp-1s", iat_offset=-60, exp_offset=-1)
    with pytest.raises(HTTPException) as exc:
        decode_web_ticket(expired_1s, settings, audience=DESK_AUD)
    assert exc.value.detail["code"] == "auth.expired"

    for aud, label in (
        (WEB_AUD, "web ticket"),
        (BROWSER_AUD, "browser ticket"),
        (DESK_AUD, "desk ticket"),
    ):
        long_ttl = _mint_ticket(aud=aud, jti=f"ttl-{aud}", exp_offset=600)
        with pytest.raises(HTTPException) as exc:
            decode_web_ticket(long_ttl, settings, audience=aud)
        assert exc.value.detail["code"] == "auth.invalid"
        assert exc.value.detail["message"] == f"{label} ttl too long"


@pytest.mark.parametrize(
    "case,expected_prefix",
    [
        ("missing", "auth.missing:"),
        ("expired_1s", "auth.expired:"),
        ("web", "auth.aud_mismatch:"),
        ("api", "auth.aud_mismatch:"),
        ("api_no_aud", "auth.aud_mismatch:"),
        ("browser", "auth.aud_mismatch:"),
        ("multi_aud", "auth.aud_mismatch:"),
        ("replay", "auth.invalid: ticket already used"),
    ],
)
def test_desk_ws_rejects_invalid_and_replayed_tickets(
    desk_client, case: str, expected_prefix: str
) -> None:
    client, _ = desk_client
    active_token = _mint_ticket(jti="active-desk")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={active_token}") as live:
        live.send_json(_hello())
        assert live.receive_json()["t"] == "hello_ok"
        owner = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        assert owner is not None

        url_map = {
            "missing": "/v1/desk-bridge/ws",
            "expired_1s": "/v1/desk-bridge/ws?ticket="
            + _mint_ticket(jti="exp-ws", iat_offset=-60, exp_offset=-1),
            "web": "/v1/desk-bridge/ws?ticket=" + _mint_ticket(aud=WEB_AUD, jti="web-ws"),
            "api": "/v1/desk-bridge/ws?ticket=" + _mint_ticket(aud="pico-api", jti="api-ws"),
            "api_no_aud": "/v1/desk-bridge/ws?ticket="
            + _mint_ticket(include_aud=False, jti="noaud-ws"),
            "browser": "/v1/desk-bridge/ws?ticket="
            + _mint_ticket(aud=BROWSER_AUD, jti="br-ws"),
            "multi_aud": "/v1/desk-bridge/ws?ticket="
            + _mint_ticket(aud=[WEB_AUD, DESK_AUD], jti="multi-ws"),
            "replay": f"/v1/desk-bridge/ws?ticket={active_token}",
        }
        with client.websocket_connect(url_map[case]) as bad:
            with pytest.raises(WebSocketDisconnect) as closed:
                bad.receive_text()
            assert closed.value.code == 4401
            assert closed.value.reason.startswith(expected_prefix)
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is owner


def test_desk_ticket_rejected_by_web_consume_and_browser_bridge(desk_client) -> None:
    client, _ = desk_client
    desk_for_web = _mint_ticket(jti="desk-on-web")
    resp = client.post("/v1/edu-sso/consume", json={"ticket": desk_for_web})
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "auth.aud_mismatch"

    desk_for_browser = _mint_ticket(jti="desk-on-browser")
    with client.websocket_connect(
        f"/v1/browser-bridge/ws?ticket={desk_for_browser}",
        headers={"origin": "chrome-extension://allowed"},
    ) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 4401
        assert closed.value.reason.startswith("auth.aud_mismatch:")


def test_active_desk_connection_survives_after_ticket_expires(
    desk_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, settings = desk_client
    now = [1_800_000_000]

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(now[0], tz=tz or UTC)

    monkeypatch.setattr(jwt.api_jwt, "datetime", _FixedDatetime)
    exp = now[0] + 10
    token = jwt.encode(
        {
            "iss": EDU_ISS,
            "aud": DESK_AUD,
            "iat": exp - 10,
            "exp": exp,
            "school_id": SCHOOL,
            "membership_id": MEMBER_A,
            "sub": f"{SCHOOL}:{MEMBER_A}",
            "jti": "short-lived-desk",
        },
        EDU_SECRET,
        algorithm="HS256",
    )
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={token}") as desk:
        desk.send_json(_hello())
        hello_ok = desk.receive_json()
        assert hello_ok["t"] == "hello_ok"
        now[0] = exp + 1
        with pytest.raises(HTTPException) as exc:
            decode_web_ticket(token, settings, audience=DESK_AUD)
        assert exc.value.detail["code"] == "auth.expired"

        record = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        assert record is not None and record.state == "connected"
        with client.websocket_connect(
            f"/internal/desk-bridge/ops/{hello_ok['conn']}", headers=_internal_headers()
        ) as ops:
            assert ops.receive_json()["t"] == "hello"
            ops.send_text('{"t":"op","id":"after-exp"}')
            assert desk.receive_text() == '{"t":"op","id":"after-exp"}'


# 3. Handshake negative cases (and healthy connection never replaced)


def test_hello_timeout_closes_and_preserves_live_desk(
    desk_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = desk_client
    monkeypatch.setattr(desk_bridge, "HELLO_TIMEOUT_SECONDS", 0.05)
    t1 = _mint_ticket(jti="live-before-timeout")
    t2 = _mint_ticket(jti="will-timeout")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t1}") as live:
        live.send_json(_hello())
        assert live.receive_json()["t"] == "hello_ok"
        owner = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        assert owner is not None
        with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t2}") as stalled:
            with pytest.raises(WebSocketDisconnect) as closed:
                stalled.receive_text()
            assert closed.value.code == 4408
            assert closed.value.reason.startswith("desk.hello_timeout:")
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is owner


@pytest.mark.parametrize(
    "send_kind,payload,expected_reason",
    [
        ("json", {"t": "op", "id": "1"}, "desk.hello_required:"),
        ("text", "not-json", "desk.hello_invalid:"),
        ("text", "[1, 2, 3]", "desk.hello_invalid:"),
        ("bytes", b"\x00\x01\x02", "desk.hello_invalid:"),
    ],
)
def test_first_frame_not_hello_or_malformed_closes_and_preserves_live(
    desk_client, send_kind: str, payload: object, expected_reason: str
) -> None:
    client, _ = desk_client
    t1 = _mint_ticket(jti=f"live-{send_kind}")
    t2 = _mint_ticket(jti=f"bad-first-{send_kind}")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t1}") as live:
        live.send_json(_hello())
        assert live.receive_json()["t"] == "hello_ok"
        owner = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t2}") as bad:
            if send_kind == "json":
                bad.send_json(payload)
            elif send_kind == "text":
                bad.send_text(str(payload))
            else:
                bad.send_bytes(bytes(payload))
            with pytest.raises(WebSocketDisconnect) as closed:
                bad.receive_text()
            assert closed.value.code == 4400
            assert closed.value.reason.startswith(expected_reason)
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is owner


@pytest.mark.parametrize("bad_proto", [2, 0, True, "1", None])
def test_proto_unsupported_sends_error_then_closes_and_preserves_live(
    desk_client, bad_proto: object
) -> None:
    client, _ = desk_client
    t1 = _mint_ticket(jti=f"live-proto-{bad_proto}")
    t2 = _mint_ticket(jti=f"bad-proto-{bad_proto}")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t1}") as live:
        live.send_json(_hello())
        assert live.receive_json()["t"] == "hello_ok"
        owner = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t2}") as bad:
            bad.send_json(_hello(proto=bad_proto))
            err = bad.receive_json()
            assert err == {
                "t": "error",
                "code": "proto_unsupported",
                "msg": "桌面端版本太旧，请更新",
            }
            with pytest.raises(WebSocketDisconnect) as closed:
                bad.receive_text()
            assert closed.value.code == 4400
            assert closed.value.reason.startswith("desk.proto_unsupported:")
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is owner


@pytest.mark.parametrize(
    "mutator",
    [
        lambda f: f.pop("screen"),
        lambda f: f.update({"screen": None}),
        lambda f: f.update({"screen": {"w": 1920}}),
        lambda f: f.update({"screen": {"w": 0, "h": 1080}}),
        lambda f: f.update({"screen": {"w": -1920, "h": 1080}}),
        lambda f: f.update({"screen": {"w": 1920.5, "h": 1080}}),
        lambda f: f.update({"screen": {"w": True, "h": 1080}}),
        lambda f: f.update({"screen": "1920x1080"}),
        lambda f: f.pop("app"),
        lambda f: f.update({"app": ""}),
        lambda f: f.update({"app": "   "}),
        lambda f: f.update({"app": None}),
        lambda f: f.pop("os"),
        lambda f: f.update({"os": ""}),
        lambda f: f.update({"os": "win32"}),
        lambda f: f.update({"os": "linux"}),
        lambda f: f.update({"os": 11}),
        lambda f: f.pop("caps"),
        lambda f: f.update({"caps": "computer"}),
        lambda f: f.update({"caps": [123]}),
        lambda f: f.update({"caps": None}),
    ],
)
def test_invalid_hello_fields_close_and_preserve_live_desk(desk_client, mutator) -> None:
    client, _ = desk_client
    t1 = _mint_ticket(jti="live-fields")
    t2 = _mint_ticket(jti="bad-fields")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t1}") as live:
        live.send_json(_hello())
        assert live.receive_json()["t"] == "hello_ok"
        owner = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        frame = _hello()
        mutator(frame)
        with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={t2}") as bad:
            bad.send_json(frame)
            with pytest.raises(WebSocketDisconnect) as closed:
                bad.receive_text()
            assert closed.value.code == 4400
            assert closed.value.reason.startswith("desk.hello_invalid:")
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is owner


# 4. kind coexistence, same-kind replacement, cross-kind internal rejection


def test_kind_coexistence_replacement_and_cross_kind_internal_rejection(desk_client) -> None:
    client, _ = desk_client
    br_a = _mint_ticket(aud=BROWSER_AUD, jti="br-a", member=MEMBER_A)
    desk_a1 = _mint_ticket(jti="desk-a1", member=MEMBER_A)
    desk_a2 = _mint_ticket(jti="desk-a2", member=MEMBER_A)
    desk_b = _mint_ticket(jti="desk-b", member=MEMBER_B)

    with (
        client.websocket_connect(
            f"/v1/browser-bridge/ws?ticket={br_a}",
            headers={"origin": "chrome-extension://allowed"},
        ) as browser_ws,
        client.websocket_connect(f"/v1/desk-bridge/ws?ticket={desk_a1}") as desk1_ws,
        client.websocket_connect(f"/v1/desk-bridge/ws?ticket={desk_b}") as desk_b_ws,
    ):
        desk1_ws.send_json(_hello())
        desk1_ok = desk1_ws.receive_json()
        desk_b_ws.send_json(_hello())
        desk_b_ok = desk_b_ws.receive_json()

        br_rec = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="browser")
        desk_rec_1 = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        desk_rec_b = bridge.registry.connection_for(SCHOOL, MEMBER_B, kind="desk")
        assert br_rec is not None and desk_rec_1 is not None and desk_rec_b is not None
        assert desk_rec_1.connection_id == desk1_ok["conn"]
        assert desk_rec_b.connection_id == desk_b_ok["conn"]

        # Cross-kind internal endpoint rejection
        with pytest.raises(WebSocketDisconnect) as bad_cdp:
            client.websocket_connect(
                f"/internal/browser-bridge/cdp/{desk_rec_1.connection_id}",
                headers=_internal_headers(MEMBER_A),
            ).__enter__()
        assert bad_cdp.value.code == 4403
        assert bad_cdp.value.reason.startswith("bridge.kind_mismatch:")

        with (
            client.websocket_connect(
                f"/internal/desk-bridge/ops/{br_rec.connection_id}",
                headers=_internal_headers(MEMBER_A),
            ) as bad_ops_ws,
            pytest.raises(WebSocketDisconnect) as bad_ops,
        ):
            bad_ops_ws.receive_text()
        assert bad_ops.value.code == 4403
        assert bad_ops.value.reason.startswith("bridge.kind_mismatch:")

        # Second desk for MEMBER_A replaces only MEMBER_A's desk; browser & MEMBER_B stay alive
        with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={desk_a2}") as desk2_ws:
            desk2_ws.send_json(_hello())
            desk2_ok = desk2_ws.receive_json()
            with pytest.raises(WebSocketDisconnect) as replaced:
                desk1_ws.receive_text()
            assert replaced.value.code == 4001
            assert "replaced" in replaced.value.reason

            assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="browser") is br_rec
            assert br_rec.state == "connected"
            assert bridge.registry.connection_for(SCHOOL, MEMBER_B, kind="desk") is desk_rec_b
            assert desk_rec_b.state == "connected"
            desk_rec_2 = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
            assert desk_rec_2 is not None and desk_rec_2.connection_id == desk2_ok["conn"]
            assert browser_ws is not None


# 5. Internal ops guards, hello summary & verbatim text/binary relay


def test_internal_ops_guards_hello_and_verbatim_text_binary_relay(desk_client) -> None:
    client, _ = desk_client
    token = _mint_ticket(jti="ops-relay")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={token}") as desk:
        desk.send_json(_hello(w=1920, h=1080, caps=["computer", "fs.read"]))
        ok = desk.receive_json()
        cid = ok["conn"]

        # Auth, principal, missing conn guards
        for path, headers, expected_code, prefix in (
            (f"/internal/desk-bridge/ops/{cid}", {}, 4401, "auth.denied:"),
            (
                f"/internal/desk-bridge/ops/{cid}",
                _internal_headers(MEMBER_A, "wrong"),
                4401,
                "auth.denied:",
            ),
            (
                f"/internal/desk-bridge/ops/{cid}",
                {"x-pico-runner-token": RUNNER_TOKEN},
                4403,
                "auth.principal_required:",
            ),
            (
                f"/internal/desk-bridge/ops/{cid}",
                _internal_headers(MEMBER_B),
                4403,
                "auth.principal_mismatch:",
            ),
            (
                "/internal/desk-bridge/ops/no-such-conn",
                _internal_headers(MEMBER_A),
                4403,
                "bridge.no_connection:",
            ),
        ):
            with (
                client.websocket_connect(path, headers=headers) as bad_ws,
                pytest.raises(WebSocketDisconnect) as denied,
            ):
                bad_ws.receive_text()
            assert denied.value.code == expected_code
            assert denied.value.reason.startswith(prefix)

        with client.websocket_connect(
            f"/internal/desk-bridge/ops/{cid}", headers=_internal_headers(MEMBER_A)
        ) as ops:
            # First frame to internal caller is hello summary
            assert ops.receive_json() == {
                "t": "hello",
                "caps": ["computer", "fs.read"],
                "screen": {"w": 1280, "h": 720},
            }

            # Second simultaneous internal caller is rejected
            with (
                client.websocket_connect(
                    f"/internal/desk-bridge/ops/{cid}", headers=_internal_headers(MEMBER_A)
                ) as busy_ws,
                pytest.raises(WebSocketDisconnect) as busy,
            ):
                busy_ws.receive_text()
            assert busy.value.code == 4403
            assert busy.value.reason.startswith("bridge.engine_busy:")

            # Exact 40-char Chinese task_title relayed verbatim byte-for-byte
            task_title = "打开表格把高一三班期末数学成绩按总分从高到低排好序然后另存成新的汇总表并做好备份"
            assert len(task_title) == 40
            raw_op = json.dumps(
                {
                    "t": "op",
                    "id": "op-shot-1",
                    "task": "task-1",
                    "task_title": task_title,
                    "op": "computer",
                    "args": {"action": "screenshot"},
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            ops.send_text(raw_op)
            assert desk.receive_text() == raw_op

            # Fake PNG result text + 2 binary chunks with 4-byte big-endian JSON header
            png_part1 = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            png_part2 = b"\x00\x00\x00\x00IEND\xaeB`\x82"
            raw_result = json.dumps(
                {
                    "t": "result",
                    "id": "op-shot-1",
                    "ok": True,
                    "data": {
                        "w": 1280,
                        "h": 720,
                        "format": "png",
                        "bytes": len(png_part1) + len(png_part2),
                    },
                },
                separators=(",", ":"),
            )
            frame1 = _pack_binary_frame({"id": "op-shot-1", "seq": 0, "last": False}, png_part1)
            frame2 = _pack_binary_frame({"id": "op-shot-1", "seq": 1, "last": True}, png_part2)

            desk.send_text(raw_result)
            desk.send_bytes(frame1)
            desk.send_bytes(frame2)

            assert ops.receive_text() == raw_result
            assert ops.receive_bytes() == frame1
            assert ops.receive_bytes() == frame2

            # Bidirectional binary frame from internal caller to desk
            down_bin = _pack_binary_frame({"id": "op-bin", "seq": 0, "last": True}, b"\x01\x02\x03")
            ops.send_bytes(down_bin)
            assert desk.receive_bytes() == down_bin


# 6. Disconnect semantics & edge failure handling


def test_internal_disconnect_sends_stop_keeps_desk_and_allows_reattach(desk_client) -> None:
    client, _ = desk_client
    token = _mint_ticket(jti="reattach-desk")
    with client.websocket_connect(f"/v1/desk-bridge/ws?ticket={token}") as desk:
        desk.send_json(_hello())
        cid = desk.receive_json()["conn"]
        record = bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk")
        assert record is not None

        with client.websocket_connect(
            f"/internal/desk-bridge/ops/{cid}", headers=_internal_headers(MEMBER_A)
        ) as ops1:
            assert ops1.receive_json()["t"] == "hello"
            ops1.send_text('{"t":"op","id":"1"}')
            assert desk.receive_text() == '{"t":"op","id":"1"}'

        # Internal caller closed -> desk receives {"t":"stop"} and stays connected
        assert desk.receive_json() == {"t": "stop"}
        assert record.state == "connected"
        assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is record

        # Second internal caller attaches to the same connection_id and relays cleanly
        with client.websocket_connect(
            f"/internal/desk-bridge/ops/{cid}", headers=_internal_headers(MEMBER_A)
        ) as ops2:
            assert ops2.receive_json() == {
                "t": "hello",
                "caps": ["computer"],
                "screen": {"w": 1280, "h": 720},
            }
            ops2.send_text('{"t":"op","id":"2"}')
            assert desk.receive_text() == '{"t":"op","id":"2"}'
            desk.send_text('{"t":"result","id":"2","ok":true}')
            assert ops2.receive_text() == '{"t":"result","id":"2","ok":true}'


@pytest.mark.asyncio
async def test_desk_disconnect_closes_internal_notifies_once_and_marks_disconnected() -> None:
    registry = bridge.BrowserBridgeRegistry()
    desk_sock = _FakeSocket()
    engine_sock = _FakeSocket()
    reasons: list[str] = []
    wt = WebTicket(SCHOOL, MEMBER_A, "jti-disc", 2_000_000_000, EDU_ISS)
    record = await registry.register(
        wt, desk_sock, kind="desk", accept=False, caps=("computer",), screen={"w": 1280, "h": 720}
    )
    attached, err = await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, engine_sock, kind="desk"
    )
    assert attached is record and err is None
    assert registry.set_disconnect_callback(record.connection_id, engine_sock, reasons.append)

    await registry.plugin_disconnected(record, "disconnected")
    await registry.plugin_disconnected(record, "disconnected_again")
    await asyncio.sleep(0)

    assert record.state == "disconnected"
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is None
    assert engine_sock.closed and engine_sock.closed[0][0] == 4000
    assert reasons == ["disconnected"]


@pytest.mark.asyncio
async def test_desk_engine_send_failure_releases_engine_not_desk() -> None:
    registry = bridge.BrowserBridgeRegistry()
    desk_sock = _FakeSocket()
    failing_engine = _FailingSocket()
    wt = WebTicket(SCHOOL, MEMBER_A, "jti-rel", 2_000_000_000, EDU_ISS)
    record = await registry.register(
        wt, desk_sock, kind="desk", accept=False, caps=("computer",), screen={"w": 1280, "h": 720}
    )
    await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, failing_engine, kind="desk"
    )
    await registry.activate_engine(record, failing_engine)
    await registry.queue_plugin_message(record, {"text": '{"t":"result","id":"1","ok":true}'})

    assert record.state == "connected"
    assert record.engine is None
    assert desk_sock.sent == [("text", '{"t": "stop"}')]

    next_engine = _FakeSocket()
    attached, err = await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, next_engine, kind="desk"
    )
    assert attached is record and err is None


@pytest.mark.asyncio
async def test_release_engine_marks_disconnected_when_desk_socket_dead() -> None:
    registry = bridge.BrowserBridgeRegistry()
    dead_desk = _FailingSocket()
    engine = _FakeSocket()
    reasons: list[str] = []
    wt = WebTicket(SCHOOL, MEMBER_A, "jti-dead", 2_000_000_000, EDU_ISS)
    record = await registry.register(
        wt, dead_desk, kind="desk", accept=False, caps=("computer",), screen={"w": 1280, "h": 720}
    )
    await registry.attach_engine(record.connection_id, SCHOOL, MEMBER_A, engine, kind="desk")
    assert registry.set_disconnect_callback(record.connection_id, engine, reasons.append)
    await registry.release_engine(record, engine)
    assert record.state == "disconnected"
    assert registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is None


@pytest.mark.asyncio
async def test_desk_ws_clears_query_string_and_cleans_up_if_hello_ok_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge.registry.clear()
    sock = _FakeSocket()
    sock.scope = {"query_string": b"ticket=secret-token"}
    sock.receive = AsyncMock(return_value={"type": "websocket.receive", "text": json.dumps(_hello())})
    sock.send_json = AsyncMock(side_effect=WebSocketDisconnect(1006))

    class _Ctx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(desk_bridge, "session_factory", lambda: lambda: _Ctx())
    monkeypatch.setattr(
        desk_bridge,
        "consume_desk_ticket",
        AsyncMock(return_value=WebTicket(SCHOOL, MEMBER_A, "jti-q", 2_000_000_000, EDU_ISS)),
    )
    await desk_bridge.desk_bridge_ws(sock, "secret-token", _settings())
    assert sock.scope["query_string"] == b""
    assert bridge.registry.connection_for(SCHOOL, MEMBER_A, kind="desk") is None


@pytest.mark.asyncio
async def test_consume_desk_ticket_once_and_rejects_replay(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/desk-jti.db")
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await dbmod.init_db()
    settings = _settings()
    token = _mint_ticket(jti="consume-desk-once")
    async with dbmod.session_factory()() as session:
        parsed = await consume_desk_ticket(token, session, settings)
        assert (parsed.school_id, parsed.membership_id) == (SCHOOL, MEMBER_A)
        with pytest.raises(HTTPException) as replay:
            await consume_desk_ticket(token, session, settings)
        assert replay.value.detail["code"] == "auth.invalid"
    dbmod._engine = None
    dbmod._Session = None
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_desk_activate_flush_failure_releases_engine_not_desk() -> None:
    registry = bridge.BrowserBridgeRegistry()
    desk_sock = _FakeSocket()
    failing_engine = _FailingSocket()
    wt = WebTicket(SCHOOL, MEMBER_A, "jti-flush", 2_000_000_000, EDU_ISS)
    record = await registry.register(
        wt, desk_sock, kind="desk", accept=False, caps=("computer",), screen={"w": 1280, "h": 720}
    )
    await registry.attach_engine(
        record.connection_id, SCHOOL, MEMBER_A, failing_engine, kind="desk"
    )
    await registry.queue_plugin_message(record, {"text": '{"t":"event","kind":"settings_changed"}'})
    await registry.activate_engine(record, failing_engine)
    assert record.state == "connected"
    assert record.engine is None
    assert not record.pending
    assert desk_sock.sent == [("text", '{"t": "stop"}')]


# 7. Main app route registration


def test_main_app_mounts_desk_bridge_routes() -> None:
    from app.main import app

    client = TestClient(app)
    with client.websocket_connect("/v1/desk-bridge/ws") as ws:
        with pytest.raises(WebSocketDisconnect) as missing:
            ws.receive_text()
        assert missing.value.code == 4401
        assert missing.value.reason.startswith("auth.missing:")
    with (
        client.websocket_connect("/internal/desk-bridge/ops/test-conn") as ops_ws,
        pytest.raises(WebSocketDisconnect) as denied,
    ):
        ops_ws.receive_text()
    assert denied.value.code == 4401
    assert denied.value.reason.startswith("auth.denied:")


def test_internal_ops_rejection_codes_over_real_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICO_RUNNER_TOKEN", RUNNER_TOKEN)
    bridge.registry.clear()
    app = FastAPI()
    app.include_router(desk_bridge.router)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.01)
        url = f"ws://127.0.0.1:{port}/internal/desk-bridge/ops/missing"
        for headers, code, prefix in (
            ({}, 4401, "auth.denied:"),
            ({"x-pico-runner-token": RUNNER_TOKEN}, 4403, "auth.principal_required:"),
            (_internal_headers(), 4403, "bridge.no_connection:"),
        ):
            with ws_connect(url, additional_headers=headers) as ws, pytest.raises(
                ConnectionClosedError
            ) as closed:
                ws.recv()
            assert closed.value.rcvd is not None
            assert closed.value.rcvd.code == code
            assert closed.value.rcvd.reason.startswith(prefix)
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
        bridge.registry.clear()
