"""Thin WebSocket bridge between the teacher's desktop client and internal ops callers."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect

from app.browser_bridge import (
    _close_socket,
    _internal_allowed,
    _reject,
    _relay_engine,
    _relay_plugin,
    registry,
)
from app.db import session_factory
from app.edu_sso import consume_desk_ticket
from app.settings import Settings, get_settings

router = APIRouter()
HELLO_TIMEOUT_SECONDS = 10.0
DESK_MAX_W = 1280
DESK_MAX_H = 800
_PROTO_ERROR = {"t": "error", "code": "proto_unsupported", "msg": "桌面端版本太旧，请更新"}


def scale_screen(w: Any, h: Any) -> dict[str, int]:
    if type(w) is not int or type(h) is not int or w <= 0 or h <= 0:
        raise ValueError("screen w and h must be positive integers")
    scale = min(1.0, DESK_MAX_W / w, DESK_MAX_H / h)
    return {"w": round(w * scale), "h": round(h * scale)}


async def _handshake_hello(
    websocket: WebSocket,
) -> tuple[tuple[str, ...], dict[str, int]] | None:
    try:
        raw = await asyncio.wait_for(websocket.receive(), timeout=HELLO_TIMEOUT_SECONDS)
    except TimeoutError:
        await _close_socket(websocket, 4408, "desk.hello_timeout: hello timed out")
        return None
    except WebSocketDisconnect:
        await _close_socket(websocket, 4400, "desk.hello_invalid: invalid hello")
        return None
    if raw.get("type") == "websocket.disconnect" or raw.get("text") is None:
        await _close_socket(websocket, 4400, "desk.hello_invalid: invalid hello")
        return None
    try:
        msg = json.loads(raw["text"])
    except ValueError:
        await _close_socket(websocket, 4400, "desk.hello_invalid: invalid hello")
        return None
    if not isinstance(msg, dict):
        await _close_socket(websocket, 4400, "desk.hello_invalid: invalid hello")
        return None
    if msg.get("t") != "hello":
        await _close_socket(websocket, 4400, "desk.hello_required: first frame must be hello")
        return None
    proto = msg.get("proto")
    if type(proto) is not int or proto != 1:
        try:
            await websocket.send_json(_PROTO_ERROR)
        except (OSError, RuntimeError, WebSocketDisconnect):
            await _close_socket(websocket, 4400, "desk.proto_unsupported: unsupported protocol")
            return None
        await _close_socket(websocket, 4400, "desk.proto_unsupported: unsupported protocol")
        return None
    app_ver = msg.get("app")
    os_name = msg.get("os")
    caps = msg.get("caps")
    screen = msg.get("screen")
    if (
        not isinstance(app_ver, str)
        or not app_ver.strip()
        or not isinstance(os_name, str)
        or os_name not in ("win10", "win11")
        or not isinstance(caps, list)
        or not all(isinstance(item, str) for item in caps)
        or not isinstance(screen, dict)
    ):
        await _close_socket(websocket, 4400, "desk.hello_invalid: missing or invalid hello fields")
        return None
    try:
        scaled = scale_screen(screen.get("w"), screen.get("h"))
    except ValueError:
        await _close_socket(websocket, 4400, "desk.hello_invalid: missing or invalid hello fields")
        return None
    return tuple(caps), scaled


@router.websocket("/v1/desk-bridge/ws")
async def desk_bridge_ws(
    websocket: WebSocket,
    ticket: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    # FastAPI already extracted the ticket. Uvicorn logs this scope on accept and denial.
    websocket.scope["query_string"] = b""
    if not ticket:
        await _reject(websocket, "auth.missing", "ticket required", close_code=4401, accept=True)
        return
    factory = session_factory()
    async with factory() as session:
        try:
            parsed = await consume_desk_ticket(ticket, session, settings)
        except HTTPException as exc:
            await _reject(
                websocket,
                exc.detail["code"],
                exc.detail["message"],
                close_code=4401,
                accept=True,
            )
            return
    await websocket.accept()
    hello = await _handshake_hello(websocket)
    if hello is None:
        return
    caps, scaled = hello
    record = await registry.register(
        parsed, websocket, kind="desk", accept=False, caps=caps, screen=scaled
    )
    try:
        await websocket.send_json(
            {"t": "hello_ok", "proto": 1, "conn": record.connection_id, "screen": scaled}
        )
        await _relay_plugin(record)
    except WebSocketDisconnect:  # swallow-ok: peer close is the normal WebSocket path
        pass  # swallow-ok: peer close is the normal WebSocket disconnect path
    finally:
        await registry.plugin_disconnected(record, "disconnected")


@router.websocket("/internal/desk-bridge/ops/{connection_id}")
async def desk_bridge_ops(websocket: WebSocket, connection_id: str) -> None:
    if not _internal_allowed(websocket):
        await _reject(
            websocket,
            "auth.denied",
            "internal bridge token required",
            close_code=4401,
            accept=True,
        )
        return
    school_id = (websocket.headers.get("x-pico-school-id") or "").strip()
    membership_id = (websocket.headers.get("x-pico-membership-id") or "").strip()
    if not school_id or not membership_id:
        await _reject(
            websocket,
            "auth.principal_required",
            "school and membership are required",
            accept=True,
        )
        return
    engine = websocket
    record, error = await registry.attach_engine(
        connection_id, school_id, membership_id, engine, kind="desk"
    )
    if error:
        await _reject(websocket, error, "connection is unavailable", accept=True)
        return
    try:
        await websocket.accept()
    except BaseException:
        await registry.detach_engine(record, engine)
        raise
    try:
        await websocket.send_json(
            {"t": "hello", "caps": list(record.caps), "screen": dict(record.screen)}
        )
        await registry.activate_engine(record, engine)
        await _relay_engine(record, engine)
    except WebSocketDisconnect:  # swallow-ok: peer close is the normal WebSocket path
        pass  # swallow-ok: peer close is the normal WebSocket disconnect path
    finally:
        await registry.release_engine(record, engine)
