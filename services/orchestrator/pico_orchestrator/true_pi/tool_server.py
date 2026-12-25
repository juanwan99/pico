"""Localhost-only tool callback HTTP server for the Pi extension.

Deny-by-default: only ALLOWED_GATEWAY_TOOLS may be invoked.
Auth: Bearer token generated per run (never logged in full).
Uses stdlib asyncio only (no extra dependency).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from pico_orchestrator.gateway import AllowlistGateway, Principal, ToolError, retired_tool_message
from pico_orchestrator.pi_runtime import _WRITE_TOOLS
from pico_orchestrator.sandbox_session_event import SANDBOX_BROWSER_TOOLS
from pico_orchestrator.true_pi import runner
from pico_orchestrator.true_pi.config import ALLOWED_GATEWAY_TOOLS
from pico_orchestrator.usage_hook import (
    bind_usage_context,
    entry_of,
    field_id_of,
    reset_usage_context,
)

logger = logging.getLogger(__name__)

# pico#1603: a successful gateway result this big goes to the box, the model
# gets a pointer instead (same byte cutoff Pi's own tools use, truncate.js:10-11).
# The bridge hands the model one-line JSON, so Pi's 2000-line cutoff never applies.
SPILL_MAX_BYTES = 50 * 1024
SPILL_HEAD_CHARS = 4096
SPILL_TAIL_CHARS = 2048
# Control tools handled on their own branches above never reach the spill
# check; propose_page_mutation shares this branch and is exempt here too.
# The rest are read back by name from the Pi event: `sources` of the search
# tools (events.py search.sources, attach_teacher_sources), and the browser
# tools' session fields and screenshot pixels (sandbox.session, toolResult image).
_SPILL_EXEMPT_TOOLS = frozenset(
    {"propose_page_mutation", "web_search", "web_fetch", "kb_search", *SANDBOX_BROWSER_TOOLS}
)


async def _spill_large_result(run_id: str, name: str, result: dict[str, Any]) -> dict[str, Any]:
    """Stash a big successful result in the run's box; the model gets the
    head, the tail and a pointer instead of the whole thing.

    Delivery tools (``_WRITE_TOOLS``), the control tools and the tools the
    host reads back by name are exempt and pass through untouched. A run
    with no box (sidebar, legacy in-process spawn) also passes through —
    there is nowhere to write the file. A write failure never turns a
    successful tool call into a failure; it just says so in the pointer.
    """
    if name in _WRITE_TOOLS or name in _SPILL_EXEMPT_TOOLS:
        return result
    entry = runner.proxy_entry(run_id)
    if entry is None or entry.workspace_key is None:
        return result
    blob = json.dumps(result, ensure_ascii=False)
    data = blob.encode("utf-8")
    if len(data) <= SPILL_MAX_BYTES:
        return result
    head = blob[:SPILL_HEAD_CHARS]
    tail = blob[-SPILL_TAIL_CHARS:] if len(blob) > SPILL_TAIL_CHARS else ""
    digest = hashlib.sha256(data).hexdigest()[:12]
    rel_path = f"work/generated/tool-output/{name}-{digest}.json"
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await runner._put_workspace_file(
                client, entry.workspace_key, rel_path, data, run_id=entry.run_id
            )
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning(
            "true_pi tool output spill failed run_id=%s tool=%s: %s",
            run_id, name, type(exc).__name__,
        )
        note = f"完整结果这次没能放进工作区（{type(exc).__name__}），这里只有开头和结尾。"
        spilled: dict[str, Any] = {
            "content": f"{head}\n…\n{tail}\n\n{note}" if tail else f"{head}\n\n{note}",
            "truncated": True,
        }
        return spilled
    # One-line JSON: Pi's read cannot page a line over 50KB, so point at jq / python3.
    note = (
        f"完整结果在 {runner.WS_ROOT}/{rel_path}，共 {len(data)} 字节，是单行 JSON（read 分不了段），"
        "用 bash 跑 jq 或 python3 取出要的字段再分段看。"
    )
    return {
        "content": f"{head}\n…\n{tail}\n\n{note}" if tail else f"{head}\n\n{note}",
        "truncated": True,
    }


async def _wait_disconnect(reader: asyncio.StreamReader) -> None:
    try:
        while await reader.read(1):
            pass
    except (OSError, ConnectionError) as exc:
        logger.debug("true_pi tool_server client disconnect: %s", type(exc).__name__)


@dataclass
class ToolServer:
    principal: Principal
    gateway: AllowlistGateway
    run_id: str
    conversation_id: str | None = None
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    host: str = "127.0.0.1"
    port: int = 0
    emit: Any = None
    unanswered_asks: list[str] = field(default_factory=list)
    allow_enter_workspace: bool = False
    workspace_requested: bool = False
    spend_gate: Callable[[], Awaitable[bool] | bool] | None = None
    _server: asyncio.AbstractServer | None = None
    _inflight: set[asyncio.Task[Any]] = field(default_factory=set, init=False, repr=False)
    _closed_code: str | None = field(default=None, init=False, repr=False)
    _closed_event: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    _reply_gates: set[asyncio.Event] = field(default_factory=set, init=False, repr=False)
    invocations: list[tuple[str, dict[str, Any], bool]] = field(default_factory=list)
    # Results as Pico's gateway returned them. Delivery evidence in a
    # workspace box comes from here, not from Pi RPC events (the box can
    # write to Pi's stdout and forge those).
    trusted_results: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        if self.port <= 0:
            raise RuntimeError("tool server not started")
        return f"http://{self.host}:{self.port}"

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        socks = self._server.sockets or []
        if not socks:
            raise RuntimeError("tool server failed to bind")
        self.port = socks[0].getsockname()[1]
        url = self.base_url
        logger.info("true_pi tool_server up run_id=%s url=%s", self.run_id, url)
        return url

    async def cancel_inflight(
        self, *, closing: bool = False, code: str = "run.stopped",
        before_reply: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        from pico_orchestrator import ask_user

        gate = asyncio.Event() if before_reply is not None else None
        if gate is not None:
            self._reply_gates.add(gate)
        try:
            if closing:
                self._closed_code = self._closed_code or code
                self._closed_event.set()
            ask_user.cancel(self.run_id)
            tasks = [t for t in list(self._inflight) if not t.done()]
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if before_reply is not None:
                await before_reply()
        finally:
            if gate is not None:
                gate.set()
                self._reply_gates.discard(gate)

    async def _reject_409(
        self, writer: asyncio.StreamWriter, name: str, args: dict[str, Any], code: str, error: str
    ) -> None:
        self.invocations.append((name, args, False))
        while pending := [g for g in list(self._reply_gates) if not g.is_set()]:
            await asyncio.gather(*(g.wait() for g in pending))
        with suppress(OSError, ConnectionError):
            await self._write(writer, 409, {"ok": False, "code": code, "error": error, "tool": name})

    async def _check_stopped(
        self, writer: asyncio.StreamWriter, name: str, args: dict[str, Any]
    ) -> bool:
        if not self._closed_event.is_set() and callable(self.spend_gate):
            blocked = self.spend_gate()
            if inspect.isawaitable(blocked):
                blocked = await blocked
            if blocked:
                await self._reject_409(writer, name, args, "spend.stop", "spend cap reached")
                return True
        if self._closed_event.is_set():
            code = self._closed_code or "run.stopped"
            await self._reject_409(writer, name, args, code, "run already stopped")
            return True
        return False

    async def _await_cancellable(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        name: str, args: dict[str, Any], invoke: Callable[[asyncio.Task[None]], Awaitable[Any]],
    ) -> tuple[bool, Any]:
        disc = asyncio.create_task(_wait_disconnect(reader))
        task = asyncio.create_task(invoke(disc))  # type: ignore[arg-type]
        self._inflight.add(task)
        stop = asyncio.create_task(self._closed_event.wait())
        try:
            # A disconnected ask finishes its own wait and records the pending
            # choice before we drop the HTTP reply. Other tools stop immediately.
            waiters = {task, stop} if name == "ask_user" else {task, disc, stop}
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if task not in done or task.cancelled():
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if not disc.done():
                    code = self._closed_code or ("run.stopped" if stop in done else "tool.cancelled")
                    await self._reject_409(writer, name, args, code, "tool cancelled")
                else:
                    self.invocations.append((name, args, False))
                return False, None
            result = task.result()
            if name == "ask_user" and disc.done():
                self.invocations.append((name, args, False))
                return False, None
            return True, result
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._inflight.discard(task)
            for waiter in (disc, stop):
                if not waiter.done():
                    waiter.cancel()
            await asyncio.gather(disc, stop, return_exceptions=True)

    async def stop(self) -> None:
        await self.cancel_inflight(closing=True)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self._server = None

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not request_line:
                return
            parts = request_line.decode("latin-1", errors="replace").strip().split()
            if len(parts) < 2:
                await self._write(writer, 400, {"ok": False, "error": "bad request line"})
                return
            method, path = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if line in (b"\r\n", b"\n", b""):
                    break
                text = line.decode("latin-1", errors="replace")
                if ":" in text:
                    k, v = text.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            length = int(headers.get("content-length") or "0")
            body = b""
            if length > 0:
                body = await asyncio.wait_for(reader.readexactly(length), timeout=30.0)

            if method == "GET" and path.startswith("/health"):
                await self._write(
                    writer,
                    200,
                    {"ok": True, "run_id": self.run_id, "service": "true-pi-tools"},
                )
                return
            if method == "POST" and path.startswith("/v1/tool"):
                await self._tool(reader, writer, headers, body)
                return
            await self._write(writer, 404, {"ok": False, "error": "not found"})
        except Exception as exc:  # noqa: BLE001
            logger.debug("true_pi tool_server handler error: %s", type(exc).__name__)
            try:
                await self._write(
                    writer, 500, {"ok": False, "error": type(exc).__name__}
                )
            except Exception as write_exc:  # noqa: BLE001
                logger.debug("true_pi tool_server write error: %s", type(write_exc).__name__)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception as close_exc:  # noqa: BLE001
                logger.debug("true_pi tool_server close: %s", type(close_exc).__name__)

    async def _tool(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        auth = headers.get("authorization", "")
        expected = f"Bearer {self.token}"
        if not secrets.compare_digest(auth, expected):
            await self._write(
                writer,
                401,
                {"ok": False, "code": "auth.denied", "error": "invalid tool token"},
            )
            return
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            await self._write(
                writer,
                400,
                {"ok": False, "code": "bad_request", "error": "invalid JSON"},
            )
            return
        if not isinstance(payload, dict):
            await self._write(
                writer,
                400,
                {"ok": False, "code": "bad_request", "error": "body must be object"},
            )
            return
        name = str(payload.get("tool") or "").strip()
        args = payload.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        if name not in ALLOWED_GATEWAY_TOOLS:
            self.invocations.append((name, args, False))
            await self._write(
                writer,
                403,
                {
                    "ok": False,
                    "code": "tool.not_allowlisted",
                    "error": retired_tool_message(name)
                    or f"tool denied by true-pi bridge: {name}",
                },
            )
            return
        if name == "enter_workspace":
            if not self.allow_enter_workspace:
                await self._write(writer, 403, {"ok": False, "code": "workspace.unavailable"})
                return
            self.workspace_requested = True
            result = {"entering_workspace": True}
            self.invocations.append((name, args, True))
            self.trusted_results.append((name, result))
            await self._write(writer, 200, {"ok": True, "tool": name, "result": result})
            return
        if await self._check_stopped(writer, name, args):
            return
        if name == "ask_user":
            from pico_orchestrator import ask_user

            async def ask(disc: asyncio.Task[None]) -> dict[str, Any]:
                q = str(args.get("question") or "")
                result = await ask_user.park(
                    self.run_id, q, args.get("options"), self.emit, disconnect=disc,
                )
                # A late answer can arrive as soon as this task yields to the HTTP handler.
                if result.get("answered") is False and result.get("pending") is True:
                    self.unanswered_asks.append(result["question"])
                return result

            ok, parked = await self._await_cancellable(reader, writer, name, args, ask)
            if not ok:
                return
            self.invocations.append((name, args, True))
            await self._write(writer, 200, {"ok": True, "tool": name, "result": parked})
            return
        token = bind_usage_context(
            school_id=self.principal.school_id,
            membership_id=self.principal.membership_id,
            run_id=self.run_id,
            conversation_id=self.conversation_id,
            bill_to=getattr(self.principal, "bill_to", None),
            scopes=getattr(self.principal, "scopes", None),
            emit=self.emit,
            entry=entry_of(self.principal),
            field_id=field_id_of(self.principal),
            tool_results=self.trusted_results,
        )
        try:
            ok, result = await self._await_cancellable(
                reader, writer, name, args, lambda _: self.gateway.invoke(self.principal, name, args)
            )
            if not ok:
                return
            self.invocations.append((name, args, True))
            trusted = result if isinstance(result, dict) else {}
            self.trusted_results.append((name, trusted))
            # pico#1603: trusted_results above (delivery evidence, teacher
            # sources) always keeps the full result; only what goes out over
            # HTTP to the model may be capped and pointed at the box.
            sent = await _spill_large_result(self.run_id, name, trusted) if isinstance(result, dict) else result
            await self._write(writer, 200, {"ok": True, "tool": name, "result": sent})
        except ToolError as exc:
            self.invocations.append((name, args, False))
            self.trusted_results.append((name, {"error": exc.message, "code": exc.code}))
            await self._write(
                writer,
                400,
                {"ok": False, "code": exc.code, "error": exc.message, "tool": name},
            )
        except Exception as exc:
            logger.exception(
                "true_pi tool invoke failed run_id=%s tool=%s", self.run_id, name
            )
            self.invocations.append((name, args, False))
            await self._write(
                writer,
                500,
                {
                    "ok": False,
                    "code": "tool.internal",
                    "error": type(exc).__name__,
                    "tool": name,
                },
            )
        finally:
            reset_usage_context(token)

    async def _write(
        self, writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            409: "Conflict",
            500: "Internal Server Error",
        }.get(status, "OK")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(data)}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("latin-1")
        writer.write(header + data)
        await writer.drain()


def assert_localhost(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError(f"tool callback must be localhost, got {host!r}")
