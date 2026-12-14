"""Thin WebSocket bridge between the teacher's extension and the Pi browser client."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import secrets
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pico_orchestrator.true_pi.runner import runner_token

from app.db import session_factory
from app.edu_sso import WebTicket, consume_browser_ticket
from app.loopback import request_on_loopback_socket
from app.settings import Settings, get_settings

router = APIRouter()
MAX_ENDED_CONNECTIONS = 512

DisconnectCallback = Callable[[str], Awaitable[None] | None]


@dataclass
class ConnectionRecord:
    connection_id: str
    school_id: str
    membership_id: str
    established_at: datetime
    plugin: WebSocket | None
    disconnect_callback: DisconnectCallback | None = None
    state: str = "connected"
    engine: WebSocket | None = None
    pending: deque[dict[str, Any]] = field(default_factory=deque)
    engine_ready: bool = False
    releasing_engine: bool = False
    kind: str = "browser"
    caps: tuple[str, ...] = ()
    screen: dict[str, int] | None = None

    @property
    def status(self) -> str:
        return self.state


class BrowserBridgeRegistry:
    """One-process ownership table for extension and internal CDP sockets."""

    def __init__(self) -> None:
        self._connections: dict[str, ConnectionRecord] = {}
        self._by_principal: dict[tuple[str, str, str], str] = {}
        self._registrations: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )
        self._ended: deque[str] = deque()
        self._closing: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()

    def clear(self) -> None:
        self._connections.clear()
        self._by_principal.clear()
        self._ended.clear()

    def connection_for(
        self, school_id: str, membership_id: str, kind: str = "browser"
    ) -> ConnectionRecord | None:
        connection_id = self._by_principal.get((school_id, membership_id, kind))
        return self._connections.get(connection_id) if connection_id else None

    def get(self, connection_id: str) -> ConnectionRecord | None:
        return self._connections.get(connection_id)

    def set_disconnect_callback(
        self, connection_id: str, engine: WebSocket, callback: DisconnectCallback | None
    ) -> bool:
        record = self._connections.get(connection_id)
        if record is None or record.state != "connected":
            return False
        if record.engine is None or record.engine is not engine:
            return False
        record.disconnect_callback = callback
        return True

    def _start_close(self, socket: WebSocket | None, code: int, reason: str) -> None:
        # Start closing before notifying the task, without waiting for a peer's reply.
        closing = asyncio.create_task(_close_socket(socket, code, reason))
        self._closing.add(closing)
        closing.add_done_callback(self._closing.discard)

    async def register(
        self,
        ticket: WebTicket,
        plugin: WebSocket,
        *,
        kind: str = "browser",
        accept: bool = True,
        caps: tuple[str, ...] = (),
        screen: dict[str, int] | None = None,
    ) -> ConnectionRecord:
        connection_id = secrets.token_urlsafe(18)
        key = (ticket.school_id, ticket.membership_id, kind)
        try:
            # Serialize replacements for this teacher and kind only, including the old callback.
            async with self._registrations.setdefault(key, asyncio.Lock()):
                async with self._lock:
                    old = self.connection_for(*key)
                    if old is not None:
                        self._retire(old, "replaced")
                if old is not None:
                    self._start_close(old.plugin, 4001, "replaced by new connection")
                    self._start_close(old.engine, 4001, "replaced by new connection")
                    await asyncio.create_task(self._notify(old, "replaced"))
                if accept:
                    await plugin.accept()
                record = ConnectionRecord(
                    connection_id=connection_id,
                    school_id=ticket.school_id,
                    membership_id=ticket.membership_id,
                    established_at=datetime.now(UTC),
                    plugin=plugin,
                    kind=kind,
                    caps=tuple(caps),
                    screen=dict(screen) if screen is not None else None,
                )
                async with self._lock:
                    self._connections[record.connection_id] = record
                    self._by_principal[key] = record.connection_id
        except BaseException:
            await _close_socket(plugin, 4003, "bridge.registration_failed")
            raise
        return record

    async def attach_engine(
        self,
        connection_id: str,
        school_id: str,
        membership_id: str,
        engine: WebSocket,
        *,
        kind: str = "browser",
    ) -> tuple[ConnectionRecord | None, str | None]:
        async with self._lock:
            record = self._connections.get(connection_id)
            if record is None or record.state != "connected":
                return None, "bridge.no_connection"
            if (record.school_id, record.membership_id) != (school_id, membership_id):
                return None, "auth.principal_mismatch"
            if record.kind != kind:
                return None, "bridge.kind_mismatch"
            if record.engine is not None:
                return None, "bridge.engine_busy"
            record.engine = engine
            return record, None

    async def _handle_engine_send_error(
        self, record: ConnectionRecord, engine: WebSocket
    ) -> None:
        if record.kind == "desk":
            await self.release_engine(record, engine)
        else:
            await self.engine_disconnected(record, engine, "engine_closed")

    async def activate_engine(self, record: ConnectionRecord, engine: WebSocket) -> None:
        while True:
            async with self._lock:
                if record.state != "connected" or record.engine is not engine:
                    return
                if not record.pending:
                    record.engine_ready = True
                    return
                message = record.pending.popleft()
            try:
                await _send_message(engine, message)
            except (OSError, RuntimeError, WebSocketDisconnect):
                await self._handle_engine_send_error(record, engine)
                return

    async def detach_engine(self, record: ConnectionRecord, engine: WebSocket) -> None:
        async with self._lock:
            if record.engine is engine:
                record.engine = None
                record.disconnect_callback = None

    async def release_engine(self, record: ConnectionRecord, engine: WebSocket) -> None:
        if record.state != "connected" or record.engine is not engine:
            return
        key = (record.school_id, record.membership_id, record.kind)
        async with self._registrations.setdefault(key, asyncio.Lock()):
            async with self._lock:
                if record.state != "connected" or record.engine is not engine:
                    return
                plugin = record.plugin
                record.engine_ready = False
                record.releasing_engine = True
                record.pending.clear()
            plugin_dead = False
            try:
                if plugin is not None:
                    await _send_message(plugin, {"text": json.dumps({"t": "stop"})})
            except (OSError, RuntimeError, WebSocketDisconnect):
                plugin_dead = True
            else:
                async with self._lock:
                    if record.engine is engine:
                        record.disconnect_callback = None
                        record.engine = None
                        record.releasing_engine = False
                self._start_close(engine, 4002, "bridge.engine_closed")
                return
            finally:
                async with self._lock:
                    record.releasing_engine = False
                    if not plugin_dead and record.engine is engine:
                        record.engine = None
            async with self._lock:
                if record.state != "connected":
                    return
                self._retire(record, "disconnected")
            self._start_close(engine, 4000, f"{record.kind} client disconnected")
            await asyncio.create_task(self._notify(record, "disconnected"))

    async def queue_plugin_message(self, record: ConnectionRecord, message: dict[str, Any]) -> None:
        async with self._lock:
            if record.state != "connected":
                return
            engine = record.engine
            if engine is None or not record.engine_ready:
                if record.kind == "desk" and (engine is None or record.releasing_engine):
                    return
                record.pending.append(message)
                return
        try:
            await _send_message(engine, message)
        except (OSError, RuntimeError, WebSocketDisconnect):
            await self._handle_engine_send_error(record, engine)

    def _retire(self, record: ConnectionRecord, state: str) -> None:
        record.state = state
        record.engine_ready = False
        record.pending.clear()
        del self._by_principal[(record.school_id, record.membership_id, record.kind)]
        self._ended.append(record.connection_id)
        if len(self._ended) > MAX_ENDED_CONNECTIONS:
            del self._connections[self._ended.popleft()]

    async def plugin_disconnected(self, record: ConnectionRecord, reason: str) -> None:
        # A retiring task may itself be waiting for the old relays to finish.
        if record.state != "connected":
            return
        key = (record.school_id, record.membership_id, record.kind)
        async with self._registrations.setdefault(key, asyncio.Lock()):
            async with self._lock:
                if record.state != "connected":
                    return
                self._retire(record, "disconnected")
            close_reason = (
                "browser plugin disconnected"
                if record.kind == "browser"
                else f"{record.kind} client disconnected"
            )
            self._start_close(record.engine, 4000, close_reason)
            await asyncio.create_task(self._notify(record, reason))

    async def engine_disconnected(
        self, record: ConnectionRecord, engine: WebSocket, reason: str
    ) -> None:
        if record.state != "connected":
            return
        key = (record.school_id, record.membership_id, record.kind)
        async with self._registrations.setdefault(key, asyncio.Lock()):
            async with self._lock:
                if record.state != "connected" or record.engine is not engine:
                    return
                self._retire(record, "disconnected")
            self._start_close(record.plugin, 4002, "bridge.engine_closed")
            await asyncio.create_task(self._notify(record, reason))

    async def _notify(self, record: ConnectionRecord, reason: str) -> None:
        callback = record.disconnect_callback
        record.plugin = record.engine = record.disconnect_callback = None
        if callback is None:
            return
        result = callback(reason)
        if inspect.isawaitable(result):
            await result


registry = BrowserBridgeRegistry()


async def _reject(
    websocket: WebSocket,
    code: str,
    message: str,
    close_code: int = 4403,
    *,
    accept: bool = False,
) -> None:
    if accept:
        await websocket.accept()
    await websocket.close(code=close_code, reason=f"{code}: {message}")


def _internal_allowed(websocket: WebSocket) -> bool:
    expected = runner_token()
    got = websocket.headers.get("x-pico-runner-token") or ""
    return bool(expected) and hmac.compare_digest(got, expected) and request_on_loopback_socket(websocket)


async def _send_message(websocket: WebSocket, message: dict[str, Any]) -> None:
    if message.get("bytes") is not None:
        await websocket.send_bytes(message["bytes"])
    elif message.get("text") is not None:
        await websocket.send_text(message["text"])


async def _close_socket(websocket: WebSocket | None, code: int, reason: str) -> None:
    if websocket is None:
        return
    try:
        await websocket.close(code=code, reason=reason)
    except (OSError, RuntimeError, WebSocketDisconnect):  # swallow-ok: already closed is idempotent
        pass


async def _relay_plugin(record: ConnectionRecord) -> None:
    while record.plugin is not None:
        message = await record.plugin.receive()
        if message.get("type") == "websocket.disconnect":
            return
        await registry.queue_plugin_message(record, message)


async def _relay_engine(record: ConnectionRecord, engine: WebSocket) -> None:
    while record.engine is engine:
        message = await engine.receive()
        if message.get("type") == "websocket.disconnect" or record.state != "connected":
            return
        try:
            await _send_message(record.plugin, message)
        except (OSError, RuntimeError, WebSocketDisconnect):
            await registry.plugin_disconnected(record, "disconnected")
            return


@router.websocket("/v1/browser-bridge/ws")
async def browser_bridge_ws(
    websocket: WebSocket,
    ticket: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    # FastAPI already extracted the ticket. Uvicorn logs this scope on accept and denial.
    websocket.scope["query_string"] = b""
    origin = websocket.headers.get("origin", "")
    if not origin.startswith("chrome-extension://"):
        await _reject(websocket, "auth.origin_denied", "extension origin is not allowed")
        return
    origins = settings.browser_extension_origin_list
    if not origins:
        await _reject(
            websocket,
            "bridge.disabled",
            "browser extension origins are not configured",
            accept=True,
        )
        return
    if origin not in origins:
        await _reject(websocket, "auth.origin_denied", "extension origin is not allowed")
        return
    if not ticket:
        await _reject(websocket, "auth.missing", "ticket required", close_code=4401, accept=True)
        return
    factory = session_factory()
    async with factory() as session:
        try:
            parsed = await consume_browser_ticket(ticket, session, settings)
        except HTTPException as exc:
            await _reject(
                websocket,
                exc.detail["code"],
                exc.detail["message"],
                close_code=4401,
                accept=True,
            )
            return
    record = await registry.register(parsed, websocket)
    try:
        await _relay_plugin(record)
    except WebSocketDisconnect:  # swallow-ok: peer close is the normal WebSocket path
        pass  # swallow-ok: peer close is the normal WebSocket disconnect path
    finally:
        await registry.plugin_disconnected(record, "disconnected")


@router.websocket("/internal/browser-bridge/cdp/{connection_id}")
async def browser_bridge_cdp(websocket: WebSocket, connection_id: str) -> None:
    if not _internal_allowed(websocket):
        await _reject(websocket, "auth.denied", "internal bridge token required", close_code=4401)
        return
    school_id = (websocket.headers.get("x-pico-school-id") or "").strip()
    membership_id = (websocket.headers.get("x-pico-membership-id") or "").strip()
    if not school_id or not membership_id:
        await _reject(websocket, "auth.principal_required", "school and membership are required")
        return
    engine = websocket
    record, error = await registry.attach_engine(connection_id, school_id, membership_id, engine)
    if error:
        await _reject(websocket, error, "connection is unavailable")
        return
    try:
        await websocket.accept()
    except BaseException:
        await registry.detach_engine(record, engine)
        raise
    try:
        await registry.activate_engine(record, engine)
        await _relay_engine(record, engine)
    except WebSocketDisconnect:  # swallow-ok: peer close is the normal WebSocket path
        pass  # swallow-ok: peer close is the normal WebSocket disconnect path
    finally:
        await registry.engine_disconnected(record, engine, "engine_closed")
