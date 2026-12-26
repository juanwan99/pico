"""Thin API adapter for a teacher's already-connected external browser."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pico_orchestrator.gateway import ToolError, ToolSpec
from pico_orchestrator.true_pi.runner import runner_token
from pydantic import BaseModel, Field

from app.auth import Principal, require_scope
from app.browser_bridge import registry
from app.db import AuditRow, session_factory

EXTERNAL_BROWSER_TOOLS = (
    "external_browser_status",
    "external_browser_snapshot",
    "external_browser_screenshot",
    "external_browser_tabs",
    "external_browser_navigate",
    "external_browser_navigate_back",
    "external_browser_click",
    "external_browser_hover",
    "external_browser_type",
    "external_browser_select_option",
    "external_browser_fill_form",
    "external_browser_press_key",
    "external_browser_wait_for",
)
IDLE_SECONDS = 30 * 60


def _tool_error(code: str, message: str) -> ToolError:
    return ToolError(f"external_browser.{code}", message)


def _page_location(url: str) -> dict[str, str]:
    parsed = urlsplit(str(url or ""))
    source = ""
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        source = f"{parsed.scheme}://{parsed.netloc}"
    path = (parsed.path or "/")[:256]
    return {"source": source, "path": path}


@dataclass
class _ManagedPage:
    page: Any
    connection_id: str
    touched_at: float


class ExternalBrowserRuntime:
    """Own one Playwright CDP client per school and membership."""

    def __init__(self) -> None:
        self._pages: dict[tuple[str, str], _ManagedPage] = {}
        self._page_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._sweep_task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._sweep_task is None or self._sweep_task.done():
            self._sweep_task = asyncio.create_task(self._sweep())

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(60)
            now = asyncio.get_running_loop().time()
            for key, managed in list(self._pages.items()):
                if now - managed.touched_at > IDLE_SECONDS:
                    await self._release(key, managed, "idle")

    def _key(self, principal: Principal) -> tuple[str, str]:
        return str(principal.school_id), str(principal.membership_id)

    def _bridge_url(self, connection_id: str) -> str:
        port = os.environ.get("PICO_API_BACKEND_PORT") or os.environ.get("PICO_API_PORT")
        try:
            number = int(str(port or "").strip())
        except ValueError as exc:
            raise _tool_error("unavailable", "外部浏览器控制端口未配置") from exc
        if not 1 <= number <= 65535:
            raise _tool_error("unavailable", "外部浏览器控制端口无效")
        return f"ws://127.0.0.1:{number}/internal/browser-bridge/cdp/{connection_id}"

    async def _release(
        self, key: tuple[str, str], managed: _ManagedPage, reason: str
    ) -> None:
        if self._pages.get(key) is managed:
            self._pages.pop(key, None)
        await managed.page.close()

    async def close_all(self) -> None:
        pages = list(self._pages.items())
        self._pages.clear()
        for _key, managed in pages:
            await managed.page.close()
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            await asyncio.gather(self._sweep_task, return_exceptions=True)
            self._sweep_task = None

    async def _page_for(self, principal: Principal) -> _ManagedPage:
        key = self._key(principal)
        lock = self._page_locks.setdefault(key, asyncio.Lock())
        async with lock:
            record = registry.connection_for(*key, kind="browser")
            if record is None or record.state != "connected":
                raise _tool_error("not_connected", "浏览器扩展尚未连接")
            managed = self._pages.get(key)
            if managed is not None and managed.connection_id == record.connection_id:
                managed.touched_at = asyncio.get_running_loop().time()
                if managed.page.state != "stopped":
                    return managed
                self._pages.pop(key, None)
                await managed.page.close()
            elif managed is not None:
                await self._release(key, managed, "replaced")

            from sandbox_worker.external_browser import connect_external_browser

            async def on_disconnect(_reason: str) -> None:
                current = self._pages.get(key)
                if current is not None and current.connection_id == record.connection_id:
                    self._pages.pop(key, None)
                    await current.page.close()

            page = await connect_external_browser(
                self._bridge_url(record.connection_id),
                headers={
                    "x-pico-runner-token": runner_token(),
                    "x-pico-school-id": key[0],
                    "x-pico-membership-id": key[1],
                },
                on_disconnect=on_disconnect,
            )
            current_record = registry.connection_for(*key, kind="browser")
            if (
                current_record is None
                or current_record.state != "connected"
                or current_record.connection_id != record.connection_id
                or page.state == "stopped"
            ):
                await page.close()
                raise _tool_error("not_connected", "浏览器扩展已断开，请重新连接")
            managed = _ManagedPage(page, record.connection_id, asyncio.get_running_loop().time())
            self._pages[key] = managed
            if record.engine is not None:
                registry.set_disconnect_callback(record.connection_id, record.engine, on_disconnect)
            return managed

    async def _audit(
        self,
        principal: Principal,
        *,
        connection_id: str,
        operation: str,
        mode: str,
        url: str = "",
        ok: bool,
        error_code: str | None = None,
    ) -> None:
        detail: dict[str, Any] = {"op": operation, "mode": mode, "ok": bool(ok)}
        detail.update(_page_location(url))
        if error_code:
            detail["error_code"] = error_code
        async with session_factory()() as session:
            session.add(
                AuditRow(
                    school_id=str(principal.school_id),
                    membership_id=str(principal.membership_id),
                    action=f"external_browser.{operation}",
                    subject_type="browser_bridge",
                    subject_id=str(connection_id or "")[:64],
                    detail_json=json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
                )
            )
            await session.commit()

    async def _usage(self, principal: Principal, name: str, *, ok: bool, error_code: str | None = None) -> None:
        from pico_orchestrator.usage_hook import emit_sandbox_usage

        await emit_sandbox_usage(
            principal,
            source="external_browser",
            ok=ok,
            extra={"tool": name, "phase": name.removeprefix("external_browser_"), **({"error_code": error_code} if error_code else {})},
        )

    async def invoke_for(
        self, principal: Principal, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if name not in EXTERNAL_BROWSER_TOOLS:
            raise ToolError("tool.not_allowlisted", f"Tool not allowlisted: {name}")
        if name == "external_browser_status":
            return await self._status(principal, emit_usage=True)

        try:
            managed = await self._page_for(principal)
        except ToolError as exc:
            key = self._key(principal)
            record = registry.connection_for(*key, kind="browser")
            await self._audit(
                principal,
                connection_id=record.connection_id if record is not None else "",
                operation=name.removeprefix("external_browser_"),
                mode="disconnected",
                ok=False,
                error_code=exc.code,
            )
            await self._usage(principal, name, ok=False, error_code=exc.code)
            raise
        page = managed.page
        op = name.removeprefix("external_browser_")
        try:
            if op == "snapshot":
                result: Any = {"snapshot": await page.snapshot()}
            elif op == "screenshot":
                result = {"image_png_base64": base64.b64encode(await page.screenshot_png()).decode("ascii")}
            elif op == "tabs":
                try:
                    index = int(arguments.get("index") or 0)
                except (TypeError, ValueError) as exc:
                    raise ToolError("tool.invalid_arguments", "index 必须是数字") from exc
                result = {"tabs": await page.tabs(str(arguments.get("action") or "list"), index)}
            elif op == "navigate":
                await page.navigate(str(arguments.get("url") or ""))
                result = {"url": page.url}
            elif op == "navigate_back":
                await page.navigate_back()
                result = {"url": page.url}
            elif op == "click":
                await page.click_ref(str(arguments.get("ref") or ""), double=bool(arguments.get("double_click")))
                result = {"ok": True}
            elif op == "hover":
                await page.hover_ref(str(arguments.get("ref") or ""))
                result = {"ok": True}
            elif op == "type":
                await page.type_ref(str(arguments.get("ref") or ""), str(arguments.get("text") or ""), submit=bool(arguments.get("submit")), slowly=bool(arguments.get("slowly")))
                result = {"ok": True}
            elif op == "select_option":
                values = arguments.get("values")
                await page.select_ref(str(arguments.get("ref") or ""), values if isinstance(values, list) else [values])
                result = {"ok": True}
            elif op == "fill_form":
                fields = arguments.get("fields")
                if not isinstance(fields, list):
                    raise ToolError("tool.invalid_arguments", "fields 必须是列表")
                await page.fill_form(fields)
                result = {"ok": True}
            elif op == "press_key":
                await page.press_key(str(arguments.get("key") or ""))
                result = {"ok": True}
            elif op == "wait_for":
                try:
                    seconds = float(arguments.get("seconds") or arguments.get("time") or 0)
                except (TypeError, ValueError) as exc:
                    raise ToolError("tool.invalid_arguments", "seconds 必须是数字") from exc
                await page.wait_for(text=str(arguments.get("text") or ""), text_gone=str(arguments.get("text_gone") or ""), seconds=seconds)
                result = {"ok": True}
            else:
                raise ToolError("tool.not_allowlisted", f"Tool not allowlisted: {name}")
        except ToolError as exc:
            await self._audit(principal, connection_id=managed.connection_id, operation=op, mode=page.state, url=page.url, ok=False, error_code=exc.code)
            await self._usage(principal, name, ok=False, error_code=exc.code)
            raise
        await self._audit(principal, connection_id=managed.connection_id, operation=op, mode=page.state, url=page.url, ok=True)
        await self._usage(principal, name, ok=True)
        return {**result, "state": page.state}

    async def _status(self, principal: Principal, *, emit_usage: bool) -> dict[str, Any]:
        key = self._key(principal)
        record = registry.connection_for(*key, kind="browser")
        managed = self._pages.get(key)
        if record is None or record.state != "connected":
            out = {"connected": False, "state": "disconnected"}
            await self._audit(principal, connection_id="", operation="status", mode="disconnected", ok=True)
        elif managed is not None and managed.connection_id == record.connection_id and managed.page.state != "stopped":
            state = managed.page.state
            url = managed.page.url
            out = {"connected": True, "connection_id": record.connection_id, "state": state, "url": url}
            await self._audit(principal, connection_id=record.connection_id, operation="status", mode=state, url=url, ok=True)
        else:
            out = {"connected": True, "connection_id": record.connection_id, "state": "observing", "url": ""}
            await self._audit(principal, connection_id=record.connection_id, operation="status", mode="observing", ok=True)
        if emit_usage:
            await self._usage(principal, "external_browser_status", ok=True)
        return out

    async def control(self, principal: Principal, action: str, origin: str | None = None) -> dict[str, Any]:
        try:
            managed = await self._page_for(principal)
        except ToolError as exc:
            await self._audit(
                principal,
                connection_id="",
                operation=f"control.{action}",
                mode="disconnected",
                ok=False,
                error_code=exc.code,
            )
            raise
        page = managed.page
        try:
            if action == "begin_control":
                page.begin_control()
            elif action == "release_control":
                page.release_control()
            elif action == "resume":
                page.resume_after_human(acting=True)
            elif action == "authorize_origin":
                page.authorize_origin(str(origin or ""))
            elif action == "stop":
                page.stop("stopped")
            elif action == "close":
                await self._release(self._key(principal), managed, "closed")
            else:
                raise ToolError("tool.invalid_arguments", "不支持的浏览器会话操作")
        except ToolError as exc:
            await self._audit(
                principal,
                connection_id=managed.connection_id,
                operation=f"control.{action}",
                mode=page.state,
                url=page.url,
                ok=False,
                error_code=exc.code,
            )
            raise
        state = page.state
        if action == "stop":
            await self._release(self._key(principal), managed, "stopped")
        await self._audit(principal, connection_id=managed.connection_id, operation=f"control.{action}", mode=state, url=page.url, ok=True)
        return {"connected": action not in {"stop", "close"}, "state": state}

    async def status(self, principal: Principal) -> dict[str, Any]:
        return await self._status(principal, emit_usage=False)


def register_external_browser_tools(gateway: Any, runtime: ExternalBrowserRuntime | None = None) -> None:
    runtime = runtime or external_browser_runtime
    descriptions = {
        "external_browser_status": "查看已连接外部浏览器的连接和控制状态。",
        "external_browser_snapshot": "读取外部浏览器当前页面的结构化快照。",
        "external_browser_screenshot": "读取外部浏览器当前页面截图。",
    }
    for name in EXTERNAL_BROWSER_TOOLS:
        async def handler(principal: Principal, args: dict[str, Any], *, _name: str = name) -> dict[str, Any]:
            return await runtime.invoke_for(principal, _name, args)
        gateway.register(ToolSpec(name, descriptions.get(name, "操作已连接外部浏览器当前页面。"), handler))


external_browser_runtime = ExternalBrowserRuntime()
router = APIRouter()


class BrowserControlRequest(BaseModel):
    action: str = Field(min_length=1, max_length=32)
    origin: str | None = Field(default=None, max_length=256)


@router.get("/v1/browser-bridge/session")
async def browser_session(principal: Principal = Depends(require_scope("ai:read"))) -> dict[str, Any]:
    return await external_browser_runtime.status(principal)


@router.post("/v1/browser-bridge/session/control")
async def browser_session_control(
    body: BrowserControlRequest,
    principal: Principal = Depends(require_scope("ai:confirm")),
) -> dict[str, Any]:
    try:
        return await external_browser_runtime.control(principal, body.action, body.origin)
    except ToolError as exc:
        raise HTTPException(status_code=400, detail={"code": exc.code, "message": exc.message}) from exc

