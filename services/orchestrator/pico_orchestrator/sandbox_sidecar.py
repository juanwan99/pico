"""Thin HTTP client from pico-api → pico-sandbox sidecar.

Execution lives in the sidecar process. This module only maps identity,
never runs a second agent loop, and never stores cookies.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import httpx
from anyio import CancelScope

from pico_orchestrator.gateway import ToolError

_TIMEOUT_S = 90.0


def sandbox_url() -> str:
    raw = (os.environ.get("PICO_SANDBOX_URL") or "").strip()
    return raw or "http://127.0.0.1:18767"


def sandbox_token() -> str:
    return (os.environ.get("PICO_SANDBOX_TOKEN") or "").strip()


def _headers() -> dict[str, str]:
    token = sandbox_token()
    if not token:
        return {}
    return {"X-Pico-Sandbox-Token": token}


def _raise_detail(resp: httpx.Response) -> None:
    code = f"http.{resp.status_code}"
    message = f"隔离沙箱返回 HTTP {resp.status_code}"
    try:
        body = resp.json()
    except ValueError as exc:
        raise ToolError(code, message) from exc
    detail = body.get("detail") if isinstance(body, dict) else None
    password_refs: list[str] = []
    if isinstance(detail, dict):
        password_refs = detail.get("password_refs") or []
        code = str(detail.get("code") or code)
        message = str(detail.get("message") or message)
    elif isinstance(detail, str) and detail.strip():
        message = detail.strip()
    elif resp.status_code == 422 and isinstance(detail, list):
        # FastAPI includes the rejected input in each error. Keep the reason and
        # field path only, since the input can contain text or entire form bodies.
        code = "tool.invalid_arguments"
        fields = "；".join(
            f"{'.'.join(map(str, item['loc']))} {item['msg']}" for item in detail
        )
        message = f"隔离沙箱参数不合法：{fields}"
    error = ToolError(code, message)
    error.password_refs = tuple(password_refs)
    raise error


def _transport_error(exc: httpx.RequestError) -> ToolError:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return ToolError("sandbox.unavailable", "隔离沙箱侧车未运行或无法连接。")
    if isinstance(exc, httpx.TimeoutException):
        return ToolError("sandbox.timeout", "等待隔离沙箱侧车响应超时。")
    return ToolError("sandbox.communication_failed", "与隔离沙箱侧车通信失败。")


async def _embedded_call(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> Any:
    from sandbox_worker.runtime import RUNTIME

    parts = [p for p in path.strip("/").split("/") if p]
    # /v1/internal/sessions/...
    if method == "GET" and path.rstrip("/").endswith("/disk"):
        params = params or {}
        from pico_orchestrator.sandbox_persist import owner_disk_meta

        return owner_disk_meta(
            str(params.get("school_id") or ""),
            str(params.get("membership_id") or ""),
        )
    if method == "POST" and path.rstrip("/").endswith("/disk/clear"):
        body = json_body or {}
        if not body.get("confirm"):
            raise ToolError("tool.invalid_arguments", "清空老师盘需要 confirm=true")
        from pico_orchestrator.sandbox_persist import clear_owner_disk

        out = clear_owner_disk(
            str(body.get("school_id") or ""),
            str(body.get("membership_id") or ""),
        )
        out["human_copy"] = "已按你的要求清空这台老师盘。"
        return out
    if method == "POST" and path.rstrip("/").endswith("/diagram"):
        body = json_body or {}
        from sandbox_worker.diagram import render_diagram

        return await render_diagram(
            source=str(body.get("source") or ""),
            kind=str(body.get("kind") or "mermaid"),
        )
    if method == "POST" and path.rstrip("/").endswith("/office/convert"):
        body = json_body or {}
        import base64

        from sandbox_worker.office import convert_legacy_office

        raw_b64 = str(body.get("document_base64") or "").strip()
        if not raw_b64:
            raise ToolError("tool.invalid_arguments", "没有文件内容")
        document = base64.b64decode(raw_b64, validate=False)
        converted = await convert_legacy_office(
            filename=str(body.get("filename") or ""),
            document=document,
        )
        return {
            "ok": True,
            "filename": body.get("filename") or "",
            "document_base64": base64.b64encode(converted).decode("ascii"),
            "byte_size": len(converted),
        }
    if method == "POST" and path.endswith("/sessions/open"):
        body = json_body or {}
        document = None
        raw_b64 = str(body.get("document_base64") or "").strip()
        if raw_b64:
            import base64

            document = base64.b64decode(raw_b64, validate=False)
        return await RUNTIME.open_session(
            school_id=str(body.get("school_id") or ""),
            membership_id=str(body.get("membership_id") or ""),
            run_id=body.get("run_id"),
            url=str(body.get("url") or ""),
            kind=str(body.get("kind") or ""),
            filename=str(body.get("filename") or ""),
            document=document,
        )
    if len(parts) >= 4 and parts[0] == "v1" and parts[2] == "sessions":
        session_id = parts[3]
        school = str((json_body or params or {}).get("school_id") or "")
        member = str((json_body or params or {}).get("membership_id") or "")
        sess = RUNTIME.require_owner(session_id, school_id=school, membership_id=member)
        if method == "GET" and path.endswith("/png"):
            await RUNTIME._sync(sess)
            return sess.screenshot_png
        if method == "POST" and path.endswith("/input"):
            body = json_body or {}
            return await RUNTIME.apply_input(
                sess,
                click_x=body.get("click_x"),
                click_y=body.get("click_y"),
                text=body.get("text"),
                password=bool(body.get("password")),
                field=str(body.get("field") or "input"),
                scroll_dy=body.get("scroll_dy"),
                key=str(body.get("key") or ""),
                viewport_width=body.get("viewport_width"),
                viewport_height=body.get("viewport_height"),
                device_pixel_ratio=body.get("device_pixel_ratio"),
                drag=str(body.get("drag") or ""),
                frame_ack=str(body.get("frame_ack") or ""),
            )
        if method == "POST" and path.endswith("/act"):
            body = json_body or {}
            return await RUNTIME.act(
                sess,
                action=str(body.get("action") or ""),
                ref=str(body.get("ref") or ""),
                text=str(body.get("text") or ""),
                values=[str(v) for v in (body.get("values") or [])],
                key=str(body.get("key") or ""),
                submit=bool(body.get("submit")),
                url=str(body.get("url") or ""),
                seconds=float(body.get("seconds") or 0),
                text_gone=str(body.get("text_gone") or ""),
                double_click=bool(body.get("double_click")),
                tab_action=str(body.get("tab_action") or ""),
                index=int(body.get("index") or 0),
                fields=list(body.get("fields") or []),
                filenames=[str(n) for n in (body.get("filenames") or [])],
                files=list(body.get("files") or []),
                fn=str(body.get("fn") or ""),
                fn_args=list(body.get("fn_args") or []),
            )
        if method == "POST" and path.endswith("/hold"):
            return RUNTIME.hold(sess, hold=bool((json_body or {}).get("hold")))
        if method == "POST" and path.endswith("/focus"):
            body = json_body or {}
            return await RUNTIME.focus(
                sess,
                window_id=str(body.get("window_id") or ""),
                kind=str(body.get("kind") or ""),
            )
        if method == "POST" and path.endswith("/destroy"):
            await RUNTIME.destroy(sess.session_id)
            return {"ok": True, "destroyed": True, "session_id": sess.session_id}
        if method == "GET":
            return await RUNTIME.pane_meta(sess)
    raise ToolError("sandbox.unavailable", "隔离沙箱内部路径未知")


async def sidecar_json(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> Any:
    base = sandbox_url()
    if base == "embedded":
        return await _embedded_call(method, path, json_body=json_body, params=params)
    url = base.rstrip("/") + path
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_S, trust_env=False) as client:
            resp = await client.request(
                method,
                url,
                json=json_body,
                params=params,
                headers=_headers(),
            )
    except httpx.RequestError as exc:
        raise _transport_error(exc) from exc
    if resp.status_code >= 400:
        _raise_detail(resp)
    if path.endswith("/png"):
        return resp.content
    try:
        return resp.json()
    except Exception as exc:
        raise ToolError("sandbox.unavailable", "隔离沙箱返回了无法解析的响应") from exc


async def sidecar_stream(path: str, *, params: dict[str, Any]) -> AsyncGenerator[bytes, None]:
    """Open the live-pane SSE (#1215). Errors before the first byte raise ToolError."""
    base = sandbox_url()
    if base == "embedded":
        from sandbox_worker.runtime import RUNTIME, sse_event

        session_id = path.strip("/").split("/")[-2]
        sess = RUNTIME.require_owner(
            session_id,
            school_id=str(params.get("school_id") or ""),
            membership_id=str(params.get("membership_id") or ""),
        )
        async def events() -> AsyncGenerator[bytes, None]:
            async with aclosing(RUNTIME.stream(sess, ack=params.get("ack", False))) as stream:
                async for event in stream:
                    yield sse_event(event)

        return events()
    client = httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT_S, read=None), trust_env=False)
    try:
        req = client.build_request("GET", base.rstrip("/") + path, params=params, headers=_headers())
        resp = await client.send(req, stream=True)
    except httpx.RequestError as exc:
        await client.aclose()
        raise _transport_error(exc) from exc
    if resp.status_code >= 400:
        await resp.aread()
        await client.aclose()
        _raise_detail(resp)

    async def chunks() -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            with CancelScope(shield=True):
                await resp.aclose()
                await client.aclose()

    return chunks()
