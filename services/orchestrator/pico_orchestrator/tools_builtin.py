"""Pico allowlist tools + OpenAI schemas for the multi-step agent loop."""

from __future__ import annotations

import ast
import asyncio
import base64
import logging
import math
import operator
import re
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pico_orchestrator.artifact_types import (
    is_valid_ooxml_package,
    reject_fake_protected_write_message,
    title_protected_extension,
)
from pico_orchestrator.browser_screenshot import write_browser_screenshot
from pico_orchestrator.diagram_generate import render_diagram_bytes
from pico_orchestrator.document_generators import (
    OFFICE_PYTHON_LIBRARIES,
    build_docx_document,
    build_html_document,
    build_pptx_document,
    build_xlsx_document,
    html_engine_violations,
    html_remote_violations,
    require_docx_body,
    require_pptx_body,
)
from pico_orchestrator.edu_adapter import EduAdapterError, list_classes
from pico_orchestrator.gateway import (
    AllowlistGateway,
    ArtifactStore,
    Principal,
    ToolError,
    ToolSpec,
)
from pico_orchestrator.image_generate import (
    IMAGE_TIMEOUT_S,
    generate_image_with_usage,
)
from pico_orchestrator.mcp_bridge import mcp_openai_parameters, mcp_tool_specs
from pico_orchestrator.meili_kb import (
    extract_index_text,
    extract_office_text,
    meili_configured,
    search_materials,
)
from pico_orchestrator.office.extract import extract_embedded_images
from pico_orchestrator.office.inspect import inspect_office_bytes
from pico_orchestrator.office.legacy import (
    LEGACY_OFFICE_ERROR,
    LEGACY_OFFICE_EXTS,
    guess_office_ext,
)
from pico_orchestrator.office.qa import verify_office_bytes
from pico_orchestrator.office.render import render_spec
from pico_orchestrator.office.sandbox_lib import (
    OFFICE_LIB_MAX_SOURCE,
    PPTX_LIB_MAX_SOURCE,
    normalize_office_kind,
    run_office_lib_source_async,
    run_pptx_lib_source_async,
)
from pico_orchestrator.office.skill_docs import (
    load_office_skill_body,
    normalize_office_skill_id,
)
from pico_orchestrator.office.spec import parse_spec
from pico_orchestrator.office_editors import (
    comment_docx_bytes,
    edit_docx_bytes,
    edit_pptx_title_bytes,
    edit_xlsx_cell_bytes,
    fill_office_with_receipt,
)
from pico_orchestrator.page_mutations import TOOL_PARAMETERS as PAGE_MUTATION_PARAMETERS
from pico_orchestrator.sandbox_persist import read_owner_disk_file
from pico_orchestrator.sandbox_s1 import (
    MAX_CONTENT_CHARS,
    assert_content_caps,
    assert_same_run,
    attach_preview_meta,
    current_run_id,
    deny_non_preview_url,
    deny_secret_filename,
    extract_title_h1,
    html_from_artifact_row,
    materialize_workspace_html,
    safe_segment,
    try_parse_artifact_preview_url,
    verify_preview_sig,
    with_io_timeout,
    workspace_id_for,
)
from pico_orchestrator.sandbox_s2 import PNG_MAGIC, raster_html_isolated, raster_meta_from_write
from pico_orchestrator.sandbox_sidecar import sidecar_json
from pico_orchestrator.sandbox_upload_files import resolve_upload_filenames, upload_file_not_found
from pico_orchestrator.usage_hook import (
    emit_image_usage,
    emit_query_embed_usage,
    emit_rerank_usage,
    emit_sandbox_usage,
)
from pico_orchestrator.vision import remember_conversation_png
from pico_orchestrator.web_guard import parse_public_http_url
from pico_orchestrator.web_tools import web_fetch_handler, web_search_handler

_MAX_ARTIFACT_CONTENT = 200_000
_MAX_CALC_ABS = 1e100
_MAX_CALC_EXPRESSION = 200
_MAX_OUTLINE_TEXT = 100_000
_MAX_DOC_BODY = 50_000
_MAX_MARKER = 200
_MAX_KB_QUERY = 500
_MAX_KB_EXCERPT = 280
_SKIP_KB_TITLES = frozenset({"回复摘要"})
_EDIT_TIMEOUT_S = 20.0
_IMAGE_TIMEOUT_S = IMAGE_TIMEOUT_S  # align with image_generate (90s)
_DIAGRAM_TIMEOUT_S = 30.0

logger = logging.getLogger(__name__)


class _UnavailableArtifactStore:
    async def write(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise ToolError("artifact.store_unavailable", "Artifact ledger is unavailable")

    async def read(self, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
        raise ToolError("artifact.store_unavailable", "Artifact ledger is unavailable")

    async def list(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise ToolError("artifact.store_unavailable", "Artifact ledger is unavailable")

    async def list_run_titles(
        self, principal: Principal, *, run_id: str, exclude_kinds: Collection[str] = ()
    ) -> dict[str, str]:
        raise ToolError("artifact.store_unavailable", "Artifact ledger is unavailable")


def _required_text(args: dict[str, Any], key: str, *, maximum: int) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolError("tool.invalid_arguments", f"{key} must be a non-empty string")
    if len(value) > maximum:
        raise ToolError("tool.invalid_arguments", f"{key} exceeds {maximum} characters")
    return value.strip() if key == "title" else value


def _artifact_title(args: dict[str, Any]) -> str:
    title = _required_text(args, "title", maximum=512)
    if any(ord(char) < 32 for char in title):
        raise ToolError("tool.invalid_arguments", "title contains control characters")
    return title


async def _echo(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    # Never echo raw tenant IDs into model/tool transcripts (stage #265 T11).
    return {
        "echo": args.get("text", ""),
        "scope": "current_user",
        "ok": True,
    }


async def _fake_edu_list_classes(
    principal: Principal, args: dict[str, Any]
) -> dict[str, Any]:
    """Name kept for contract stability; implementation swaps via PICO_EDU_MODE."""
    try:
        return await list_classes(
            principal.school_id, limit=int(args.get("limit") or 20)
        )
    except EduAdapterError as e:
        raise ToolError(e.code, e.message) from e


async def _propose_change(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    # Proposal is bound to principal in the ledger; do not surface raw IDs to the model/UI.
    return {
        "proposal": {
            "title": args.get("title") or "未命名变更提案",
            "summary": args.get("summary") or "",
            "payload": args.get("payload") or {},
            "status": "proposed",
            "note": "需教师确认后才会写回（S7）。",
        }
    }


def _optional_text(args: dict[str, Any], key: str, *, maximum: int) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError("tool.invalid_arguments", f"{key} must be a string")
    if len(value) > maximum:
        raise ToolError("tool.invalid_arguments", f"{key} exceeds {maximum} characters")
    return value


def _marker_arg(args: dict[str, Any]) -> str:
    # Marker is an internal traceability tag. Auto-generate one when the model
    # omits it — hard-failing here made the true-Pi agent retry the same tool
    # call forever (message_update flood → OOM). A unique tag keeps deliveries
    # traceable without requiring the model to know the internal field.
    value = args.get("marker")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ToolError("tool.invalid_arguments", "marker must be a string")
    value = value.strip()
    if not value:
        import uuid

        value = f"pico-{uuid.uuid4().hex[:12]}"
    if len(value) > _MAX_MARKER:
        raise ToolError("tool.invalid_arguments", f"marker exceeds {_MAX_MARKER} characters")
    return value


_CELL_ADDRESS_RE = re.compile(r"^[A-Za-z]+\d+$")


def _attach_fill_receipt(
    result: dict[str, Any],
    receipt: Any | None,
    leftover: list[str] | None = None,
) -> None:
    """Mark filled only when at least one {{key}} actually hit."""
    if receipt is None:
        return
    keys = list(getattr(receipt, "filled_keys", ()) or ())
    result["filled"] = bool(keys)
    result["filled_keys"] = keys
    if leftover is None:
        leftover = list(getattr(receipt, "leftover", ()) or ())
    result["leftover"] = leftover


def _office_edit_receipt(
    *,
    kind: str,
    row: dict[str, Any],
    raw: bytes,
    edited: bytes,
    fill_receipt: Any | None,
    extra: dict[str, Any],
    changed: bool,
) -> dict[str, Any]:
    """edited=true only when a fill hit or an addressable edit landed."""
    leftover = list(inspect_office_bytes(edited, f".{kind}").get("placeholders") or [])
    source_id = row.get("artifact_id")
    title = str(row.get("title") or extra.get("title") or f"file.{kind}")
    result: dict[str, Any] = {
        "ok": True,
        "format": kind,
        "edited": changed,
        "source_artifact_id": source_id,
        **extra,
    }
    _attach_fill_receipt(result, fill_receipt, leftover=leftover)
    if not changed:
        result["artifact_id"] = source_id
        result["title"] = title
        result["byte_size"] = len(raw)
        result["message"] = "未修改。没有命中要改的内容，原文件保留。"
        return _attach_write_observation(result, kind=kind, title=title, raw=raw)
    return result


def _attach_write_observation(
    result: dict[str, Any],
    *,
    kind: str,
    title: str,
    raw: bytes | str | None,
) -> dict[str, Any]:
    from pico_orchestrator.tool_observation import observe_write

    result["observation"] = observe_write(
        kind=kind, title=title, raw=raw, extra=result
    )
    if str(kind).lower() == "png" and isinstance(raw, (bytes, bytearray)):
        remember_conversation_png(bytes(raw))
    return result


OFFICE_CONTENT_BOX_COPY = "沙箱内容框：只渲染页面/幻灯片，不是 Writer/Impress 整窗。"


def _office_open_kinds(kind: str, filename: str) -> tuple[str, str, str]:
    """Map open args to (sandbox kind, ledger kind, filename with ext)."""
    name = (filename or "").lower()
    token = (kind or "").strip().lower()
    if token in {"calc", "xlsx"} or name.endswith((".xlsx", ".xls", ".ods", ".csv")):
        title = filename or "sheet.xlsx"
        return "calc", "xlsx", _ensure_extension(title, ".xlsx")
    if token in {"impress", "pptx"} or name.endswith((".pptx", ".ppt", ".odp")):
        title = filename or "deck.pptx"
        return "impress", "pptx", _ensure_extension(title, ".pptx")
    title = filename or "document.docx"
    return "writer", "docx", _ensure_extension(title, ".docx")


def _try_read_owner_office(principal: Principal, filename: str) -> bytes | None:
    want = Path(filename).name
    if not want:
        return None
    try:
        return read_owner_disk_file(principal.school_id, principal.membership_id, want)
    except ToolError as exc:
        if exc.code == "sandbox.file_not_found":
            return None
        raise


async def _observe_document_open(
    out: dict[str, Any], *, filename: str, kind: str
) -> dict[str, Any]:
    saw = False
    sid = str(out.get("session_id") or "")
    if sid.startswith("sbox_"):
        try:
            png = await sidecar_json("GET", f"/v1/internal/sessions/{sid}/png")
            if isinstance(png, (bytes, bytearray)):
                saw = remember_conversation_png(bytes(png))
        except Exception:
            logger.debug("document_open screen skip", exc_info=True)
    out["observation"] = {
        "opened": filename or str(out.get("title") or ""),
        "kind": str(out.get("kind") or kind),
        "saw_screen": saw,
    }
    return out


def _office_lib_images(store: ArtifactStore, principal: Principal, args: dict[str, Any]):
    async def _load() -> dict[str, bytes]:
        raw_ids = args.get("image_artifact_ids") or args.get("images") or []
        if raw_ids is None:
            raw_ids = []
        if not isinstance(raw_ids, list):
            raise ToolError("tool.invalid_arguments", "image_artifact_ids 必须是数组。")
        images: dict[str, bytes] = {}
        for item in raw_ids:
            aid = str(item or "").strip()
            if not aid:
                continue
            row = await store.read(principal, artifact_id=aid, title=None)
            if row is None:
                continue
            images[aid] = _artifact_bytes(row)
        return images

    return _load


async def _office_lib_input(
    store: ArtifactStore,
    principal: Principal,
    args: dict[str, Any],
    *,
    kind: str,
) -> tuple[bytes | None, str | None, str]:
    raw_id = args.get("artifact_id")
    aid = str(raw_id).strip() if raw_id is not None else ""
    if not aid:
        return None, None, ""
    row = await store.read(principal, artifact_id=aid, title=None)
    if row is None:
        raise ToolError(
            "artifact.not_found",
            "找不到这份文件。请先在工作台上传原件再改。",
        )
    raw = _artifact_bytes(row)
    if not raw:
        raise ToolError("artifact.not_found", "这份文件是空的，不能当原件载入。")
    title = str(row.get("title") or "")
    # Any ledger original may ride along (csv / txt / json / png / other office
    # kinds). Only a file that claims to be the same office kind must be real OOXML.
    if title.lower().endswith(f".{kind}") and not is_valid_ooxml_package(raw, f".{kind}"):
        raise ToolError(
            "artifact.not_ooxml",
            f"这份不是真 {kind} 原件，不能当改稿载入。",
        )
    return raw, str(row.get("artifact_id") or aid), title


_ARTIFACT_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _file_ref(args: dict[str, Any]) -> tuple[str | None, str | None]:
    """(artifact_id, title) from the call. Models used to Pi's own ``read`` pass
    ``path`` (pico#1322: one run sent ``path=<artifact id>`` seven times)."""
    aid = str(args.get("artifact_id") or "").strip() or None
    title = str(args.get("title") or "").strip() or None
    if aid or title:
        return aid, title
    for key in ("path", "id", "file", "file_id", "name"):
        raw = str(args.get(key) or "").strip()
        if not raw:
            continue
        if _ARTIFACT_ID_RE.fullmatch(raw):
            return raw, None
        return None, raw.replace("\\", "/").rsplit("/", 1)[-1]
    return None, None


async def _readable_files(store: ArtifactStore, principal: Principal) -> str:
    """The files this call could have named, for an error the model can act on."""
    try:
        rows = await with_io_timeout(store.list(principal, limit=10), what="workspace_list_files")
    except Exception:  # noqa: BLE001 — the hint never hides the real error
        rows = []
    items = [
        f"{r.get('artifact_id')} ({r.get('title')})" for r in rows or [] if r.get("artifact_id")
    ]
    return "Readable files: " + "; ".join(items) if items else "No readable files yet."


def _suffix_kind(name: str) -> str | None:
    return normalize_office_skill_id(name.rsplit(".", 1)[-1]) if "." in name else None


def _make_read_office_skill(store: ArtifactStore):
    async def read_office_skill(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from pico_orchestrator.true_pi.runner import proxy_entry

        raw_id = args.get("id") or args.get("skill") or args.get("kind")
        token = str(raw_id).strip() if raw_id is not None else ""
        sid = normalize_office_skill_id(token) or _suffix_kind(token)
        if sid is None and _ARTIFACT_ID_RE.fullmatch(token):
            # pico#1322: the teacher's file id instead of its kind; its title says the kind.
            try:
                row = await store.read(principal, artifact_id=token, title=None)
            except Exception:  # noqa: BLE001 — fall through to the plain error
                row = None
            sid = _suffix_kind(str((row or {}).get("title") or ""))
        if sid is None:
            raise ToolError(
                "office_skill.unknown",
                "id must be docx, xlsx, or pptx (the kind of document, not a file id). "
                "To read a file's content use workspace_read_file(artifact_id=...).",
            )
        body = load_office_skill_body(sid)
        library = OFFICE_PYTHON_LIBRARIES[sid]
        if proxy_entry(current_run_id(principal, store)) is not None:
            execute_with = "bash"
            execution = (
                f"Run Python with {library} using `bash` in `/workspace`. "
                f"Set `output_path` to `outputs/<name>.{sid}`. "
                "For an existing file or source data, set `input_path` to its path in "
                "`attachments/` or `outputs/`. For pictures from `generate_image` or "
                "`generate_diagram`, use the returned `workspace_path` in "
                "`/workspace/work/generated/` as the local picture path."
            )
        else:
            execute_with = "sandbox_office_lib"
            execution = (
                f"Run Python with {library} via `{execute_with}` with `kind={sid}`. "
                "Pass the output filename as `title` and set `output_path = OUTPUT_PATH`. "
                "For an existing file or source data, pass `artifact_id` and set "
                "`input_path = INPUT_PATH`. "
                "For generated pictures, pass `image_artifact_ids` and use `IMAGE_PATHS`. "
                "After saving, check the returned `observation`."
            )
        return {
            "ok": True,
            "id": sid,
            "body": f"{execution}\n\n{body}",
            "via": "read_office_skill",
            "execute_with": execute_with,
        }

    return read_office_skill


def _make_sandbox_office_lib(store: ArtifactStore):
    async def sandbox_office_lib(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        source = _required_text(args, "source", maximum=OFFICE_LIB_MAX_SOURCE)
        title_raw = args.get("title")
        title_hint = (
            str(title_raw).strip()
            if isinstance(title_raw, str) and title_raw.strip()
            else ""
        )
        kind = normalize_office_kind(args.get("kind"), title=title_hint or None)
        default_title = {
            "docx": "沙箱上限.docx",
            "xlsx": "沙箱上限.xlsx",
            "pptx": "沙箱上限.pptx",
        }[kind]
        title = _ensure_extension(title_hint or default_title, f".{kind}")
        deny_secret_filename(title)
        images = await _office_lib_images(store, principal, args)()
        input_bytes, source_id, loaded_title = await _office_lib_input(
            store, principal, args, kind=kind
        )
        if source_id and not title_hint and loaded_title:
            title = _ensure_extension(loaded_title, f".{kind}")
            deny_secret_filename(title)
        raw = await run_office_lib_source_async(
            source,
            kind=kind,
            images=images,
            input_bytes=input_bytes,
            input_name=loaded_title or None,
        )
        result = await store.write(principal, title=title, content=raw, kind=kind)
        result["format"] = kind
        result["via"] = "sandbox_office_lib"
        result["loaded_existing"] = input_bytes is not None
        if source_id:
            result["source_artifact_id"] = source_id
        return _attach_write_observation(result, kind=kind, title=title, raw=raw)

    return sandbox_office_lib


def _make_sandbox_pptx_lib(store: ArtifactStore):
    async def sandbox_pptx_lib(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        source = _required_text(args, "source", maximum=PPTX_LIB_MAX_SOURCE)
        title_raw = args.get("title")
        title_hint = (
            str(title_raw).strip() if isinstance(title_raw, str) and title_raw.strip() else ""
        )
        title = _ensure_extension(title_hint or "沙箱上限.pptx", ".pptx")
        deny_secret_filename(title)
        images = await _office_lib_images(store, principal, args)()
        input_bytes, source_id, loaded_title = await _office_lib_input(
            store, principal, args, kind="pptx"
        )
        if source_id and not title_hint and loaded_title:
            title = _ensure_extension(loaded_title, ".pptx")
            deny_secret_filename(title)
        raw = await run_pptx_lib_source_async(
            source, images=images, input_bytes=input_bytes
        )
        result = await store.write(principal, title=title, content=raw, kind="pptx")
        result["format"] = "pptx"
        result["via"] = "sandbox_pptx_lib"
        result["loaded_existing"] = input_bytes is not None
        if source_id:
            result["source_artifact_id"] = source_id
        return _attach_write_observation(result, kind="pptx", title=title, raw=raw)

    return sandbox_pptx_lib


def _ensure_extension(title: str, ext: str) -> str:
    lower = title.lower()
    if lower.endswith(ext):
        return title
    # Strip a wrong extension then append the real one — never rename text to OOXML.
    base = title.rsplit(".", 1)[0] if "." in title.split("/")[-1] else title
    return f"{base}{ext}"


def _optional_int(args: dict[str, Any], key: str, *, default: int | None = None) -> int | None:
    value = args.get(key)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ToolError("tool.invalid_arguments", f"{key} 必须是整数") from exc


_PIXEL_READ_KINDS = frozenset({"png", "jpg", "jpeg", "webp", "gif"})
_PIXEL_READ_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_OFFICE_READ_KINDS = frozenset({"pdf", "docx", "xlsx", "pptx", "edu_office"})
_OFFICE_READ_EXTS = frozenset(
    {".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"}
)
_TEXT_READ_KINDS = frozenset(
    {"html", "file", "doc", "json", "outline", "text", "md", "markdown"}
)


def _row_suffix(title: str) -> str:
    name = str(title or "").strip()
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1].lower()


def _optional_row_bytes(row: dict[str, Any]) -> bytes | None:
    b64 = row.get("content_base64")
    if isinstance(b64, str) and b64.strip():
        try:
            return base64.b64decode(b64.encode("ascii"), validate=False)
        except Exception:  # noqa: BLE001 — unread is honest; do not raise into the model
            return None
    body = row.get("content")
    if isinstance(body, bytes) and body:
        return body
    return None


def _office_unread_message(*, title: str, kind: str) -> str:
    suffix = _row_suffix(title)
    token = f".{kind}" if kind and not kind.startswith(".") else kind
    if suffix in LEGACY_OFFICE_EXTS or token in LEGACY_OFFICE_EXTS:
        return LEGACY_OFFICE_ERROR
    label = title or "文件"
    return f"《{label}》在账本。"


def _clip_text(body: str) -> tuple[str, bool]:
    if len(body) > MAX_CONTENT_CHARS:
        return body[:MAX_CONTENT_CHARS], True
    return body, False


def _read_file_for_model(row: dict[str, Any]) -> dict[str, Any]:
    """Pixels stay metadata. Office/PDF return extracted text, never base64."""
    out = dict(row)
    kind = str(out.get("kind") or "").strip().lower().lstrip(".")
    title = str(out.get("title") or "")
    suffix = _row_suffix(title)
    encoding = str(out.get("content_encoding") or "").strip().lower()

    if (
        kind in {"html", "htm", "page"}
        or suffix in {".html", ".htm"}
        or (isinstance(out.get("content"), str) and "data:image/" in out["content"])
    ):
        body = out.get("content")
        if isinstance(body, str):
            from pico_orchestrator.html_ledger_images import strip_embedded_data_urls

            body = strip_embedded_data_urls(body)
            body, truncated = _clip_text(body)
            out["content"] = body
            if truncated:
                out["truncated"] = True
        out.pop("content_base64", None)
        return out

    if kind in {"edu_excerpt", "kb_text"}:
        out.pop("content_base64", None)
        if kind == "edu_excerpt":
            out.pop("content", None)
            out["unread"] = True
            out["user_message"] = _office_unread_message(title=title, kind=kind)
        return out

    if kind in _PIXEL_READ_KINDS or suffix in _PIXEL_READ_EXTS:
        out.pop("content", None)
        out.pop("content_base64", None)
        out["binary"] = True
        out["user_message"] = (
            f"图片《{title or 'file'}》在账本。"
            "像素不进本工具返回；要用时把 artifact_id 交给文档工具。"
        )
        return out

    if kind in _OFFICE_READ_KINDS or suffix in _OFFICE_READ_EXTS:
        raw = _optional_row_bytes(out)
        text = extract_index_text(
            title=title or "file",
            kind=kind,
            content=out.get("content") if isinstance(out.get("content"), str) else None,
            raw=raw,
        )
        if (not text or not text.strip()) and raw:
            text = extract_office_text(filename=title or "file", data=raw)
        out.pop("content_base64", None)
        if text and text.strip():
            body, truncated = _clip_text(text.strip())
            out["content"] = body
            out["extracted"] = True
            out.pop("binary", None)
            if truncated:
                out["truncated"] = True
            return out
        out.pop("content", None)
        out["unread"] = True
        out["user_message"] = _office_unread_message(title=title, kind=kind)
        return out

    binary = encoding == "base64" and kind not in _TEXT_READ_KINDS and kind != "bin"
    if encoding == "base64" and kind == "bin" and suffix not in _OFFICE_READ_EXTS:
        binary = True
    if not binary:
        body = out.get("content")
        if isinstance(body, str):
            body, truncated = _clip_text(body)
            out["content"] = body
            if truncated:
                out["truncated"] = True
        out.pop("content_base64", None)
        return out
    out.pop("content", None)
    out.pop("content_base64", None)
    out["binary"] = True
    out["user_message"] = (
        f"二进制《{title or 'file'}》在账本。"
        "要用时把 artifact_id 交给文档工具。"
    )
    return out


def _artifact_bytes(row: dict[str, Any]) -> bytes:
    b64 = row.get("content_base64")
    if isinstance(b64, str) and b64.strip():
        try:
            return base64.b64decode(b64.encode("ascii"), validate=False)
        except Exception as exc:
            raise ToolError("artifact.corrupt", "文件内容损坏，打不开。") from exc
    body = row.get("content")
    if isinstance(body, bytes) and body:
        return body
    raise ToolError("artifact.not_binary", "这份不是可改的 Word/PPT 原件。请先在工作台上传原件。")


async def _run_bounded(awaitable: Any, *, seconds: float, code: str, message: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, timeout=seconds)
    except TimeoutError as exc:
        raise ToolError(code, message) from exc


def _excerpt_around(text: str, query: str, *, width: int = _MAX_KB_EXCERPT) -> str:
    low = text.lower()
    q = query.lower()
    idx = low.find(q)
    if idx < 0:
        snippet = text.strip().replace("\n", " ")
        return snippet[:width] + ("…" if len(snippet) > width else "")
    start = max(0, idx - width // 4)
    end = min(len(text), idx + len(query) + width // 2)
    snippet = text[start:end].strip().replace("\n", " ")
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet[:width]


def _file_excerpt(row: dict[str, Any], fallback: str, query: str) -> str:
    """One excerpt per sibling passage the file hit carries (top chunk first).
    The evidence line is often the file's 2nd/3rd pooled chunk, not the top one."""
    passages = row.get("passages")
    if not isinstance(passages, list) or not passages:
        return _excerpt_around(fallback, query)
    parts: list[str] = []
    seen: set[str] = set()
    for p in passages:
        text = str((p or {}).get("text") or "").strip() if isinstance(p, dict) else ""
        if not text or text in seen:
            continue
        seen.add(text)
        parts.append(_excerpt_around(text, query))
    return " ‖ ".join(parts) if parts else _excerpt_around(fallback, query)


def _static_html_checks(content: str) -> list[dict[str, Any]]:
    """Structure-only HTML checks (no browser). Honest statuses: pass|fail|not_verified."""
    text = content or ""
    low = text.lower()
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    has_doc = bool(
        re.search(r"<!doctype\s+html|<html[\s>]|<body[\s>]", low)
        or ("<html" in low)
    )
    add(
        "document_shell",
        "pass" if has_doc else "fail",
        "has doctype/html/body" if has_doc else "missing html document shell",
    )

    # Interactive surfaces commonly needed for "local runnable" pages.
    has_input = bool(re.search(r"<input[\s>]|<textarea[\s>]|<select[\s>]", low))
    has_button = bool(
        re.search(r"<button[\s>]|type\s*=\s*[\"']submit[\"']|onclick\s*=", low)
    )
    has_script = "<script" in low
    if has_input or has_button or has_script:
        add(
            "interactive_surface",
            "pass" if (has_input or has_button) else "fail",
            f"input={has_input} button={has_button} script={has_script}",
        )
    else:
        add(
            "interactive_surface",
            "not_verified",
            "no form controls found — static page may be intentional",
        )

    # Empty submit / required fields: only structural signal.
    has_required = "required" in low or "aria-required" in low
    if has_input:
        add(
            "empty_submit_guard",
            "pass" if (has_required or has_script) else "not_verified",
            "required attr or script present"
            if (has_required or has_script)
            else "no required/script guard detected (static check only)",
        )
    else:
        add(
            "empty_submit_guard",
            "not_verified",
            "no inputs to validate",
        )

    # Persistence hints (localStorage / sessionStorage).
    if "localstorage" in low or "sessionstorage" in low:
        add(
            "refresh_persistence_hint",
            "pass",
            "storage API referenced (runtime not executed)",
        )
    else:
        add(
            "refresh_persistence_hint",
            "not_verified",
            "no localStorage/sessionStorage — refresh persistence not proven",
        )

    # Remote engines/assets (CDN import, script src, leftover fonts, img https).
    remote_hits = html_remote_violations(text)
    engine_hits = html_engine_violations(text)
    offline_hits = remote_hits + engine_hits
    add(
        "no_remote_script",
        "fail" if offline_hits else "pass",
        (
            "remote/engine: " + ",".join(offline_hits)
            if offline_hits
            else "no remote script/import/asset load"
        ),
    )

    return checks


def _workspace_handlers(
    store: ArtifactStore,
) -> dict[str, Any]:
    async def write_file(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from pico_orchestrator.delivery_policy import normalize_artifact_title

        title = _artifact_title(args)
        title, ext_fix = normalize_artifact_title(title)
        protected = title_protected_extension(title)
        if protected:
            raise ToolError(
                "tool.invalid_arguments",
                reject_fake_protected_write_message(protected),
            )
        content = _required_text(args, "content", maximum=_MAX_ARTIFACT_CONTENT)
        assert_content_caps(content)
        deny_secret_filename(title)
        kind = str(args.get("kind") or "file").strip().lower()
        if kind not in {"doc", "file", "json", "outline", "text"}:
            raise ToolError("tool.invalid_arguments", "unsupported artifact kind")
        result = await with_io_timeout(
            store.write(
                principal,
                title=title,
                content=content,
                kind=kind,
            ),
            what="workspace_write_file",
        )
        if ext_fix:
            result = dict(result)
            result["extension_corrected"] = ext_fix
        return result

    async def read_file(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        artifact_id, title = _file_ref(args)
        if not artifact_id and not title:
            raise ToolError(
                "tool.invalid_arguments",
                "artifact_id or title is required. " + await _readable_files(store, principal),
            )
        result = await with_io_timeout(
            store.read(
                principal,
                artifact_id=artifact_id or None,
                title=title or None,
            ),
            what="workspace_read_file",
        )
        if result is None:
            raise ToolError(
                "artifact.not_found", "Artifact not found. " + await _readable_files(store, principal)
            )
        result = _read_file_for_model(result)
        return {"artifact": result}

    async def list_files(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        try:
            limit = int(args.get("limit") or 20)
        except (TypeError, ValueError) as exc:
            raise ToolError("tool.invalid_arguments", "limit must be an integer") from exc
        if not 1 <= limit <= 100:
            raise ToolError("tool.invalid_arguments", "limit must be between 1 and 100")
        artifacts = await with_io_timeout(
            store.list(principal, limit=limit),
            what="workspace_list_files",
        )
        return {"artifacts": artifacts, "count": len(artifacts)}

    async def kb_search(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        """Search membership materials via Meili keyword mount. No ledger scan."""
        query = _required_text(args, "query", maximum=_MAX_KB_QUERY)
        try:
            limit = int(args.get("limit") or 20)
        except (TypeError, ValueError) as exc:
            raise ToolError("tool.invalid_arguments", "limit must be an integer") from exc
        if not 1 <= limit <= 50:
            raise ToolError("tool.invalid_arguments", "limit must be between 1 and 50")
        # Client filter strings are ignored. Tenant filter is server-injected in Meili.

        degraded = False
        mode = "keyword"
        hits: list[dict[str, Any]] = []
        include_school = False
        allow_ids: set[str] | None = None
        school_bind = "none"
        try:
            from app.db import session_factory
            from app.edu_school import load_kb_search_scope

            from pico_orchestrator.usage_hook import current_usage_bind

            bind = current_usage_bind()
            cid = str((bind.conversation_id if bind else "") or "")
            factory = session_factory()
            async with factory() as named_session:
                scope = await load_kb_search_scope(principal, cid, named_session)
            include_school = bool(scope.get("include_school"))
            raw_allow = scope.get("allow_ids")
            if raw_allow:
                allow_ids = {str(x) for x in raw_allow if x}
        except Exception:  # noqa: BLE001 — missing bind/db: no venue narrowing; edu still prunes rows
            include_school = True
            allow_ids = None
        if not meili_configured():
            degraded = True
            mode = "off"
        else:
            try:
                from pico_orchestrator.features import feature_enabled

                # Meili + rerank are blocking HTTP; every run shares this loop.
                # School rows get pruned by edu permission / field allowlist
                # below; ask for a wider pool so the pruned list still fills.
                # pico#1298: Pico drafts indexed before then are dropped below too.
                fetch_limit = min(50, limit * 2)
                result = await asyncio.to_thread(
                    search_materials,
                    query,
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                    limit=fetch_limit,
                    include_school=include_school,
                    rerank_ok=feature_enabled(principal, "rerank"),
                )
                if result.get("hybrid"):
                    # #1052: Meili query embed costs tokens Pico cannot see.
                    await emit_query_embed_usage(
                        principal,
                        hybrid=True,
                        query_count=int(result.get("expanded") or 0) + 1,
                    )
                if result.get("reranked"):
                    # #1042: rerank costs tokens → metered. Plain search is free.
                    await emit_rerank_usage(principal, usage=result.get("rerank_usage"))
                mode = "keyword"
                for row in result.get("hits") or []:
                    if not isinstance(row, dict):
                        continue
                    art_id = str(row.get("artifact_id") or "")
                    title = str(row.get("title") or "")
                    text = str(row.get("text") or "")
                    row_school = str(row.get("school_id") or "").strip()
                    row_member = str(row.get("membership_id") or "").strip()
                    if row_school and row_school != principal.school_id:
                        continue
                    row_scope = str(row.get("scope") or "member")
                    if include_school:
                        if row_scope != "school" and row_member and row_member != principal.membership_id:
                            continue
                    elif row_member and row_member != principal.membership_id:
                        continue
                    if allow_ids and art_id not in allow_ids:
                        continue
                    if not art_id or title in _SKIP_KB_TITLES:
                        continue
                    hits.append(
                        {
                            "artifact_id": art_id,
                            "title": title,
                            "heading": str(row.get("heading") or ""),
                            "page": row.get("page"),
                            "kind": row.get("kind"),
                            "scope": row_scope,
                            "excerpt": _file_excerpt(row, text or title, query),
                            "match": "index",
                        }
                    )
            except Exception:  # noqa: BLE001 — Meili down: honest miss, not a second index
                degraded = True
                mode = "down"
                hits = []
            own = [str(h["artifact_id"]) for h in hits if h["scope"] != "school"]
            if own:
                # pico#1298: a file Pico made is not the teacher's material.
                try:
                    from app.artifact_store import pico_draft_ids

                    drafts = await pico_draft_ids(own)
                    hits = [h for h in hits if h["scope"] == "school" or h["artifact_id"] not in drafts]
                except Exception:  # noqa: BLE001 — no ledger here: keep the index's word
                    logger.warning("kb_search draft filter unavailable")
            if include_school and hits:
                # #1175: Meili knows school_id only. edu says which school
                # files this teacher may read now (field perm · active · read).
                # edu unreachable → school rows dropped, never guessed.
                try:
                    from app.edu_school import keep_visible_school_hits

                    hits, school_bind = await keep_visible_school_hits(principal, hits)
                except Exception:  # no edu adapter: fail closed
                    logger.exception("kb_search school bind failed")
                    hits = [h for h in hits if str(h.get("scope") or "member") != "school"]
                    school_bind = "unavailable"
                if school_bind == "unavailable":
                    degraded = True
            hits = hits[:limit]

        sources = [
            {
                "title": str(h.get("title") or "材料"),
                "artifact_id": str(h.get("artifact_id") or ""),
                "snippet": str(h.get("excerpt") or ""),
                "url": "",
            }
            for h in hits
            if h.get("artifact_id")
        ]
        bind_note = (
            "学校权限核验连不上，学校材料这次没有返回，不能编造。"
            if school_bind == "unavailable"
            else ""
        )
        if not hits:
            return {
                "hits": [],
                "count": 0,
                "honest_miss": True,
                "degraded": degraded,
                "mode": mode,
                "retrieved": False,
                "sources": [],
                "school_bind": school_bind,
                "user_message": (
                    (bind_note or "未在已入库材料中命中该问题。")
                    if mode == "keyword"
                    else "材料库暂时不可用，没有查到。不能编造材料内容。"
                ),
            }
        engine = "关键词检索"
        return {
            "hits": hits,
            "count": len(hits),
            "honest_miss": False,
            "degraded": degraded,
            "mode": mode,
            "retrieved": True,
            "sources": sources,
            "school_bind": school_bind,
            "user_message": f"命中 {len(hits)} 条材料依据（{engine}，含出处）。" + bind_note,
        }

    async def generate_html(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        title = _ensure_extension(_artifact_title(args), ".html")
        marker = _marker_arg(args)
        body = _optional_text(args, "body", maximum=_MAX_DOC_BODY)
        from pico_orchestrator.html_ledger_images import (
            canonicalize_pico_artifact_refs,
            collect_pico_artifact_refs,
            is_image_bytes,
            parse_image_artifact_ids,
        )

        try:
            index_ids = parse_image_artifact_ids(args.get("image_artifact_ids"))
        except TypeError as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        # Keep pico-artifact:<id> on the ledger. Inlining data: at write turned
        # six PNGs into a 12MB utf8 row; GET /v1/tasks then froze 结果区 chips.
        body = canonicalize_pico_artifact_refs(body or "", index_ids)
        landed: list[str] = []
        skipped: list[str] = []
        for aid in collect_pico_artifact_refs(body, []):
            row = await store.read(principal, artifact_id=aid, title=None)
            if row is None:
                skipped.append(aid)
                continue
            try:
                blob = _artifact_bytes(row)
            except ToolError:
                skipped.append(aid)
                continue
            if is_image_bytes(blob):
                landed.append(aid)
            else:
                skipped.append(aid)
        images_meta = {"landed": landed, "skipped": skipped}
        try:
            raw = build_html_document(
                title=title,
                marker=marker,
                body=body,
                enforce_body_max=False,
            )
        except ValueError as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        # Store HTML as UTF-8 text so verify_html + human open can read it.
        # build_html_document returns bytes; base64 storage made L0 self-check
        # fail closed and models recited engineer walls into the main bubble (#394 Y1).
        content: str | bytes = raw
        if isinstance(raw, bytes):
            content = raw.decode("utf-8")
        result = await with_io_timeout(
            store.write(
                principal,
                title=title,
                content=content,
                kind="html",
            ),
            what="generate_html_document",
        )
        result["format"] = "html"
        result["marker"] = marker
        result = attach_preview_meta(result, principal, store=store)
        result = _attach_write_observation(
            result, kind="html", title=title, raw=content
        )
        if images_meta.get("landed") or images_meta.get("skipped"):
            result["images"] = images_meta
            obs = result.get("observation")
            if isinstance(obs, dict):
                obs["images"] = images_meta
        run_id = current_run_id(principal, store) or result.get("run_id")
        if isinstance(content, str):
            materialize_workspace_html(
                principal,
                run_id=str(run_id) if run_id else None,
                title=title,
                content=content,
            )
        school = result.get("school") if isinstance(result.get("school"), dict) else {}
        if school.get("landed") is True:
            result["school_landed"] = True
        elif school:
            result["school_landed"] = False
            note = str(school.get("user_message") or school.get("error") or "").strip()
            if note:
                result["user_message"] = note
        await emit_sandbox_usage(
            principal,
            extra={
                "duration_ms": 0,
                "artifact_id": result.get("artifact_id"),
                "workspace_id": result.get("workspace_id"),
                "phase": "write",
                "tool": "generate_html_document",
            },
            ok=True,
        )
        return result

    async def _load_spec_images(principal: Principal, spec: object) -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for aid in getattr(spec, "image_ids", lambda: ())():
            # Production LedgerArtifactStore.read is keyword-only and requires title=.
            # Memory-store tests used to default title=None and hid this miss.
            # Missing id: skip. Do not fail the whole deck (S2 first-write).
            row = await store.read(principal, artifact_id=aid, title=None)
            if row is None:
                continue
            out[str(aid)] = _artifact_bytes(row)
        return out

    def _spec_arg(args: dict[str, Any]) -> object | None:
        spec = args.get("spec")
        blocks = args.get("blocks")
        # Live F4: Pi sent spec={"images": []} (or kpi_table_title) AND sibling
        # top-level blocks. Preferring spec dropped the slides → 不能为空.
        if isinstance(spec, dict):
            have = spec.get("blocks")
            if (not isinstance(have, list) or not have) and isinstance(blocks, list) and blocks:
                return {**spec, "blocks": blocks}
            return spec
        if spec is not None:
            return spec
        if blocks is not None:
            return blocks
        return None

    def _has_new_office_content(args: dict[str, Any]) -> bool:
        return any(args.get(key) is not None for key in ("body", "spec", "blocks"))

    def _docx_is_patch(args: dict[str, Any]) -> bool:
        if _has_new_office_content(args):
            return False
        if args.get("paragraph_index") is not None:
            return True
        if str(args.get("comment") or "").strip():
            return True
        if args.get("values") is not None:
            return True
        return bool(str(args.get("text") or "").strip())

    def _pptx_is_patch(args: dict[str, Any]) -> bool:
        if _has_new_office_content(args):
            return False
        if str(args.get("new_title") or "").strip():
            return True
        if args.get("values") is not None:
            return True
        return args.get("slide_index") is not None

    def _xlsx_is_patch(args: dict[str, Any]) -> bool:
        if _has_new_office_content(args):
            return False
        if str(args.get("cell") or args.get("address") or "").strip():
            return True
        return args.get("values") is not None

    async def generate_docx(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        if _docx_is_patch(args):
            return await edit_docx(principal, args)
        title = _ensure_extension(_artifact_title(args), ".docx")
        marker = _marker_arg(args)
        spec_raw = _spec_arg(args)
        try:
            if spec_raw is not None:
                if isinstance(spec_raw, list):
                    spec_raw = {
                        "kind": "docx",
                        "title": title,
                        "marker": marker,
                        "blocks": spec_raw,
                    }
                elif isinstance(spec_raw, dict):
                    spec_raw = {
                        **spec_raw,
                        "kind": spec_raw.get("kind") or "docx",
                        "title": spec_raw.get("title") or title,
                        "marker": spec_raw.get("marker") or marker,
                    }
                spec = parse_spec(spec_raw, default_kind="docx")
                raw = render_spec(spec, images=await _load_spec_images(principal, spec))
            else:
                body = _optional_text(args, "body", maximum=_MAX_DOC_BODY)
                require_docx_body(body)
                raw = build_docx_document(title=title, marker=marker, body=body)
        except (ValueError, TypeError) as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        result = await store.write(
            principal,
            title=title,
            content=raw,
            kind="docx",
        )
        result["format"] = "docx"
        result["marker"] = marker
        result["via"] = "spec" if spec_raw is not None else "plain"
        return _attach_write_observation(result, kind="docx", title=title, raw=raw)

    async def generate_pptx(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        if _pptx_is_patch(args):
            return await edit_pptx(principal, args)
        title = _ensure_extension(_artifact_title(args), ".pptx")
        marker = _marker_arg(args)
        spec_raw = _spec_arg(args)
        try:
            if spec_raw is not None:
                if isinstance(spec_raw, list):
                    spec_raw = {
                        "kind": "pptx",
                        "title": title,
                        "marker": marker,
                        "blocks": spec_raw,
                    }
                elif isinstance(spec_raw, dict):
                    spec_raw = {
                        **spec_raw,
                        "kind": spec_raw.get("kind") or "pptx",
                        "title": spec_raw.get("title") or title,
                        "marker": spec_raw.get("marker") or marker,
                    }
                spec = parse_spec(spec_raw, default_kind="pptx")
                raw = render_spec(spec, images=await _load_spec_images(principal, spec))
            else:
                body = _optional_text(args, "body", maximum=_MAX_DOC_BODY)
                require_pptx_body(body)
                raw = build_pptx_document(title=title, marker=marker, body=body)
        except (ValueError, TypeError) as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        result = await store.write(
            principal,
            title=title,
            content=raw,
            kind="pptx",
        )
        result["format"] = "pptx"
        result["marker"] = marker
        result["via"] = "spec" if spec_raw is not None else "plain"
        return _attach_write_observation(result, kind="pptx", title=title, raw=raw)

    async def generate_xlsx(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        if _xlsx_is_patch(args):
            return await edit_xlsx(principal, args)
        title = _ensure_extension(_artifact_title(args), ".xlsx")
        marker = _marker_arg(args)
        spec_raw = _spec_arg(args)
        try:
            if spec_raw is not None:
                if isinstance(spec_raw, list):
                    spec_raw = {
                        "kind": "xlsx",
                        "title": title,
                        "marker": marker,
                        "blocks": spec_raw,
                    }
                elif isinstance(spec_raw, dict):
                    spec_raw = {
                        **spec_raw,
                        "kind": spec_raw.get("kind") or "xlsx",
                        "title": spec_raw.get("title") or title,
                        "marker": spec_raw.get("marker") or marker,
                    }
                spec = parse_spec(spec_raw, default_kind="xlsx")
                raw = render_spec(spec, images=await _load_spec_images(principal, spec))
            else:
                body = _optional_text(args, "body", maximum=_MAX_DOC_BODY)
                raw = build_xlsx_document(title=title, marker=marker, body=body)
        except (ValueError, TypeError) as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        result = await store.write(
            principal,
            title=title,
            content=raw,
            kind="xlsx",
        )
        result["format"] = "xlsx"
        result["marker"] = marker
        result["via"] = "spec" if spec_raw is not None else "plain"
        return _attach_write_observation(result, kind="xlsx", title=title, raw=raw)

    async def render_document(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        spec_raw = args.get("spec") if args.get("spec") is not None else args
        try:
            spec = parse_spec(spec_raw)
            raw = render_spec(spec, images=await _load_spec_images(principal, spec))
        except (ValueError, TypeError) as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        ext = f".{spec.kind}"
        title = _ensure_extension(str(args.get("title") or spec.title or f"pico{ext}"), ext)
        result = await store.write(
            principal,
            title=title,
            content=raw,
            kind=spec.kind,
        )
        result["format"] = spec.kind
        result["via"] = "spec"
        check = verify_office_bytes(raw, ext)
        result["valid_ooxml"] = check.get("valid_ooxml")
        return _attach_write_observation(
            result, kind=spec.kind, title=title, raw=raw
        )

    def _office_ext_from_args(args: dict[str, Any]) -> str:
        try:
            return guess_office_ext(
                kind=str(args.get("kind") or ""),
                title=str(args.get("title") or args.get("filename") or ""),
            )
        except ValueError as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc

    async def inspect_document(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        ext = _office_ext_from_args(args)
        row, raw = await _load_office(principal, args, ext=ext)
        sheet = args.get("sheet")
        if sheet is not None and sheet != "":
            try:
                sheet = int(sheet)
            except (TypeError, ValueError):
                sheet = str(sheet).strip()
        else:
            sheet = None
        header_rows = _optional_int(args, "header_rows")
        try:
            outline = inspect_office_bytes(
                raw,
                ext,
                sheet=sheet,
                header_rows=1 if header_rows is None else header_rows,
                start_row=_optional_int(args, "start_row"),
                start_col=_optional_int(args, "start_col"),
                max_rows=_optional_int(args, "max_rows"),
                max_cols=_optional_int(args, "max_cols"),
            )
        except (ValueError, TypeError) as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        outline["artifact_id"] = row.get("artifact_id")
        outline["title"] = row.get("title")
        kept = 0
        for blob in extract_embedded_images(raw, ext):
            if remember_conversation_png(blob):
                kept += 1
        outline["extracted_images"] = kept
        return outline

    async def verify_document(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        try:
            ext = guess_office_ext(
                kind=str(args.get("kind") or ""),
                title=str(args.get("title") or ""),
            )
        except ValueError as exc:
            return {
                "ok": False,
                "valid_ooxml": False,
                "error": str(exc),
                "title": args.get("title"),
            }
        row, raw = await _load_office(principal, args, ext=ext)
        check = verify_office_bytes(raw, ext)
        check["artifact_id"] = row.get("artifact_id")
        check["title"] = row.get("title")
        return check

    async def _load_office(
        principal: Principal,
        args: dict[str, Any],
        *,
        ext: str,
    ) -> tuple[dict[str, Any], bytes]:
        artifact_id = args.get("artifact_id")
        title = args.get("title")
        artifact_id = str(artifact_id).strip() if artifact_id is not None else None
        title = str(title).strip() if title is not None else None
        if not artifact_id and not title:
            raise ToolError(
                "tool.invalid_arguments",
                "请提供已上传文件的 artifact_id 或 title。",
            )
        row = await store.read(
            principal,
            artifact_id=artifact_id or None,
            title=title or None,
        )
        if row is None:
            raise ToolError(
                "artifact.not_found",
                "找不到这份文件。请先在工作台上传原件再改。",
            )
        raw = _artifact_bytes(row)
        title_name = str(row.get("title") or args.get("title") or "")
        try:
            guessed = guess_office_ext(kind=ext.lstrip("."), title=title_name)
        except ValueError as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        from pico_orchestrator.office.legacy import office_ext_for_bytes

        check_ext = office_ext_for_bytes(guessed, raw)
        if not is_valid_ooxml_package(raw, check_ext):
            raise ToolError(
                "artifact.not_ooxml",
                f"这份不是真 {check_ext} 原件，不能当改稿保存。",
            )
        return row, raw

    def _values_arg(args: dict[str, Any]) -> dict[str, str] | None:
        raw = args.get("values")
        if raw is None:
            return None
        if not isinstance(raw, dict) or not raw:
            raise ToolError(
                "tool.invalid_arguments",
                "values 必须是对象，例如 {\"姓名\": \"张三\"}。"
                "它只替换文中的 {{key}}，不是单元格地址映射。"
                "改格子请用 cell + value（一次一格）。",
            )
        mapped: dict[str, str] = {}
        cell_like: list[str] = []
        for key, value in raw.items():
            name = str(key).strip()
            if not name:
                continue
            if _CELL_ADDRESS_RE.match(name):
                cell_like.append(name.upper())
                continue
            mapped[name] = str(value)
        if cell_like:
            shown = ", ".join(cell_like[:6])
            raise ToolError(
                "tool.invalid_arguments",
                "values 不是单元格映射（收到 "
                f"{shown}）。改格子请用 cell + value，一次一格。"
                "values 只替换文中的 {{key}}。",
            )
        if not mapped:
            raise ToolError(
                "tool.invalid_arguments",
                "values 必须是对象，例如 {\"姓名\": \"张三\"}。"
                "它只替换文中的 {{key}}，不是单元格地址映射。",
            )
        return mapped

    async def edit_docx(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        row, raw = await _load_office(principal, args, ext=".docx")
        values = _values_arg(args)
        comment = str(args.get("comment") or "").strip()
        index = _optional_int(args, "paragraph_index")
        text = str(args.get("text") or "").strip()
        if values is None and not comment and not text:
            raise ToolError(
                "tool.invalid_arguments",
                "请指定 text（改一段）、comment（留批注）或 values（套 {{key}}）。",
            )
        if (text or comment) and index is None:
            raise ToolError("tool.invalid_arguments", "请指定 paragraph_index（从 1 起）。")

        def _apply() -> tuple[bytes, Any | None, bool]:
            edited = raw
            receipt = None
            changed = False
            if values is not None:
                receipt = fill_office_with_receipt(edited, ".docx", values)
                if receipt.filled:
                    edited = receipt.data
                    changed = True
            if comment:
                edited = comment_docx_bytes(edited, paragraph_index=index or 1, text=comment)
                changed = True
            if text:
                edited = edit_docx_bytes(edited, paragraph_index=index or 1, text=text)
                changed = True
            return edited, receipt, changed

        try:
            edited, fill_receipt, changed = await _run_bounded(
                asyncio.to_thread(_apply),
                seconds=_EDIT_TIMEOUT_S,
                code="office.timeout",
                message="改文档超时（20 秒）。请换更小的文件或稍后再试。",
            )
        except ValueError as exc:
            raise ToolError("tool.invalid_arguments", str(exc)) from exc
        out_title = _ensure_extension(
            str(args.get("output_title") or row.get("title") or "已改.docx"),
            ".docx",
        )
        extra: dict[str, Any] = {"paragraph_index": index, "title": out_title}
        if comment:
            extra["commented"] = True
        receipt = _office_edit_receipt(
            kind="docx",
            row=row,
            raw=raw,
            edited=edited,
            fill_receipt=fill_receipt,
            extra=extra,
            changed=changed,
        )
        if not receipt["edited"]:
            return receipt
        result = await store.write(
            principal,
            title=out_title,
            content=edited,
            kind="docx",
        )
        result.update(receipt)
        result["edited"] = True
        return _attach_write_observation(result, kind="docx", title=out_title, raw=edited)

    async def edit_pptx(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        row, raw = await _load_office(principal, args, ext=".pptx")
        values = _values_arg(args)
        new_title = str(args.get("new_title") or "").strip()
        index = _optional_int(args, "slide_index", default=1) or 1
        if values is None and not new_title:
            raise ToolError(
                "tool.invalid_arguments",
                "请指定 new_title（改页标题）或 values（套 {{key}}）。",
            )

        def _apply() -> tuple[bytes, Any | None, bool]:
            edited = raw
            receipt = None
            changed = False
            if values is not None:
                receipt = fill_office_with_receipt(edited, ".pptx", values)
                if receipt.filled:
                    edited = receipt.data
                    changed = True
            if new_title:
                edited = edit_pptx_title_bytes(
                    edited, slide_index=index, new_title=new_title
                )
                changed = True
            return edited, receipt, changed

        try:
            edited, fill_receipt, changed = await _run_bounded(
                asyncio.to_thread(_apply),
                seconds=_EDIT_TIMEOUT_S,
                code="office.timeout",
                message="改文档超时（20 秒）。请换更小的文件或稍后再试。",
            )
        except ValueError as extra_err:
            raise ToolError("tool.invalid_arguments", str(extra_err)) from extra_err
        out_title = _ensure_extension(
            str(args.get("output_title") or row.get("title") or "已改.pptx"),
            ".pptx",
        )
        receipt = _office_edit_receipt(
            kind="pptx",
            row=row,
            raw=raw,
            edited=edited,
            fill_receipt=fill_receipt,
            extra={"slide_index": index, "title": out_title},
            changed=changed,
        )
        if not receipt["edited"]:
            return receipt
        result = await store.write(
            principal,
            title=out_title,
            content=edited,
            kind="pptx",
        )
        result.update(receipt)
        result["edited"] = True
        return _attach_write_observation(result, kind="pptx", title=out_title, raw=edited)

    async def edit_xlsx(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        row, raw = await _load_office(principal, args, ext=".xlsx")
        values = _values_arg(args)
        cell = str(args.get("cell") or args.get("address") or "").strip()
        value = args.get("value")
        sheet = args.get("sheet")
        if values is None and not cell:
            raise ToolError(
                "tool.invalid_arguments",
                "请指定 cell（如 D2）和 value，或 values（套 {{key}}）。",
            )

        def _apply() -> tuple[bytes, Any | None, bool]:
            edited = raw
            receipt = None
            changed = False
            if values is not None:
                receipt = fill_office_with_receipt(edited, ".xlsx", values)
                if receipt.filled:
                    edited = receipt.data
                    changed = True
            if cell:
                if value is None:
                    raise ValueError("改格需要 value。")
                edited = edit_xlsx_cell_bytes(
                    edited,
                    cell=cell,
                    value=str(value),
                    sheet=sheet if isinstance(sheet, (str, int)) or sheet is None else str(sheet),
                )
                changed = True
            return edited, receipt, changed

        try:
            edited, fill_receipt, changed = await _run_bounded(
                asyncio.to_thread(_apply),
                seconds=_EDIT_TIMEOUT_S,
                code="office.timeout",
                message="改文档超时（20 秒）。请换更小的文件或稍后再试。",
            )
        except ValueError as extra_err:
            raise ToolError("tool.invalid_arguments", str(extra_err)) from extra_err
        out_title = _ensure_extension(
            str(args.get("output_title") or row.get("title") or "已改.xlsx"),
            ".xlsx",
        )
        receipt = _office_edit_receipt(
            kind="xlsx",
            row=row,
            raw=raw,
            edited=edited,
            fill_receipt=fill_receipt,
            extra={"cell": cell or None, "title": out_title},
            changed=changed,
        )
        if not receipt["edited"]:
            return receipt
        result = await store.write(
            principal,
            title=out_title,
            content=edited,
            kind="xlsx",
        )
        result.update(receipt)
        result["edited"] = True
        return _attach_write_observation(result, kind="xlsx", title=out_title, raw=edited)

    async def generate_image(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from pico_orchestrator.true_pi.runner import attach_generated_image_path

        prompt = _required_text(args, "prompt", maximum=2000)
        title_raw = args.get("title")
        title_hint = str(title_raw).strip() if isinstance(title_raw, str) else ""
        from pico_orchestrator.image_generate import billed_image_model, selected_image_provider

        image_model = billed_image_model()
        run_id = current_run_id(principal, store)
        try:
            raw, ext, usage = await _run_bounded(
                generate_image_with_usage(prompt, run_id=run_id),
                # F5: one Retry-After rest (≤ image timeout window) + one POST.
                seconds=_IMAGE_TIMEOUT_S * 2,
                code="image.timeout",
                message="出图超时（90 秒）。请稍后重试，不能编造图片。",
            )
            title = _ensure_extension(title_hint or "示意图", f".{ext}")
            kind = "png" if ext == "png" else "jpg"
            result = await store.write(
                principal,
                title=title,
                content=raw,
                kind=kind,
            )
            result["format"] = ext
            result["user_message"] = (
                "图已生成。放进 Word/PPT 请按 read_office_skill 的插图说明操作。"
                "放进 HTML 请用 src=\"pico-artifact:<id>\"。"
                "已经嵌进文件的不要再单独交一份。"
            )
            extra = {
                "bytes": len(raw),
                "format": ext,
                "provider": selected_image_provider(),
                "artifact_id": result.get("artifact_id"),
            }
            if isinstance(usage, dict):
                extra.update(usage)
            await emit_image_usage(
                principal,
                ok=True,
                model=image_model,
                extra=extra,
            )
        except Exception:
            await emit_image_usage(
                principal,
                ok=False,
                model=image_model,
                extra={"provider": selected_image_provider()},
            )
            raise
        await attach_generated_image_path(run_id, result, kind, raw)
        return _attach_write_observation(result, kind=kind, title=title, raw=raw)

    async def generate_diagram(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from pico_orchestrator.true_pi.runner import attach_generated_image_path

        source = _required_text(args, "source", maximum=32_000)
        kind_raw = args.get("kind")
        kind = str(kind_raw).strip() if isinstance(kind_raw, str) else "mermaid"
        title_raw = args.get("title")
        title_hint = str(title_raw).strip() if isinstance(title_raw, str) else ""
        raw, svg, meta = await _run_bounded(
            render_diagram_bytes(source, kind=kind or "mermaid"),
            seconds=_DIAGRAM_TIMEOUT_S,
            code="diagram.timeout",
            message="结构图超时（30 秒）。请稍后重试，不能假装画出结构图。",
        )
        title = _ensure_extension(title_hint or "结构图", ".png")
        result = await store.write(
            principal,
            title=title,
            content=raw,
            kind="png",
        )
        result["format"] = "png"
        result["diagram_kind"] = meta.get("kind") or "mermaid"
        result["engine"] = meta.get("engine")
        if svg:
            result["svg"] = svg
        if meta.get("svg_omitted"):
            result["svg_omitted"] = True
        result["user_message"] = (
            "结构图已生成。放进 Word/PPT 请按 read_office_skill 的插图说明操作。"
            "已经嵌进文件的不要再单独交一份。"
        )
        await attach_generated_image_path(current_run_id(principal, store), result, "png", raw)
        return _attach_write_observation(result, kind="png", title=title, raw=raw)

    async def verify_html(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        """Static HTML self-check — never claims runtime PASS without evidence."""
        artifact_id = args.get("artifact_id")
        title = args.get("title")
        artifact_id = str(artifact_id).strip() if artifact_id is not None else None
        title = str(title).strip() if title is not None else None
        inline = args.get("content")
        content: str | None = None
        source = "inline"
        art_meta: dict[str, Any] = {}
        if isinstance(inline, str) and inline.strip():
            content = inline
            if len(content) > _MAX_ARTIFACT_CONTENT:
                raise ToolError(
                    "tool.invalid_arguments",
                    f"content exceeds {_MAX_ARTIFACT_CONTENT} characters",
                )
        else:
            if not artifact_id and not title:
                raise ToolError(
                    "tool.invalid_arguments",
                    "artifact_id, title, or content is required",
                )
            result = await store.read(
                principal,
                artifact_id=artifact_id or None,
                title=title or None,
            )
            if result is None:
                raise ToolError("artifact.not_found", "Artifact not found")
            art_meta = {
                "artifact_id": result.get("artifact_id"),
                "title": result.get("title"),
                "kind": result.get("kind"),
            }
            body = result.get("content")
            if not isinstance(body, str) or not body.strip():
                # Legacy base64 HTML (bytes write path) — decode for structure only.
                b64 = result.get("content_base64")
                if isinstance(b64, str) and b64.strip():
                    import base64

                    try:
                        body = base64.b64decode(b64.encode("ascii"), validate=False).decode(
                            "utf-8", errors="replace"
                        )
                    except Exception:  # noqa: BLE001 — corrupt payload → fail check
                        body = None
            if not isinstance(body, str) or not body.strip():
                return {
                    "ok": False,
                    "overall": "fail",
                    "checks": [
                        {
                            "name": "content_readable",
                            "status": "fail",
                            "detail": "artifact is binary or empty text",
                        }
                    ],
                    # Machine-only note — never user-facing prose (human_package strips echoes).
                    "honest_note": "internal_only: content_unreadable; fix artifact, do not narrate to user",
                    **art_meta,
                }
            content = body
            source = "artifact"
        assert content is not None
        checks = _static_html_checks(content)
        statuses = {c["status"] for c in checks}
        if "fail" in statuses:
            overall = "fail"
        elif statuses == {"pass"} or statuses <= {"pass"}:
            overall = "pass"
        else:
            overall = "partial"
        # H3: layered verification — L0 structure only; L1 interaction never claimed here.
        # honest_note is control-plane only; models must not paste it into main bubble.
        verification_level = "L0_structure"
        interaction_status = "not_run"
        honest = (
            "internal_only: structure_ok; user reply = filename + open/download only; no L0/L1 dump"
            if overall != "fail"
            else "internal_only: structure_fail; fix or honest short failure; no field table to user"
        )
        return {
            "ok": overall != "fail",
            "overall": overall,
            "source": source,
            "checks": checks,
            "honest_note": honest,
            "verification_level": verification_level,
            "interaction_status": interaction_status,
            "levels": {
                "L0": {
                    "name": "structure",
                    "status": overall,
                    "ran": True,
                },
                "L1": {
                    "name": "browser_interaction",
                    "status": "not_run",
                    "ran": False,
                    "note": "internal_only: no headless browser in this tool",
                },
            },
            **art_meta,
        }

    async def inspect_preview(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        """S2 see-page: title/h1 plus PNG raster of THIS run's HTML. Never fetches URLs."""
        started = time.perf_counter()
        artifact_id = args.get("artifact_id")
        artifact_id = str(artifact_id).strip() if artifact_id is not None else None
        preview_url = args.get("preview_url") or args.get("url")
        preview_url = str(preview_url).strip() if preview_url is not None else None
        run_id = current_run_id(principal, store)
        phase_extra: dict[str, Any] = {
            "tool": "sandbox_preview_inspect",
            "phase": "inspect",
            "workspace_id": workspace_id_for(
                principal.school_id, principal.membership_id, run_id
            ),
        }

        async def _emit(ok: bool, extra: dict[str, Any]) -> None:
            duration_ms = int((time.perf_counter() - started) * 1000)
            payload = {**phase_extra, **extra, "duration_ms": duration_ms}
            await emit_sandbox_usage(principal, extra=payload, ok=ok)

        try:
            if not artifact_id and preview_url:
                parsed = try_parse_artifact_preview_url(preview_url)
                from urllib.parse import urlparse as _urlparse

                host_present = bool(
                    _urlparse(preview_url).scheme in {"http", "https"}
                    and _urlparse(preview_url).hostname
                )
                if parsed and parsed.get("has_sig"):
                    err = verify_preview_sig(
                        artifact_id=str(parsed["artifact_id"]),
                        school_id=principal.school_id,
                        membership_id=principal.membership_id,
                        run_id=run_id,
                        exp=int(parsed.get("exp") or 0),
                        sig=str(parsed.get("sig") or ""),
                    )
                    if err:
                        if host_present:
                            deny_non_preview_url(preview_url)
                        raise ToolError(err, "预览签名无效或已过期")
                    artifact_id = str(parsed["artifact_id"])
                elif parsed and not host_present:
                    artifact_id = str(parsed["artifact_id"])
                else:
                    deny_non_preview_url(preview_url)
            if not artifact_id:
                raise ToolError(
                    "tool.invalid_arguments",
                    "artifact_id or preview_url is required",
                )
            row = await with_io_timeout(
                store.read(principal, artifact_id=artifact_id, title=None),
                what="sandbox_preview_inspect",
            )
            if row is None:
                raise ToolError("artifact.not_found", "Artifact not found")
            assert_same_run(row, run_id)
            html = html_from_artifact_row(row)
            title_text, h1_text = extract_title_h1(html)
            seen = bool(title_text or h1_text)
            meta = attach_preview_meta(
                {
                    "artifact_id": row.get("artifact_id") or artifact_id,
                    "run_id": row.get("run_id") or run_id,
                    "title": row.get("title"),
                    "kind": row.get("kind"),
                },
                principal,
                store=store,
            )
            raster_fields: dict[str, Any] = {}
            screenshot_id = None
            try:
                png = await raster_html_isolated(html)
                if png and png.startswith(PNG_MAGIC):
                    shot_title = (
                        f"inspect-{safe_segment(str(meta.get('artifact_id') or 'page'), fallback='page')}.png"
                    )
                    deny_secret_filename(shot_title)
                    shot = await with_io_timeout(
                        store.write(
                            principal,
                            title=shot_title,
                            content=png,
                            kind="image",
                        ),
                        what="sandbox_preview_inspect_raster",
                    )
                    raster_fields = raster_meta_from_write(shot, byte_size=len(png))
                    screenshot_id = raster_fields.get("screenshot", {}).get("artifact_id")
                    remember_conversation_png(png)
                    seen = True
            except Exception:  # noqa: BLE001 — raster must not drop title/h1
                raster_fields = {}
            out = {
                "ok": True,
                "seen": seen,
                "title": title_text,
                "h1": h1_text,
                "artifact_id": meta.get("artifact_id"),
                "preview_path": meta.get("preview_path"),
                "preview_url": meta.get("preview_url"),
                "workspace_id": meta.get("workspace_id"),
                "message": (
                    f"已看见页面 title={title_text or '（无）'} h1={h1_text or '（无）'}"
                    if (title_text or h1_text)
                    else "已打开本次预览，但文档没有 title/h1"
                ),
                **raster_fields,
            }
            extra_ok: dict[str, Any] = {
                "artifact_id": out["artifact_id"],
                "workspace_id": out["workspace_id"],
                "seen": seen,
            }
            if screenshot_id:
                extra_ok["screenshot_artifact_id"] = screenshot_id
            await _emit(True, extra_ok)
            return out
        except ToolError as exc:
            await _emit(False, {"error_code": exc.code, "artifact_id": artifact_id})
            raise

    def _parse_browser_url(url: str) -> None:
        try:
            parse_public_http_url(url)
        except ToolError as exc:
            if exc.code != "web.denied":
                raise
            if urlsplit(url).scheme == "file" or url.startswith(("/", "./", "outputs/")):
                raise ToolError(
                    exc.code, f"{exc.message}。看本次 Run 生成的 HTML 用 sandbox_preview_inspect。"
                ) from exc
            raise

    def _password_fact(out: Any) -> Any:
        if (
            isinstance(out, dict)
            and out.get("kind", "browser") == "browser"
            and out.get("has_password_input") is False
        ):
            return {"page_fact": "这一页没检测到密码框", **out}
        return out

    async def browser_open(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        """B2: open a public page in the isolated sidecar. Human-in-the-loop login."""
        started = time.perf_counter()
        url = args.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ToolError("tool.invalid_arguments", "url 必须是非空字符串")
        url = url.strip()
        run_id = current_run_id(principal, store)
        ws = workspace_id_for(principal.school_id, principal.membership_id, run_id)
        extra_base: dict[str, Any] = {
            "tool": "sandbox_browser_open",
            "phase": "browser_open",
            "workspace_id": ws,
        }

        async def _emit(ok: bool, extra: dict[str, Any]) -> None:
            duration_ms = int((time.perf_counter() - started) * 1000)
            await emit_sandbox_usage(
                principal,
                extra={**extra_base, **extra, "duration_ms": duration_ms},
                ok=ok,
            )

        try:
            _parse_browser_url(url)
            out = await sidecar_json(
                "POST",
                "/v1/internal/sessions/open",
                json_body={
                    "school_id": principal.school_id,
                    "membership_id": principal.membership_id,
                    "run_id": run_id,
                    "url": url,
                },
            )
            if (
                not isinstance(out, dict)
                or type(out.get("session_ttl_seconds")) is not int
                or out["session_ttl_seconds"] <= 0
            ):
                raise ToolError("sandbox.unavailable", "隔离沙箱返回异常")
            extra_ok = {
                "workspace_id": out.get("workspace_id") or ws,
                "session_id": out.get("session_id"),
            }
            await _emit(True, extra_ok)
            return _password_fact(out)
        except ToolError as exc:
            await _emit(False, {"error_code": exc.code, "workspace_id": ws})
            raise

    def _sandbox_session_arg(args: dict[str, Any]) -> str:
        """Always the teacher's open sandbox (one desk per teacher). Models invent
        ids like "default", or reuse an sbox_ id from an earlier, closed sandbox
        (#1233: a wasted round on session_not_found); neither may lose the page."""
        _ = args
        return "current"

    async def browser_screenshot(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        started = time.perf_counter()
        session_id = _sandbox_session_arg(args)
        run_id = current_run_id(principal, store)
        ws = workspace_id_for(principal.school_id, principal.membership_id, run_id)

        async def _emit(ok: bool, extra: dict[str, Any]) -> None:
            duration_ms = int((time.perf_counter() - started) * 1000)
            await emit_sandbox_usage(
                principal,
                extra={
                    "tool": "sandbox_browser_screenshot",
                    "phase": "browser_screenshot",
                    "workspace_id": ws,
                    "session_id": session_id,
                    "duration_ms": duration_ms,
                    **extra,
                },
                ok=ok,
            )

        try:
            out = await sidecar_json(
                "GET",
                f"/v1/internal/sessions/{session_id}",
                params={
                    "school_id": principal.school_id,
                    "membership_id": principal.membership_id,
                },
            )
            if not isinstance(out, dict):
                raise ToolError("sandbox.unavailable", "隔离沙箱返回异常")
            png: bytes | None = None
            try:
                raw = await sidecar_json(
                    "GET",
                    f"/v1/internal/sessions/{session_id}/png",
                    params={
                        "school_id": principal.school_id,
                        "membership_id": principal.membership_id,
                    },
                )
                if isinstance(raw, (bytes, bytearray)) and bytes(raw).startswith(
                    PNG_MAGIC
                ):
                    png = bytes(raw)
            except Exception:
                logger.debug("sandbox screenshot png fetch skipped", exc_info=True)
            if png:
                remember_conversation_png(png)
                # The bridge hands this to Pi as image content and drops it from
                # the text the ledger keeps (#1206 · model sees the page now).
                out = {**out, "image_png_base64": base64.b64encode(png).decode("ascii")}
                try:
                    shot = await with_io_timeout(
                        write_browser_screenshot(
                            store,
                            principal,
                            name=str(args.get("name") or ""),
                            page_title=str(out.get("title") or ""),
                            png=png,
                        ),
                        what="sandbox_browser_screenshot_png",
                    )
                except Exception:
                    logger.warning("sandbox screenshot artifact write failed", exc_info=True)
                    out["note"] = "截图没存进老师文件。"
                else:
                    out.update(raster_meta_from_write(shot, byte_size=len(png)))
                    out["screenshot"]["title"] = shot["title"]
            await _emit(True, {"workspace_id": out.get("workspace_id") or ws})
            return _password_fact(out)
        except ToolError as exc:
            await _emit(False, {"error_code": exc.code})
            raise

    async def _upload_from_ledger(
        principal: Principal, ids: Any, *, filename_ids: list[str] | None = None
    ) -> list[dict[str, str]]:
        """Ledger artifacts (e.g. the Word just generated) as upload payloads (#1219)."""
        out: list[dict[str, str]] = []
        explicit_ids = [str(i).strip() for i in (ids if isinstance(ids, list) else [ids])][:10]
        for artifact_id in [*(filename_ids or []), *explicit_ids]:
            if not artifact_id:
                continue
            row = await store.read(principal, artifact_id=artifact_id, title=None)
            if not row:
                raise ToolError("artifact.not_found", f"找不到产物 {artifact_id}")
            content = row.get("content")
            raw = content.encode("utf-8") if isinstance(content, str) and content else _artifact_bytes(row)
            out.append(
                {
                    "name": str(row.get("title") or row.get("user_label") or artifact_id),
                    "b64": base64.b64encode(raw).decode("ascii"),
                }
            )
        return out

    def _browser_hand(tool_name: str, action: str):
        """AI hands (#1207): one Playwright action in the teacher's own sidecar
        session, then a fresh ref snapshot. Thin adapter: sidecar refuses payment
        clicks (sandbox.human_required). Never logs `text`."""

        async def hand(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
            started = time.perf_counter()
            session_id = _sandbox_session_arg(args)
            run_id = current_run_id(principal, store)
            ws = workspace_id_for(principal.school_id, principal.membership_id, run_id)
            values_raw = args.get("values")
            values = (
                [str(v) for v in values_raw]
                if isinstance(values_raw, list)
                else ([str(values_raw)] if isinstance(values_raw, (str, int, float)) else [])
            )
            body = {
                "school_id": principal.school_id,
                "membership_id": principal.membership_id,
                "action": action,
                "ref": str(args.get("ref") or "").strip(),
                "text": str(args.get("text") or ""),
                "values": values,
                "key": str(args.get("key") or "").strip(),
                "submit": bool(args.get("submit")),
                "slowly": bool(args.get("slowly")),
                "url": str(args.get("url") or "").strip(),
                "seconds": float(args.get("time") or args.get("seconds") or 0),
                "text_gone": str(args.get("text_gone") or args.get("textGone") or ""),
                "double_click": bool(args.get("double_click") or args.get("doubleClick")),
            }
            if action == "tabs":
                body["tab_action"] = str(args.get("action") or "list").strip().lower()
                try:
                    body["index"] = max(0, int(args.get("index") or 0))
                except (TypeError, ValueError):
                    raise ToolError("tool.invalid_arguments", "index 必须是数字") from None
            if action == "fill_form":
                raw_fields = args.get("fields")
                if not isinstance(raw_fields, list) or not raw_fields:
                    raise ToolError("tool.invalid_arguments", "fields 必须是 [{ref, value}] 列表")
                body["fields"] = [
                    {"ref": str(f.get("ref") or "").strip(), "value": f.get("value")}
                    for f in raw_fields
                    if isinstance(f, dict)
                ]
            upload_artifacts: dict[str, str] = {}
            if action == "file_upload":
                filenames = [str(n) for n in (args.get("filenames") or []) if str(n).strip()]
                body["filenames"], filename_ids, box_files, upload_artifacts = (
                    await resolve_upload_filenames(store, principal, run_id, filenames)
                )
                body["files"] = box_files + await _upload_from_ledger(
                    principal, args.get("artifact_ids") or [], filename_ids=filename_ids
                )
                if not body["filenames"] and not body["files"]:
                    raise ToolError(
                        "tool.invalid_arguments", "要传的文件：filenames（产物或老师盘）或 artifact_ids"
                    )
            if action == "page_file":
                body["filenames"] = [str(n) for n in (args.get("filenames") or []) if str(n).strip()]
                body["files"] = await _upload_from_ledger(principal, args.get("artifact_ids") or [])
                if not body["filenames"] and not body["files"]:
                    raise ToolError(
                        "tool.invalid_arguments", "要传的文件：filenames（老师盘）或 artifact_ids（账本）"
                    )
            if action == "page_fn":
                body["fn"] = str(args.get("fn") or "").strip()
                raw_args = args.get("args")
                if raw_args is None:
                    body["fn_args"] = []
                elif isinstance(raw_args, list):
                    body["fn_args"] = raw_args
                else:
                    raise ToolError("tool.invalid_arguments", "args 必须是 JSON 列表")
                if not body["fn"]:
                    raise ToolError(
                        "tool.invalid_arguments",
                        "fn 必须是点号路径，例如 saveField 或 app.saveMaterial",
                    )
            if action == "navigate" and not body["url"]:
                raise ToolError("tool.invalid_arguments", "url 必须是非空字符串")
            if action in {"click", "hover", "type", "select_option", "file_upload"} and not body["ref"]:
                raise ToolError("tool.invalid_arguments", "ref 必须是快照里的编号")
            if action == "press_key" and not body["key"]:
                raise ToolError("tool.invalid_arguments", "key 必须是非空字符串")

            async def _mask_ask(password_refs: Any) -> None:
                if not password_refs or not run_id:
                    return
                from app.ask_mask import mask_ask

                from pico_orchestrator.true_pi.runner import mask_box_session

                fields = body.get("fields") or [{"ref": body["ref"], "value": body["text"]}]
                values = {str(f["value"]) for f in fields if f["ref"] in password_refs and f["value"]}
                # The page is already filled: whatever fails here, the teacher's turn goes on.
                done = await asyncio.gather(
                    mask_ask(run_id, values), mask_box_session(run_id, values), return_exceptions=True
                )
                for what, failed in zip(("ask", "box session"), done, strict=True):
                    if failed is not None:
                        logger.error("mask %s failed run_id=%s", what, run_id, exc_info=failed)

            async def _emit(ok: bool, extra: dict[str, Any]) -> None:
                duration_ms = int((time.perf_counter() - started) * 1000)
                await emit_sandbox_usage(
                    principal,
                    extra={
                        "tool": tool_name,
                        "phase": "browser_" + action,
                        "workspace_id": ws,
                        "session_id": session_id,
                        "duration_ms": duration_ms,
                        **extra,
                    },
                    ok=ok,
                )

            try:
                if body["url"]:
                    _parse_browser_url(body["url"])
                out = await sidecar_json(
                    "POST", f"/v1/internal/sessions/{session_id}/act", json_body=body
                )
                if not isinstance(out, dict):
                    raise ToolError("sandbox.unavailable", "隔离沙箱返回异常")
                await _mask_ask(out.pop("password_refs", None))
                await _emit(True, {"workspace_id": out.get("workspace_id") or ws})
                return _password_fact(out)
            except ToolError as exc:
                await _mask_ask(exc.password_refs)
                await _emit(False, {"error_code": exc.code})
                if action == "file_upload" and exc.code == "sandbox.file_not_found":
                    raise await upload_file_not_found(exc, upload_artifacts, run_id) from exc
                raise

        return hand

    async def document_open(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        """Open Office as a page/slide content box in the sandbox pane. Not LibreOffice chrome."""
        started = time.perf_counter()
        kind = str(args.get("kind") or "writer").strip().lower() or "writer"
        filename = str(args.get("filename") or args.get("title") or "").strip()
        artifact_id = str(args.get("artifact_id") or "").strip()
        body_text = _optional_text(args, "body", maximum=_MAX_DOC_BODY)
        run_id = current_run_id(principal, store)
        ws = workspace_id_for(principal.school_id, principal.membership_id, run_id)
        extra_base: dict[str, Any] = {
            "tool": "sandbox_document_open",
            "phase": "document_open",
            "workspace_id": ws,
        }

        async def _emit(ok: bool, extra: dict[str, Any]) -> None:
            duration_ms = int((time.perf_counter() - started) * 1000)
            await emit_sandbox_usage(
                principal,
                extra={**extra_base, **extra, "duration_ms": duration_ms},
                ok=ok,
            )

        try:
            if kind == "files":
                out = await sidecar_json(
                    "POST",
                    "/v1/internal/sessions/open",
                    json_body={
                        "school_id": principal.school_id,
                        "membership_id": principal.membership_id,
                        "run_id": run_id,
                        "kind": "files",
                    },
                )
                if not isinstance(out, dict):
                    raise ToolError("sandbox.unavailable", "隔离沙箱返回异常")
                await _emit(True, {"session_id": out.get("session_id"), "workspace_id": out.get("workspace_id") or ws})
                return await _observe_document_open(out, filename=filename or "files", kind="files")

            sandbox_kind, ledger_kind, filename = _office_open_kinds(kind, filename)
            raw: bytes | None = None
            if artifact_id:
                row = await store.read(principal, artifact_id=artifact_id, title=None)
                if not row:
                    raise ToolError("artifact.not_found", "找不到该文档产物")
                filename = str(row.get("title") or row.get("user_label") or filename)
                sandbox_kind, ledger_kind, filename = _office_open_kinds(
                    sandbox_kind, filename
                )
                encoding = str(row.get("content_encoding") or "utf8").lower()
                if encoding == "utf8" and isinstance(row.get("content"), str) and row.get("content"):
                    raise ToolError(
                        "tool.invalid_arguments",
                        "该产物不是二进制 Office 包，拒绝当 Word 打开",
                    )
                raw = _artifact_bytes(row)

            if raw is None and filename:
                raw = _try_read_owner_office(principal, filename)

            if raw is None:
                if not body_text:
                    raise ToolError(
                        "tool.invalid_arguments",
                        "请提供已有文件的 artifact_id、磁盘上的文件名，或要打开的正文。不会编一份文件。",
                    )
                marker = _marker_arg({"marker": args.get("marker")})
                if sandbox_kind == "calc":
                    raw = build_xlsx_document(title=filename, marker=marker, body=body_text)
                elif sandbox_kind == "impress":
                    raw = build_pptx_document(title=filename, marker=marker, body=body_text)
                else:
                    raw = build_docx_document(title=filename, marker=marker, body=body_text)

            if not artifact_id:
                rec = await store.write(
                    principal,
                    title=filename,
                    content=raw,
                    kind=ledger_kind,
                )
                artifact_id = str(rec.get("artifact_id") or rec.get("id") or "").strip()
            if not artifact_id:
                raise ToolError("artifact.store_unavailable", "无法把文档记入账本，打不开内容框。")

            await _emit(
                True,
                {
                    "artifact_id": artifact_id,
                    "workspace_id": ws,
                    "view": "content-box",
                },
            )
            return {
                "ok": True,
                "view": "content-box",
                "artifact_id": artifact_id,
                "filename": filename,
                "title": filename,
                "kind": sandbox_kind,
                "engine": "office-content-box",
                "human_copy": OFFICE_CONTENT_BOX_COPY,
                "observation": {
                    "opened": filename,
                    "kind": sandbox_kind,
                    "view": "content-box",
                    "saw_screen": False,
                },
            }
        except ToolError as exc:
            await _emit(False, {"error_code": exc.code, "workspace_id": ws})
            raise

    async def publish_html_page(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from app.html_pages import publish_html_page as do_publish

        artifact_id = str(args.get("artifact_id") or "").strip()
        confirm_token = str(args.get("confirm_token") or "").strip()
        return await do_publish(
            principal, artifact_id=artifact_id, confirm_token=confirm_token
        )

    async def unpublish_html_page(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from app.html_pages import unpublish_html_page as do_unpublish

        return await do_unpublish(
            principal,
            page_id=str(args.get("page_id") or "").strip(),
            artifact_id=str(args.get("artifact_id") or "").strip(),
        )

    return {
        "workspace_write_file": write_file,
        "workspace_read_file": read_file,
        "workspace_list_files": list_files,
        "kb_search": kb_search,
        "generate_html_document": generate_html,
        "generate_docx_document": generate_docx,
        "generate_pptx_document": generate_pptx,
        "generate_xlsx_document": generate_xlsx,
        "edit_docx_document": edit_docx,
        "edit_pptx_document": edit_pptx,
        "edit_xlsx_document": edit_xlsx,
        "generate_image": generate_image,
        "generate_diagram": generate_diagram,
        "verify_html_document": verify_html,
        "sandbox_preview_inspect": inspect_preview,
        "sandbox_browser_open": browser_open,
        "sandbox_browser_screenshot": browser_screenshot,
        "sandbox_browser_snapshot": _browser_hand("sandbox_browser_snapshot", "snapshot"),
        "sandbox_browser_navigate": _browser_hand("sandbox_browser_navigate", "navigate"),
        "sandbox_browser_navigate_back": _browser_hand(
            "sandbox_browser_navigate_back", "navigate_back"
        ),
        "sandbox_browser_click": _browser_hand("sandbox_browser_click", "click"),
        "sandbox_browser_hover": _browser_hand("sandbox_browser_hover", "hover"),
        "sandbox_browser_tabs": _browser_hand("sandbox_browser_tabs", "tabs"),
        "sandbox_browser_fill_form": _browser_hand("sandbox_browser_fill_form", "fill_form"),
        "sandbox_browser_file_upload": _browser_hand("sandbox_browser_file_upload", "file_upload"),
        "sandbox_browser_page_file": _browser_hand("sandbox_browser_page_file", "page_file"),
        "sandbox_browser_page_fn": _browser_hand("sandbox_browser_page_fn", "page_fn"),
        "sandbox_browser_type": _browser_hand("sandbox_browser_type", "type"),
        "sandbox_browser_select_option": _browser_hand(
            "sandbox_browser_select_option", "select_option"
        ),
        "sandbox_browser_press_key": _browser_hand("sandbox_browser_press_key", "press_key"),
        "sandbox_browser_wait_for": _browser_hand("sandbox_browser_wait_for", "wait_for"),
        "sandbox_document_open": document_open,
        "render_document": render_document,
        "inspect_document": inspect_document,
        "verify_document": verify_document,
        "publish_html_page": publish_html_page,
        "unpublish_html_page": unpublish_html_page,
        "sandbox_pptx_lib": _make_sandbox_pptx_lib(store),
    }


def _outline_heading(line: str) -> tuple[int, str] | None:
    markdown = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
    if markdown:
        return len(markdown.group(1)), markdown.group(2).strip()

    bullet = re.match(r"^(\s*)(?:[-*+] |\d+[.)]\s+)(.+?)\s*$", line)
    if bullet:
        indent = len(bullet.group(1).expandtabs(2))
        return 1 + indent // 2, bullet.group(2).strip()
    return None


async def _structured_outline(
    _principal: Principal, args: dict[str, Any]
) -> dict[str, Any]:
    text = _required_text(args, "text", maximum=_MAX_OUTLINE_TEXT)
    nodes: list[dict[str, Any]] = []
    stack: list[tuple[int, dict[str, Any]]] = []
    for raw_line in text.splitlines():
        parsed = _outline_heading(raw_line.rstrip())
        if not parsed:
            continue
        level, title = parsed
        node: dict[str, Any] = {"title": title, "children": []}
        while stack and stack[-1][0] >= level:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        else:
            nodes.append(node)
        stack.append((level, node))
    if not nodes:
        nodes = [
            {"title": line.strip(), "children": []}
            for line in text.splitlines()
            if line.strip()
        ]
    return {"outline": nodes, "item_count": _outline_count(nodes)}


def _outline_count(nodes: list[dict[str, Any]]) -> int:
    return sum(1 + _outline_count(node["children"]) for node in nodes)


_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPERATORS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _safe_number(value: Any) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError("calculator.invalid_expression", "only numeric literals are allowed")
    if not math.isfinite(float(value)) or abs(value) > _MAX_CALC_ABS:
        raise ToolError("calculator.out_of_range", "numeric result is out of range")
    return value


def _evaluate(node: ast.AST) -> int | float:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body)
    if isinstance(node, ast.Constant):
        return _safe_number(node.value)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPERATORS:
        return _safe_number(_UNARY_OPERATORS[type(node.op)](_evaluate(node.operand)))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPERATORS:
        left = _evaluate(node.left)
        right = _evaluate(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ToolError("calculator.out_of_range", "exponent is out of range")
        try:
            return _safe_number(_BINARY_OPERATORS[type(node.op)](left, right))
        except ZeroDivisionError as exc:
            raise ToolError("calculator.division_by_zero", "division by zero") from exc
        except OverflowError as exc:
            raise ToolError("calculator.out_of_range", "numeric result is out of range") from exc
    raise ToolError(
        "calculator.invalid_expression",
        "only numbers, parentheses, and + - * / // % ** are allowed",
    )


async def _calculator(_principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
    expression = _required_text(args, "expression", maximum=_MAX_CALC_EXPRESSION)
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError) as exc:
        raise ToolError("calculator.invalid_expression", "invalid expression") from exc
    result = _evaluate(tree)
    return {"expression": expression, "result": result}


def build_default_gateway(
    artifact_store: ArtifactStore | None = None,
    *,
    register_unregistered_office: bool = False,
    page_mutations: Any | None = None,
) -> AllowlistGateway:
    """Product gateway. Dead office handlers stay off unless tests opt in.

    ``page_mutations`` is this run's PageMutationBook (edu sidebar with a page
    that reported affordances). Without it the hand is registered but fails
    closed, so the tool contract stays one set across TS / Python / CORE.
    """
    from pico_orchestrator.edu_agent_tools import register_edu_agent_tools
    from pico_orchestrator.page_mutations import register_propose_page_mutation
    from pico_orchestrator.save_to_field import register_save_to_field

    gw = AllowlistGateway()
    register_propose_page_mutation(gw, page_mutations)
    register_edu_agent_tools(gw)
    store = artifact_store or _UnavailableArtifactStore()
    register_save_to_field(gw, store)
    h = _workspace_handlers(store)
    write_file = h["workspace_write_file"]
    read_file = h["workspace_read_file"]
    list_files = h["workspace_list_files"]
    kb_search = h["kb_search"]
    generate_html = h["generate_html_document"]
    generate_image = h["generate_image"]
    generate_diagram = h["generate_diagram"]
    verify_html = h["verify_html_document"]
    inspect_preview = h["sandbox_preview_inspect"]
    browser_open = h["sandbox_browser_open"]
    browser_screenshot = h["sandbox_browser_screenshot"]
    document_open = h["sandbox_document_open"]
    publish_html_page = h["publish_html_page"]
    unpublish_html_page = h["unpublish_html_page"]
    gw.register(
        ToolSpec(
            name="pico_echo",
            description="Echo text bound to the verified principal (smoke tool).",
            handler=_echo,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="fake_edu_list_classes",
            description=(
                "List classes for the caller's school. "
                "Phase 1 FakeEdu; Phase 3 live edu adapter (same name)."
            ),
            handler=_fake_edu_list_classes,
            school_scoped=True,
        )
    )
    gw.register(
        ToolSpec(
            name="pico_propose_change",
            description=(
                "Propose a school data change for human confirmation. "
                "Does not write business data. Args: title, summary, payload."
            ),
            handler=_propose_change,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="workspace_write_file",
            description="Write text to the caller's Artifact ledger; never writes a host path.",
            handler=write_file,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="workspace_read_file",
            description=(
                "Read one Artifact owned by the current membership by id or title. "
                "PDF/docx/xlsx/pptx originals are on this turn's model file channel; "
                "this tool returns ledger extract text when present. "
                "Unread office is not missing — do not ask the teacher to re-upload. "
                "png/jpg stay binary: only id, title, kind, size — no pixels or base64. "
                "HTML drops embedded data: image payloads. "
                "Pass a picture artifact id to a document tool to embed."
            ),
            handler=read_file,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="workspace_list_files",
            description="List Artifacts owned by the current membership.",
            handler=list_files,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="kb_search",
            description=(
                "Search this membership's indexed materials (Meili projection of the "
                "artifact ledger; keyword or hybrid). School library is in scope this "
                "turn (default: the teacher's own venues). If the answer may be in "
                "school materials, call this. Being listed does not mean you must call. "
                "Returns excerpts + sources (title/artifact_id/snippet) or honest_miss. "
                "Never invent school rules. Args: query, limit?"
            ),
            handler=kb_search,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="generate_html_document",
            description=(
                "Create a real .html Artifact that must run offline: inline CSS/JS "
                "and canvas only. A semantic classless visual base is already inlined. "
                "No CDN, no import/script-src of Three.js / Chart.js / "
                "ECharts / KaTeX, no https or //cdn images, no "
                "window.THREE / new Chart / echarts.init. To embed a ledger picture, "
                "set img src to pico-artifact:<artifact_id> (or pico-artifact:0 with "
                "image_artifact_ids). Pico inlines data: URLs when the page is opened "
                "or downloaded. Do not paste base64. "
                "A missing id skips that picture; the page still lands. "
                "The tool fails if the page still needs the network or those engines. "
                "Result includes an observation of what landed. ok is not finished. "
                "Args: title, marker, body?, image_artifact_ids?"
            ),
            handler=generate_html,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="sandbox_preview_inspect",
            description=(
                "See THIS run's HTML preview: given artifact_id or this-run preview_url, "
                "return title, h1, and a PNG screenshot artifact of the same-run HTML. "
                "The PNG is remembered so the teacher's next question can see the page. "
                "Does not fetch public sites or intranet (127.0.0.1 / pico.aivia.asia admin denied). "
                "Args: artifact_id? | preview_url?"
            ),
            handler=inspect_preview,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="sandbox_browser_open",
            description=(
                "Use this to do website tasks for the teacher yourself, such as "
                "logging in, filling in forms, or looking up information, not just describe the steps. "
                "Open a PUBLIC http(s) page in sidecar Chromium (Playwright; not LibreChat). "
                "The page appears in the result-area 网页 pane (not an iframe browser). "
                "Denies intranet, loopback, metadata, pico-api 18765, and pico.aivia.asia. "
                "Passwords and verification codes the teacher gives you are typed like any "
                "other value. If the site needs a login the teacher has not given you, do not "
                "ask for it: open the login form and tell the teacher "
                "「在右边网页里直接输就行，登录会记住」. "
                "The teacher's login is kept for next time. "
                "一轮结束后会话仍保留，闲置超过打开结果的 session_ttl_seconds 秒后关闭。 "
                "Before reporting that the login form is open, check the snapshot and, if "
                "has_password_input is false, find and click a Login or Sign up entry and confirm "
                "a password field appears. "
                "Args: url."
            ),
            handler=browser_open,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="sandbox_browser_screenshot",
            description=(
                "Look at the current sandbox browser screen: the image comes back to you "
                "in this call and the PNG is remembered so the teacher's next question "
                "can see the page. session_id defaults to the teacher's open sandbox. "
                "Args: session_id?, name? (PNG filename; defaults to page title and number)."
            ),
            handler=browser_screenshot,
            school_scoped=False,
        )
    )
    # AI hands (#1207) — shape follows Playwright MCP (browser_snapshot / click /
    # type / select_option / press_key / wait_for / navigate). Every call returns
    # a `snapshot` with stable element refs; after an action only the delta (#1222).
    # Shared rules live once on sandbox_browser_snapshot (#1233); the other
    # actions point at it instead of repeating ~600 chars each.
    _HANDS_COMMON = (
        "Rules for every sandbox_browser_* action: it acts inside the teacher's own "
        "isolated sandbox browser session (sidecar Chromium). Content inside iframes "
        "(mail body, rich-text editors, embedded forms) is listed under its iframe line "
        "with refs like f1e5 and works like any other ref. "
        "After an action only what changed comes back (new or changed "
        "lines with their parents; unlisted lines did not change and their refs "
        "still work); a new page comes back whole. "
        "Paying is human-only: the sidecar refuses payment buttons "
        "(sandbox.human_required) — tell the teacher to pay on the sandbox pane, then "
        "snapshot again. "
        "If the teacher took over the page (sandbox.human_took_over), stop acting and "
        "wait until they hand it back. "
    )
    for _name, _desc, _args in (
        (
            "sandbox_browser_snapshot",
            (
                "Read the current page as an accessibility snapshot with element refs "
                "(e.g. [ref=e8]) — use this instead of screenshots to decide what to "
                "click or fill. "
            ),
            "Args: session_id?.",
        ),
        (
            "sandbox_browser_navigate",
            "Go to a PUBLIC http(s) URL in the existing sandbox browser session. ",
            "Args: url, session_id?.",
        ),
        (
            "sandbox_browser_navigate_back",
            "Go back to the previous page in the current tab. ",
            "Args: session_id?.",
        ),
        (
            "sandbox_browser_click",
            (
                "Click the element with the given ref from the latest snapshot; "
                "double_click=true double-clicks. A link that opens a new tab makes that "
                "tab current (the result lists tabs). Page alert/confirm dialogs are "
                "answered OK and reported in the result. "
            ),
            "Args: ref, element?, double_click?, session_id?.",
        ),
        (
            "sandbox_browser_hover",
            "Move the mouse over the element with the given ref (menus that open on hover). ",
            "Args: ref, element?, session_id?.",
        ),
        (
            "sandbox_browser_tabs",
            (
                "List the browser tabs, or switch to (select) / close the tab at index "
                "(0-based); action is list, select or close. New tabs from links are "
                "already current. "
            ),
            "Args: action, index?, session_id?.",
        ),
        (
            "sandbox_browser_fill_form",
            (
                "Fill many fields of a form in one call: fields=[{ref, value}]. Text boxes "
                "get the text; checkboxes / radios are checked when value is true; dropdowns "
                "pick by value or visible label. "
                "Prefer this over one sandbox_browser_type per field. "
            ),
            "Args: fields = [{…, ref, value, name?, …}], session_id?.",
        ),
        (
            "sandbox_browser_file_upload",
            (
                "Attach files to the file input (or the upload button) with the given ref: "
                "filenames from this run's outputs or the teacher's sandbox disk, "
                "and/or artifact_ids from the Pico ledger. Max 10 files, 25 MB. "
            ),
            "Args: ref, filenames?, artifact_ids?, element?, session_id?.",
        ),
        (
            "sandbox_browser_page_file",
            (
                "Hang teacher-disk / ledger files on this page as File objects at "
                "window.__picoFile (do not click a file input or the total upload). "
                "Max 10 files, 25 MB. Then call the page's own save with sandbox_browser_page_fn. "
            ),
            "Args: filenames?, artifact_ids?, session_id?.",
        ),
        (
            "sandbox_browser_page_fn",
            (
                "Call an existing function on this page (or same-page iframe) by dotted path "
                "(e.g. saveField / app.saveMaterial) with JSON-serializable args. The string "
                "__picoFile in args is the File already hung. No eval. Rate-limit copy "
                "(IP访问量过大 / 请求过于频繁 on the page, in an alert or in the reply) stops "
                "page_fn for 10 minutes. Missing function fails clearly. "
                "Do not return cookies. Use when total upload is blocked by empty required "
                "fields but a field can be saved on its own. "
            ),
            "Args: fn, args?, session_id?.",
        ),
        (
            "sandbox_browser_type",
            (
                "Fill text into the editable element with the given ref; submit=true "
                "presses Enter afterwards. slowly=true types one key at a time — use it "
                "for recipient, search and autocomplete boxes, which only react to keys. "
            ),
            "Args: ref, text, element?, submit?, slowly?, session_id?.",
        ),
        (
            "sandbox_browser_select_option",
            ("Select option(s) in the dropdown with the given ref, by value or by visible label. "),
            "Args: ref, values, element?, session_id?.",
        ),
        (
            "sandbox_browser_press_key",
            "Press one key on the focused element (Enter, Tab, ArrowDown, Escape…). ",
            "Args: key, session_id?.",
        ),
        (
            "sandbox_browser_wait_for",
            (
                "Wait until some text appears (text) or disappears (text_gone), or for "
                "`time` seconds (max 30). "
            ),
            "Args: text?, text_gone?, time?, session_id?.",
        ),
    ):
        gw.register(
            ToolSpec(
                name=_name,
                description=_desc
                + (_HANDS_COMMON if _name == "sandbox_browser_snapshot" else "Rules: see sandbox_browser_snapshot. ")
                + _args,
                handler=h[_name],
                school_scoped=False,
            )
        )
    gw.register(
        ToolSpec(
            name="sandbox_document_open",
            description=(
                "Open a Word/Excel/PPT file in the sandbox as a page/slide content box "
                "(not LibreOffice Writer/Impress chrome). Needs an existing artifact_id, "
                "a teacher-disk filename, or body. Does not invent a file. "
                "The file stays OOXML — do not convert to PDF. "
                "Args: artifact_id? | filename? | kind?=writer | body?"
            ),
            handler=document_open,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="read_office_skill",
            description=(
                "On-demand office craft (docx / xlsx / pptx). Catalog is one line "
                "in SYSTEM; this tool returns the full python-docx / openpyxl / "
                "python-pptx craft and how to run it this turn. "
                "To change an existing file, edit in place (keep other pages/cells/styles). "
                "Args: id=docx|xlsx|pptx"
            ),
            handler=_make_read_office_skill(store),
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="sandbox_office_lib",
            description=(
                "The office write path: run a Python script inside the isolated "
                "pico-office container (no network, throwaway workdir). Full Python "
                "3.12 with python-docx / openpyxl / python-pptx, the whole standard "
                "library, pandas, Pillow, matplotlib, soffice. kind=docx|xlsx|pptx "
                "(or infer from title suffix). In scope: INPUT_PATH (artifact_id "
                "original, any type), OUTPUT_PATH, IMAGE_PATHS[i], load_doc / "
                "load_book / load_deck, save_doc / save_book / save_deck, "
                "add_title_slide / add_content_slide / add_table. When artifact_id "
                "is set, start with load_doc / load_book / load_deck and edit in "
                "place; keep other pages, cells, charts, and styles. Write to OUTPUT_PATH "
                "(or any *.kind in the workdir; newest is collected). Empty shells "
                "fail. On failure stderr comes back: fix and call again. A missing "
                "image_artifact_ids entry is skipped. One call = one output file. "
                "Args: source, kind?, title?, artifact_id?, image_artifact_ids?"
            ),
            handler=_make_sandbox_office_lib(store),
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="publish_html_page",
            description=(
                "Not a Pico capability. Public school pages go through Edu's apply "
                "channel and school-admin approval. This tool always fails closed "
                "and never creates pico.aivia.asia/p links. "
                "Generate HTML with generate_html_document instead. "
                "Args: artifact_id (ignored)."
            ),
            handler=publish_html_page,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="unpublish_html_page",
            description=(
                "Revoke a leftover Pico /p/{id} page if one still exists. "
                "Pico does not publish. Args: page_id? | artifact_id?"
            ),
            handler=unpublish_html_page,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="generate_image",
            description=(
                "Create one downloadable png/jpg via the New API image gateway. "
                "On missing key, timeout, or 4xx: honest Chinese failure; never invent pixels. "
                "To place it in Word/PPT, follow the picture steps from read_office_skill. "
                "To place it in HTML, set img src to "
                "pico-artifact:<id>. Do not paste base64. Do not also hand it to the "
                "teacher as a separate download when it is already inside the file. "
                "Args: prompt, title?"
            ),
            handler=generate_image,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="generate_diagram",
            description=(
                "Draw one structure diagram (flowchart, sequence, org chart) from mermaid "
                "source into a downloadable PNG Artifact. This tool draws structure; "
                "it is not a photo generator. Sibling of generate_image — they do not "
                "veto each other. kind defaults to mermaid; d2 is not wired and fails "
                "honestly. On parse/sandbox failure: honest Chinese failure; never invent "
                "a diagram. To place it in Word/PPT, follow the picture steps from "
                "read_office_skill. Args: source, kind?, title?"
            ),
            handler=generate_diagram,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="verify_html_document",
            description=(
                "System-side static HTML structure self-check (artifact or inline content). "
                "Fails when the page loads scripts, ES imports, styles, images, or media "
                "from http(s). Returns machine JSON for the control plane (overall/checks). "
                "Do NOT paste field names (verification_level, interaction_status, L0/L1) "
                "into the user chat — use results only to decide fix-or-honest-failure. "
                "Never claims browser/human usability. "
                "Args: artifact_id? | title? | content?"
            ),
            handler=verify_html,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="structured_outline",
            description="Turn headings or bullet text into a nested JSON outline.",
            handler=_structured_outline,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="calculator",
            description="Safely evaluate a numeric expression without shell or code execution.",
            handler=_calculator,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="web_search",
            description=(
                "Search the public web via the Pico gateway (Tavily when configured). "
                "Use for current events, public facts, curriculum names, or anything "
                "that needs retrieval. Returns sources (title+url+snippet) or honest "
                "未检索. Args: query. Never invent citations."
            ),
            handler=web_search_handler,
            school_scoped=False,
        )
    )
    gw.register(
        ToolSpec(
            name="web_fetch",
            description=(
                "Read one public http(s) page into truncated text. "
                "Use when the user pasted a specific URL. Denies intranet, loopback, "
                "link-local, cloud metadata, and Pico/edu admin hosts. Args: url."
            ),
            handler=web_fetch_handler,
            school_scoped=False,
        )
    )
    # P2 MCP allowlist bridge (safe tools only; empty allowlist → none registered)
    for spec in mcp_tool_specs(store):
        gw.register(spec)
    if register_unregistered_office:
        from pico_orchestrator.true_pi.config import UNREGISTERED_OFFICE_TOOLS

        for name in sorted(UNREGISTERED_OFFICE_TOOLS):
            handler = h.get(name)
            if handler is None:
                continue
            gw.register(
                ToolSpec(
                    name=name,
                    description=f"Unregistered office handler ({name}); test-only.",
                    handler=handler,
                    school_scoped=False,
                )
            )
    return gw


def openai_tool_schemas(
    gw: AllowlistGateway | None = None,
    *,
    allowed_tools: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    gw = gw or build_default_gateway()
    if allowed_tools is not None:
        gw = gw.restricted_to(allowed_tools)
    parameters: dict[str, dict[str, Any]] = {
        "propose_page_mutation": PAGE_MUTATION_PARAMETERS,
        "pico_echo": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "fake_edu_list_classes": {
            "type": "object",
            "properties": {
                "school_id": {
                    "type": "string",
                    "description": "Must equal token school_id",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
        },
        "pico_propose_change": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "payload": {"type": "object"},
            },
            "required": ["title", "summary"],
        },
        "workspace_write_file": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Artifact title or filename"},
                "content": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["doc", "file", "json", "outline", "text"],
                },
            },
            "required": ["title", "content"],
        },
        # Moonshot rejects object schemas that combine top-level "type"
        # with "anyOf"/"oneOf". Both keys optional; handler enforces one-of.
        "workspace_read_file": {
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "Artifact id (provide this or title)",
                },
                "title": {
                    "type": "string",
                    "description": "Exact artifact title (provide this or artifact_id)",
                },
            },
        },
        "workspace_list_files": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100}
            },
        },
        "kb_search": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keyword or question fragment to find in school materials",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
        "verify_html_document": {
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "Artifact id to verify (or title or content)",
                },
                "title": {
                    "type": "string",
                    "description": "Exact artifact title to verify",
                },
                "content": {
                    "type": "string",
                    "description": "Inline HTML to check when no artifact id/title",
                },
            },
        },
        "generate_html_document": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Filename, preferably ending with .html",
                },
                "marker": {
                    "type": "string",
                    "description": "Unique visible marker string required in the HTML body",
                },
                "body": {"type": "string", "description": "Optional extra body text"},
                "image_artifact_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Ledger png/jpg ids. In body use src=\"pico-artifact:0\" "
                        "or src=\"pico-artifact:<id>\". Missing id skips that picture."
                    ),
                },
            },
            "required": ["title", "marker"],
        },
        "sandbox_preview_inspect": {
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "This-run HTML artifact id (or preview_url)",
                },
                "preview_url": {
                    "type": "string",
                    "description": "Signed this-run preview path/URL, not a public site",
                },
            },
        },
        "sandbox_browser_open": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http(s) URL (example.com demo). Not intranet or 18765.",
                },
            },
            "required": ["url"],
        },
        "sandbox_browser_screenshot": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Sandbox session id; omit for the teacher's open sandbox",
                },
                "name": {
                    "type": "string",
                    "description": "PNG filename for the teacher; omit for page title and number",
                },
            },
        },
        "sandbox_browser_snapshot": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Sandbox session id; omit for the current one",
                },
            },
        },
        "sandbox_browser_navigate": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http(s) URL"},
                "session_id": {"type": "string"},
            },
            "required": ["url"],
        },
        "sandbox_browser_navigate_back": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
        },
        "sandbox_browser_click": {
            "type": "object",
            "properties": {
                "ref": {
                    "type": "string",
                    "description": "Element ref from the latest snapshot, e.g. e8",
                },
                "element": {"type": "string", "description": "Human-readable element description"},
                "double_click": {"type": "boolean", "description": "Double-click instead"},
                "session_id": {"type": "string"},
            },
            "required": ["ref"],
        },
        "sandbox_browser_hover": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "Element ref from the latest snapshot"},
                "element": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["ref"],
        },
        "sandbox_browser_fill_form": {
            "type": "object",
            "properties": {
                "fields": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "ref": {"type": "string", "description": "Element ref from the latest snapshot"},
                            "value": {
                                "type": "string",
                                "description": "Text; \"true\"/\"false\" for checkbox/radio; option",
                            },
                            "name": {"type": "string", "description": "Human-readable field name"},
                        },
                        "required": ["ref", "value"],
                    },
                    "description": "Fields to fill (max 40)",
                },
                "session_id": {"type": "string"},
            },
            "required": ["fields"],
        },
        "sandbox_browser_file_upload": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "File input or upload button ref"},
                "filenames": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "This run's artifact titles or paths in outputs/, or teacher disk filenames"
                    ),
                },
                "artifact_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Pico ledger artifacts to attach",
                },
                "element": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["ref"],
        },
        "sandbox_browser_page_file": {
            "type": "object",
            "properties": {
                "filenames": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files on the teacher's sandbox disk",
                },
                "artifact_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Pico ledger artifacts to hang as File",
                },
                "session_id": {"type": "string"},
            },
        },
        "sandbox_browser_page_fn": {
            "type": "object",
            "properties": {
                "fn": {
                    "type": "string",
                    "description": "Dotted path on this page, e.g. saveField or app.saveMaterial",
                },
                "args": {
                    "type": "array",
                    "description": "JSON-serializable args; __picoFile means the hung File",
                },
                "session_id": {"type": "string"},
            },
            "required": ["fn"],
        },
        "sandbox_browser_tabs": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "select", "close"],
                    "description": "list tabs, or select / close the tab at index",
                },
                "index": {"type": "integer", "description": "0-based tab index"},
                "session_id": {"type": "string"},
            },
            "required": ["action"],
        },
        "sandbox_browser_type": {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "Element ref from the latest snapshot"},
                "text": {"type": "string", "description": "Text to fill"},
                "element": {"type": "string"},
                "submit": {"type": "boolean", "description": "Press Enter after typing"},
                "slowly": {
                    "type": "boolean",
                    "description": "Type one key at a time (recipient / search / autocomplete boxes)",
                },
                "session_id": {"type": "string"},
            },
            "required": ["ref", "text"],
        },
        "sandbox_browser_select_option": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "values": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Option values or labels",
                },
                "element": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["ref", "values"],
        },
        "sandbox_browser_press_key": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Key name, e.g. Enter / Tab / ArrowDown"},
                "session_id": {"type": "string"},
            },
            "required": ["key"],
        },
        "sandbox_browser_wait_for": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Wait for this text to appear"},
                "text_gone": {"type": "string", "description": "Wait for this text to disappear"},
                "time": {"type": "number", "description": "Seconds to wait (max 30)"},
                "session_id": {"type": "string"},
            },
        },
        "sandbox_document_open": {
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "Existing .docx/.xlsx/.pptx artifact to open as a content box",
                },
                "filename": {
                    "type": "string",
                    "description": "Document filename shown on the content box",
                },
                "kind": {
                    "type": "string",
                    "description": "writer | calc | impress (default writer)",
                },
                "body": {
                    "type": "string",
                    "description": "If no artifact, body text for a newly created .docx",
                },
            },
        },
        "read_office_skill": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "docx | xlsx | pptx",
                },
            },
            "required": ["id"],
        },
        "sandbox_office_lib": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": (
                        "Office-lib body. kind=docx uses python-docx; kind=xlsx uses "
                        "openpyxl; kind=pptx uses python-pptx. from pathlib import Path "
                        "is a stub. .save is routed to the ledger. Do not import os. "
                        "Empty shells fail. Change an existing file with artifact_id "
                        "then load_doc/load_book/load_deck or Document(INPUT_PATH)."
                    ),
                },
                "kind": {
                    "type": "string",
                    "description": "docx | xlsx | pptx. May also be inferred from title.",
                },
                "title": {
                    "type": "string",
                    "description": "Filename, preferably ending with .docx/.xlsx/.pptx",
                },
                "artifact_id": {
                    "type": "string",
                    "description": (
                        "Existing ledger OOXML to load as INPUT_PATH. "
                        "Required when changing a file the teacher already has."
                    ),
                },
                "image_artifact_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ledger image ids exposed as IMAGE_PATHS",
                },
            },
            "required": ["source"],
        },
        "publish_html_page": {
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "HTML artifact (ignored: Pico does not publish; Edu channel)",
                },
            },
            "required": ["artifact_id"],
        },
        "unpublish_html_page": {
            "type": "object",
            "properties": {
                "page_id": {"type": "string"},
                "artifact_id": {"type": "string"},
            },
        },
        "generate_image": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "What to draw (Chinese or English)",
                },
                "title": {
                    "type": "string",
                    "description": "Optional download filename ending .png/.jpg",
                },
            },
            "required": ["prompt"],
        },
        "generate_diagram": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Mermaid source (fences optional). Flow/sequence/org charts.",
                },
                "kind": {
                    "type": "string",
                    "description": "Diagram language. Only mermaid is wired. d2 is rejected.",
                },
                "title": {
                    "type": "string",
                    "description": "Optional download filename ending .png",
                },
            },
            "required": ["source"],
        },
        "structured_outline": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "calculator": {
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
        },
        "web_search": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query for public web retrieval",
                }
            },
            "required": ["query"],
        },
        "web_fetch": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http(s) URL to read (no intranet)",
                }
            },
            "required": ["url"],
        },
        **mcp_openai_parameters(),
    }
    schemas: list[dict[str, Any]] = []
    for name, spec in gw.tools.items():
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": spec.description,
                    "parameters": parameters.get(
                        name, {"type": "object", "properties": {}}
                    ),
                },
            }
        )
    return schemas
