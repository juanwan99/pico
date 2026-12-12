"""HTTP surface for the pico-sandbox sidecar. Internal docker/loopback only."""

from __future__ import annotations

import os
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.sandbox_persist import (
    PERSIST_COPY,
    clear_owner_disk,
    owner_disk_meta,
)
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from sandbox_worker.browser import ENGINE_NAME, VIEWPORT_HEIGHT, VIEWPORT_WIDTH
from sandbox_worker.diagram import mermaid_js_ready, render_diagram
from sandbox_worker.mermaid_pin import MERMAID_VERSION
from sandbox_worker.office import convert_legacy_office
from sandbox_worker.ports import SANDBOX_DEFAULT_PORT, assert_listen_port
from sandbox_worker.runtime import (
    HUMAN_LOGIN_COPY,
    RUNTIME,
    SESSION_TTL_S,
    redact_secrets,
    sse_event,
)

app = FastAPI(title="pico-sandbox", version="0.1.0")


def _token_ok(header: str | None) -> bool:
    expected = (os.environ.get("PICO_SANDBOX_TOKEN") or "").strip()
    if not expected:
        return True
    return (header or "").strip() == expected


def _require_token(x_pico_sandbox_token: str | None) -> None:
    if not _token_ok(x_pico_sandbox_token):
        raise HTTPException(status_code=401, detail={"code": "sandbox.denied", "message": "sidecar token mismatch"})


class OpenBody(BaseModel):
    school_id: str
    membership_id: str
    run_id: str | None = None
    url: str = ""
    kind: str = ""
    filename: str = ""
    document_base64: str = ""


class InputBody(BaseModel):
    school_id: str
    membership_id: str
    click_x: int | None = None
    click_y: int | None = None
    text: str | None = None
    password: bool = False
    field: str = Field(default="input", max_length=64)
    scroll_dy: int | None = None
    key: str = Field(default="", max_length=32)
    viewport_width: int | None = Field(default=None, ge=1, le=10_000)
    viewport_height: int | None = Field(default=None, ge=1, le=10_000)
    device_pixel_ratio: float | None = Field(default=None, gt=0, le=2)
    drag: Literal["", "down", "move", "up"] = ""
    frame_ack: str = ""


class FocusBody(BaseModel):
    school_id: str
    membership_id: str
    window_id: str = ""
    kind: str = ""


class HoldBody(BaseModel):
    school_id: str
    membership_id: str
    hold: bool


class ActBody(BaseModel):
    """AI hands (#1207). Field names follow Playwright MCP. `text` is never logged."""

    school_id: str
    membership_id: str
    action: str
    ref: str = Field(default="", max_length=32)
    text: str = Field(default="", max_length=4000)
    values: list[str] = Field(default_factory=list)
    key: str = Field(default="", max_length=32)
    submit: bool = False
    slowly: bool = False
    url: str = Field(default="", max_length=2048)
    seconds: float = 0.0
    text_gone: str = Field(default="", max_length=400)
    double_click: bool = False
    tab_action: str = Field(default="", max_length=16)
    index: int = Field(default=0, ge=0, le=64)
    fields: list[dict[str, Any]] = Field(default_factory=list, max_length=40)
    filenames: list[str] = Field(default_factory=list, max_length=10)
    files: list[dict[str, Any]] = Field(default_factory=list, max_length=10)
    fn: str = Field(default="", max_length=200)
    fn_args: list[Any] = Field(default_factory=list, max_length=20)


class ConvertBody(BaseModel):
    filename: str = ""
    document_base64: str = ""


def _tool_http(exc: ToolError) -> HTTPException:
    if exc.code == "sandbox.forbidden":
        status = 403
    elif exc.code in {"sandbox.quota", "sandbox.rate_limited"}:
        status = 429
    elif exc.code in {"sandbox.human_took_over", "browser.busy"}:
        status = 409
    elif exc.code in {"sandbox.session_not_found", "artifact.not_found", "sandbox.file_not_found"}:
        status = 404
    elif exc.code == "diagram.missing_engine":
        status = 503
    else:
        status = 400
    return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


@app.get("/health")
async def health() -> dict[str, Any]:
    port = assert_listen_port(int(os.environ.get("PICO_SANDBOX_PORT") or SANDBOX_DEFAULT_PORT))
    return {
        "ok": True,
        "service": "pico-sandbox",
        "listen_port": port,
        "binds_product_ui": False,
        "engine": ENGINE_NAME,
        "real_browser": True,
        "viewport": {"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
        "human_copy": HUMAN_LOGIN_COPY,
        "session_ttl_seconds": SESSION_TTL_S,
        "claim_wb": "NO",
        "mermaid_js": mermaid_js_ready(),
        "mermaid_version": MERMAID_VERSION,
    }


@app.post("/v1/internal/office/convert")
async def convert_office(
    body: ConvertBody,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    import base64

    raw_b64 = (body.document_base64 or "").strip()
    if not raw_b64:
        raise HTTPException(
            status_code=400,
            detail={"code": "tool.invalid_arguments", "message": "没有文件内容"},
        )
    try:
        document = base64.b64decode(raw_b64, validate=False)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "tool.invalid_arguments", "message": "document_base64 无效"},
        ) from exc
    try:
        converted = await convert_legacy_office(
            filename=body.filename, document=document
        )
    except ToolError as exc:
        raise _tool_http(exc) from exc
    return {
        "ok": True,
        "filename": body.filename,
        "document_base64": base64.b64encode(converted).decode("ascii"),
        "byte_size": len(converted),
    }


@app.post("/v1/internal/sessions/open")
async def open_session(
    body: OpenBody,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    try:
        document = None
        if body.document_base64.strip():
            import base64

            try:
                document = base64.b64decode(body.document_base64, validate=False)
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "tool.invalid_arguments", "message": "document_base64 无效"},
                ) from exc
        return await RUNTIME.open_session(
            school_id=body.school_id,
            membership_id=body.membership_id,
            run_id=body.run_id,
            url=body.url,
            kind=body.kind,
            filename=body.filename,
            document=document,
        )
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.get("/v1/internal/sessions/{session_id}")
async def get_session(
    session_id: str,
    school_id: str,
    membership_id: str,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=school_id, membership_id=membership_id
        )
        return await RUNTIME.pane_meta(sess)
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.get("/v1/internal/sessions/{session_id}/png")
async def get_png(
    session_id: str,
    school_id: str,
    membership_id: str,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> Response:
    _require_token(x_pico_sandbox_token)
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=school_id, membership_id=membership_id
        )
        await RUNTIME._sync(sess)
    except ToolError as exc:
        raise _tool_http(exc) from exc
    return Response(content=sess.screenshot_png, media_type="image/png")


@app.get("/v1/internal/sessions/{session_id}/stream")
async def stream_session(
    session_id: str,
    school_id: str,
    membership_id: str,
    ack: bool = False,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> StreamingResponse:
    """Live pane (#1215): SSE of JPEG frames. Client disconnect stops the screencast."""
    _require_token(x_pico_sandbox_token)
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=school_id, membership_id=membership_id
        )
    except ToolError as exc:
        raise _tool_http(exc) from exc

    stream = RUNTIME.stream(sess, ack=ack)

    return StreamingResponse(
        (sse_event(event) async for event in stream),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        background=BackgroundTask(stream.aclose),
    )


@app.post("/v1/internal/sessions/{session_id}/input")
async def post_input(
    session_id: str,
    body: InputBody,
    request: Request,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    # Do not log request body (may contain a password typed on the view).
    _ = request
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=body.school_id, membership_id=body.membership_id
        )
        return await RUNTIME.apply_input(
            sess,
            click_x=body.click_x,
            click_y=body.click_y,
            text=body.text,
            password=body.password,
            field=body.field,
            scroll_dy=body.scroll_dy,
            key=body.key,
            viewport_width=body.viewport_width,
            viewport_height=body.viewport_height,
            device_pixel_ratio=body.device_pixel_ratio,
            drag=body.drag,
            frame_ack=body.frame_ack,
        )
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.post("/v1/internal/sessions/{session_id}/act")
async def act_session(
    session_id: str,
    body: ActBody,
    request: Request,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    _ = request  # body may carry form text; never logged
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=body.school_id, membership_id=body.membership_id
        )
        return await RUNTIME.act(
            sess,
            action=body.action,
            ref=body.ref,
            text=body.text,
            values=list(body.values or []),
            key=body.key,
            submit=body.submit,
            slowly=body.slowly,
            url=body.url,
            seconds=body.seconds,
            text_gone=body.text_gone,
            double_click=body.double_click,
            tab_action=body.tab_action,
            index=body.index,
            fields=list(body.fields or []),
            filenames=list(body.filenames or []),
            files=list(body.files or []),
            fn=body.fn,
            fn_args=list(body.fn_args or []),
        )
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.post("/v1/internal/sessions/{session_id}/hold")
async def hold_session(
    session_id: str,
    body: HoldBody,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Takeover (#1230): the teacher holds the page; /act is refused until released."""
    _require_token(x_pico_sandbox_token)
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=body.school_id, membership_id=body.membership_id
        )
        return RUNTIME.hold(sess, hold=body.hold)
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.post("/v1/internal/sessions/{session_id}/focus")
async def focus_window(
    session_id: str,
    body: FocusBody,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    try:
        sess = RUNTIME.require_owner(
            session_id, school_id=body.school_id, membership_id=body.membership_id
        )
        return await RUNTIME.focus(sess, window_id=body.window_id, kind=body.kind)
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.post("/v1/internal/sessions/{session_id}/destroy")
async def destroy_session(
    session_id: str,
    school_id: str,
    membership_id: str,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    try:
        sess = RUNTIME.require_owner(session_id, school_id=school_id, membership_id=membership_id)
    except ToolError as exc:
        raise _tool_http(exc) from exc
    await RUNTIME.destroy(sess.session_id)
    return redact_secrets(
        {
            "ok": True,
            "destroyed": True,
            "session_id": sess.session_id,
            "persist": True,
            "human_copy": PERSIST_COPY,
        }
    )


@app.get("/v1/internal/disk")
async def get_owner_disk(
    school_id: str,
    membership_id: str,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    return redact_secrets(owner_disk_meta(school_id, membership_id))


class DiagramBody(BaseModel):
    source: str
    kind: str = "mermaid"


class ClearDiskBody(BaseModel):
    school_id: str
    membership_id: str
    confirm: bool = False


@app.post("/v1/internal/diagram")
async def post_diagram(
    body: DiagramBody,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    try:
        return await render_diagram(source=body.source, kind=body.kind)
    except ToolError as exc:
        raise _tool_http(exc) from exc


@app.post("/v1/internal/disk/clear")
async def clear_disk(
    body: ClearDiskBody,
    x_pico_sandbox_token: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_token(x_pico_sandbox_token)
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail={"code": "tool.invalid_arguments", "message": "清空老师盘需要 confirm=true"},
        )
    out = clear_owner_disk(body.school_id, body.membership_id)
    out["human_copy"] = "已按你的要求清空这台老师盘。"
    return redact_secrets(out)
