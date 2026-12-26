"""OpenAI-compatible /v1/chat/completions for LibreChat and API clients."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Annotated, Any

from anyio import CancelScope
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from openai import APIStatusError, OpenAIError
from pico_orchestrator import upstream
from pico_orchestrator.edu_sidebar import (
    SIDEBAR_PROPOSE_HINT,
    is_json_only_propose,
    shape_web_hits,
    sidebar_box,
)
from pico_orchestrator.gateway import ToolError as ChannelToolError
from pico_orchestrator.grading_models import enter_grading
from pico_orchestrator.provider import (
    STUDENT_MODEL,
    ChannelClosed,
    UpstreamTimeout,
    direct_error,
    personal_provider_scope,
    student_completion,
    student_provider,
)
from pico_orchestrator.run_types import RunResult
from pico_orchestrator.sse_keepalive import (
    SSE_COMMENT_KEEPALIVE,
    SSE_IDLE_POLL_SECONDS,
    SSE_KEEPALIVE_SECONDS,
    SSE_STREAM_HEADERS,
    iter_with_idle_ticks,
)
from pico_orchestrator.true_pi.events import EMPTY_RESPONSE_ERROR
from pico_orchestrator.usage_hook import entry_of, use_entry_of
from pico_orchestrator.usage_parse import parse_usage_blob, usage_extra_bits
from pico_orchestrator.user_errors import (
    FAIL_CODES,
    OWNER_MODEL,
    enrich_fail_payload,
    is_wall_timeout_code,
    user_message_for_error,
)
from pydantic import BaseModel
from starlette.types import Send

from app import json_only_replay
from app.auth import (
    EXAM_GRADING_SCOPE,
    LEGACY_PROXY_MEMBERSHIP_ID,
    STUDENT_SCOPE,
    Principal,
    decode_token,
    enforce_feature,
    enforce_scope,
    payer_for,
    prompt_membership_conflicts_header,
    require_billed_identity,
    scope_proxy_principal,
)
from app.channel_rates import require_rate
from app.db import RunRow, TaskRow, append_event, new_id, session_factory
from app.delivery_gate import mark_turn_writers
from app.settings import Settings, get_settings

router = APIRouter(tags=["openai-compat"])
logger = logging.getLogger(__name__)


class ChatMessage(BaseModel):
    role: str
    content: str | list[Any] | None = ""
    # LibreChat AgentClient may put vision parts on the message instead of
    # (or as well as) content[]. Extra fields were previously dropped.
    image_urls: list[Any] | None = None
    files: list[Any] | None = None
    attachments: list[Any] | None = None


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    user: str | None = None  # LibreChat may pass conversation id
    metadata: dict[str, Any] | None = None
    pico_plan: bool = False
    tools: list[Any] | None = None
    allowed_tools: list[str] | None = None
    # OpenAI-standard per-request knob (#1183). "none" selects explicit off on
    # Pi and the existing direct off policy; a named level turns it on;
    # absent = the lane decides (LAW #865).
    reasoning_effort: str | None = None


EDU_SIDEBAR_MARK = "附属，不是用户要求"


def _part_filename(part: dict[str, Any]) -> str:
    nested = part.get("file") if isinstance(part.get("file"), dict) else {}
    return str(
        part.get("filename") or nested.get("filename") or part.get("name") or ""
    ).strip()[:180]


def _content_text(content: str | list[Any] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # Keep text. File / input_file parts were dropped (LibreChat native PDF
    # encode); harvest filenames so the model sees the attachment arrived.
    # Image parts stay via last_user_images → RunCaps.images.
    parts: list[str] = []
    for p in content:
        if isinstance(p, str):
            parts.append(p)
            continue
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            parts.append(str(p.get("text") or ""))
            continue
        name = _part_filename(p)
        if name:
            parts.append(name)
    return "\n".join(parts)


def _content_text_only(content: str | list[Any] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for p in content:
        if isinstance(p, str):
            parts.append(p)
        elif isinstance(p, dict) and p.get("type") == "text":
            parts.append(str(p.get("text") or ""))
    return "\n".join(parts)


def _message_file_names(message: ChatMessage) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    if isinstance(message.content, list):
        for p in message.content:
            if not isinstance(p, dict) or p.get("type") == "text":
                continue
            name = _part_filename(p)
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    for blob in (message.files, message.attachments):
        if not isinstance(blob, list):
            continue
        for part in blob:
            if not isinstance(part, dict):
                continue
            name = _part_filename(part)
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return tuple(names)


def _sibling_file_names(message: ChatMessage) -> str:
    names: list[str] = []
    seen: set[str] = set()
    for blob in (message.files, message.attachments):
        if not isinstance(blob, list):
            continue
        for part in blob:
            if not isinstance(part, dict):
                continue
            name = _part_filename(part)
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return "\n".join(names)


def _client_system_from_messages(messages: list[ChatMessage] | None) -> str:
    for msg in messages or []:
        if getattr(msg, "role", None) == "system":
            return _content_text(getattr(msg, "content", "")).strip()
    return ""


def _is_edu_sidebar_system(text: str | None) -> bool:
    return EDU_SIDEBAR_MARK in str(text or "")


def _sidebar_chat_only(*, edu_sidebar: bool, json_only: bool) -> bool:
    """Edu sidebar is Cherry-style chat: never force_agent, never land artifacts."""
    return bool(json_only or edu_sidebar)


def _use_direct_model(
    model: str, *, chat_only: bool, edu_sidebar: bool, json_only: bool
) -> bool:
    """Direct (toolless) chat vs Pi run.

    A sidebar turn that is not a json_only propose always runs on Pi with the
    workbench hands, whatever model id edu sends — same hands is not a side
    effect of the SKU string (#905).
    """
    if chat_only:
        return True
    if edu_sidebar and not json_only:
        return False
    low = str(model or "")
    return low not in {"pico-agent", "pico"} and not low.startswith("pico-")


def _workbench_tool_step_line(tool: str) -> str:
    """One human step for workbench tools. Empty only when the tool name is empty."""
    from pico_orchestrator.workbench_progress import workbench_tool_step_line

    return workbench_tool_step_line(tool)


def _normalize_allowed_tools(raw: list[Any] | None) -> list[str] | None:
    if raw is None:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        name = ""
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            fn = item.get("function") if isinstance(item.get("function"), dict) else {}
            name = str(item.get("name") or fn.get("name") or "").strip()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _resolve_allowed_tools(
    skill_snapshot: dict[str, Any] | None,
    request_tools: list[str] | None,
) -> list[str] | None:
    """Request list is a ceiling. Empty intersection falls back to the request list."""
    skill_tools: list[str] | None = None
    if skill_snapshot and skill_snapshot.get("tools"):
        skill_tools = [str(t) for t in skill_snapshot.get("tools") or [] if t]
    if request_tools is None:
        return skill_tools
    if not skill_tools:
        return request_tools
    inter = [t for t in skill_tools if t in set(request_tools)]
    return inter or request_tools


def _turn_has_tools(
    *,
    use_direct: bool,
    skill_snapshot: dict[str, Any] | None,
    request_tools: list[str] | None,
    membership_id: str | None = None,
) -> bool:
    """Direct chat writes nothing; a Pi turn can if it has a writer tool or the box (#1334)."""
    if use_direct:
        return False
    from pico_orchestrator.capability_loading import resolve_visible_tools

    from app.delivery_gate import turn_writers

    return turn_writers(
        resolve_visible_tools(_resolve_allowed_tools(skill_snapshot, request_tools)),
        membership_id=membership_id,
    )


def _model_preference_from_prompt(
    prompt: str, *, trial_models: frozenset[str] = frozenset()
) -> str | None:
    """Resolve the workbench model preference from a strict allowlist."""
    import re

    match = re.search(r"【模型偏好：([^】]+)】", prompt or "")
    if not match:
        return None
    requested = match.group(1).strip()
    aliases = {
        "pico": "pico-agent",
        "pico agent": "pico-agent",
        "pico fast": "pico-fast",
        "pico 快速": "pico-fast",
        "pico deep": "pico-deep",
        "pico 深度": "pico-deep",
        "kimi-k3": "kimi-k3",
        "deepseek": "deepseek-v4-flash",
        "deepseek-chat": "deepseek-chat",
        "deepseek-reasoner": "deepseek-reasoner",
    }
    normalized = aliases.get(requested.lower(), requested)
    if normalized.lower() == "auto":
        return None

    from pico_orchestrator.provider import KNOWN_DEEPSEEK_MODELS, KNOWN_KIMI_MODELS

    allowed = {
        "pico-agent",
        "pico-fast",
        "pico-deep",
        *KNOWN_DEEPSEEK_MODELS,
        *KNOWN_KIMI_MODELS,
        *trial_models,
    }
    return normalized if normalized in allowed else None


def _dev_proxy_keys(settings: Settings) -> set[str]:
    """Explicit dev/proxy keys only — never KIMI_API_KEY or JWT secret."""
    keys = {"pico-dev", "sk-pico-dev"}
    extra = (settings.pico_openai_proxy_key or "").strip()
    if extra:
        keys.add(extra)
    return keys


def _production_proxy_key(settings: Settings) -> str | None:
    key = (settings.pico_openai_proxy_key or "").strip()
    if len(key) < 32 or key in {"pico-dev", "sk-pico-dev"}:
        return None
    return key


def _principal_from_auth(
    authorization: str | None,
    settings: Settings,
) -> Principal:
    """Accept Pico JWT or a scoped OpenAI-compat proxy credential.

    Production accepts only a strong explicit internal proxy credential. Model
    keys and JWT signing secrets are never treated as Bearer credentials.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="empty bearer")

    env = (settings.pico_env or "development").lower()
    production = env in {"production", "prod"}

    # Prefer real JWT always
    try:
        return decode_token(token, settings)
    except HTTPException as jwt_err:
        # Dev defaults stay non-production; production accepts only the strong
        # explicit internal proxy credential.
        if (not production and token in _dev_proxy_keys(settings)) or (
            production and token == _production_proxy_key(settings)
        ):
            return use_entry_of(
                Principal(
                    school_id="school-a",
                    membership_id=LEGACY_PROXY_MEMBERSHIP_ID,
                    scopes=["ai:run", "ai:read", "ai:confirm"],
                    iss=settings.pico_jwt_iss,
                    aud=settings.pico_jwt_aud,
                    exp=int(time.time()) + 3600,
                    raw={"proxy": True},
                )
            )
        if production and token in _dev_proxy_keys(settings):
            raise HTTPException(
                status_code=401,
                detail="proxy keys disabled in production; use Pico JWT",
            ) from jwt_err
        raise


def _normalized_model(model: str) -> str:
    normalized = model.strip()
    return normalized.split("/")[-1] if "/" in normalized else normalized


def _assert_model_allowed(model: str, settings: Settings) -> None:
    if not settings.is_production:
        return
    normalized = _normalized_model(model)
    allowed = {_normalized_model(item) for item in settings.allowed_model_list}
    product_surface = {"pico-fast", "pico-deep", "pico-agent", "pico"}
    deepseek_aliases = {"deepseek-flash", "deepseek-v4-flash", "deepseek-chat", "deepseek-reasoner"}
    if normalized in allowed:
        return
    if product_surface.intersection(allowed) and normalized in deepseek_aliases:
        return
    # pico-ocr / pico-ocr-verify: handwriting transcription & formula verify lanes, edu exam marking only (edu-core#3522, pico#1502).
    if normalized in {"pico-fast", "pico-deep", "pico-ocr", "pico-ocr-verify"} and {
        "pico-fast",
        "pico-deep",
    }.intersection(allowed):
        return
    # Product delivery name. Host allowlist is often pico-fast,pico-deep only.
    if normalized in {"pico-agent", "pico"} and {"pico-fast", "pico-deep"}.intersection(
        allowed
    ):
        return
    raise HTTPException(status_code=400, detail="model is not allowed")


def _coerce_default_model(model: str, settings: Settings) -> str:
    """Rewrite legacy broken Kimi defaults onto DeepSeek when allowlist moved.

    Owner E2E-DEFAULT: new chats must work without manually picking DeepSeek.
    Old browser prefs that still hold ``kimi-k2.x`` should not dead-end when
    production allowlist is ``deepseek-chat,pico-agent`` only.
    """
    from pico_orchestrator.provider import is_kimi_model

    bare = _normalized_model(model or "")
    if not bare or not is_kimi_model(bare):
        return model
    allowed = {_normalized_model(item) for item in settings.allowed_model_list}
    if allowed and bare in allowed:
        return model  # Kimi still explicitly allowed
    # Prefer product DeepSeek default when key/provider says so.
    prefer_deepseek = (
        settings.deepseek_api_key.strip()
        and settings.pico_model_provider.strip().lower() != "kimi"
    )
    if prefer_deepseek or (settings.deepseek_api_key.strip() and not settings.kimi_api_key.strip()):
        target = (settings.deepseek_model or "deepseek-v4-flash").strip() or "deepseek-v4-flash"
        if not allowed or _normalized_model(target) in allowed:
            return target
        if {"pico-fast", "pico-deep"}.intersection(allowed):
            return "deepseek-v4-flash"
    return model


def _effective_max_tokens(
    requested: int | None, cap: int, *, json_only: bool = False, thinking: bool = False
) -> int:
    # json_only callers (edu sidebar extraction) rarely send max_tokens; 2048
    # cut their JSON mid-array (#1116). A request that turns thinking on gets the
    # doubled room: thinking tokens count against max_tokens, and at 8192 edu 细则生成 /
    # 解题分析 thought the whole budget away and came back empty (edu-core#5603).
    # Not the ceiling: a 16k gemini miss plus the deepseek fallback still has to fit
    # edu's 240 s wait (picoJson), or the cancelled run is billed with no tokens.
    default = min(16384 if thinking else 8192 if json_only else 2048, cap)
    return min(requested if requested and requested > 0 else default, cap)


def _compat_usage_payload(
    prompt: str, completion: str, provider_usage: dict[str, Any] | None
) -> dict[str, int] | None:
    """OpenAI-compat shell must not expose token numbers to teachers.

    Native usage still lands on the Pico ledger.
    """
    del prompt, completion, provider_usage
    return None



def _all_message_text(messages: list[ChatMessage]) -> str:
    parts: list[str] = []
    for message in messages or []:
        parts.append(_content_text(message.content))
    return "\n".join(parts)


def _is_title_generation_request(prompt: str, messages: list[ChatMessage]) -> bool:
    """Detect LibreChat *automatic* title prompts only (high precision).

    Must never create durable Task/Run for shell auto-title traffic (stage #260).
    Must NOT swallow real user tasks such as「请生成一个短标题」/「write a short title for …」.
    Match multi-signal LibreChat scaffolds only — never a single short phrase.
    """
    blob = f"{_all_message_text(messages)}\n{prompt or ''}".lower()

    # @librechat/agents createTitleRunnable default (language + title structured)
    if (
        "analyze this conversation and provide" in blob
        and "detected language" in blob
        and (
            "concise title in the detected language" in blob
            or ("5 words or less" in blob and "no punctuation" in blob)
        )
    ):
        return True

    # @librechat/agents createCompletionTitleRunnable default
    if (
        "provide a concise, 5-word-or-less title for the conversation" in blob
        and "only return the title itself" in blob
        and ("title case" in blob or "conversation:" in blob)
    ):
        return True

    # assistants endpoint title.js scaffold
    if (
        "please generate a concise title (max 40 characters) for a conversation that starts with"
        in blob
    ):
        return True

    # Same assistants scaffold with User:/Assistant:/Title: layout (no single-phrase match)
    return (
        "concise title" in blob
        and "conversation that starts with" in blob
        and "user:" in blob
        and "title:" in blob
    )


def _synthetic_title_from_messages(messages: list[ChatMessage], prompt: str) -> str:
    """Local title only — no model call, no ledger, no tools."""
    import re

    blob = _all_message_text(messages) or (prompt or "")
    # Prefer embedded user turn if title prompt quoted it.
    for pattern in (
        r"(?im)^\s*user\s*:\s*(.+)$",
        r"(?im)conversation:\s*(.+)$",
        r"(?is)\{convo\}\s*(.+)$",
    ):
        match = re.search(pattern, blob)
        if match:
            blob = match.group(1).strip()
            break
    # Drop instruction scaffolding lines.
    cleaned_lines: list[str] = []
    for line in blob.splitlines():
        low = line.strip().lower()
        if not line.strip():
            continue
        if any(
            skip in low
            for skip in (
                "analyze this conversation",
                "provide a concise",
                "please generate",
                "only return the title",
                "detected language",
                "title case",
                "title:",
            )
        ):
            continue
        cleaned_lines.append(line.strip())
    seed = cleaned_lines[0] if cleaned_lines else (prompt or "新对话")
    seed = re.sub(r"\s+", " ", seed).strip(" \"'`，。；：,.!?")
    if not seed:
        seed = "新对话"
    if len(seed) > 40:
        seed = seed[:37].rstrip() + "…"
    return seed


def _title_completion_payload(
    *,
    completion_id: str,
    created: int,
    model: str,
    title: str,
    prompt: str,
) -> dict[str, Any]:
    del prompt
    return _completion_payload(completion_id, created, model, title, "stop")


def _completion_payload(
    completion_id: str, created: int, model: str, text: str, finish: str
) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish,
            }
        ],
    }


def _strip_pico_markers(text: str) -> str:
    """Remove Pico-internal ledger markers before the model sees the user turn."""
    import re

    t = str(text or "")
    t = re.sub(r"【Pico-Convo:[^】]+】", "", t)
    t = re.sub(r"【Pico-User:[^】]+】", "", t)
    t = re.sub(r"【工作空间：[^】]+】", "", t)
    t = re.sub(r"【权限：[^】]+】", "", t)
    t = re.sub(r"【模型偏好：[^】]+】", "", t)
    t = re.sub(r"【项目指令：[^】]+】", "", t)
    return t


def _last_user_prompt(messages: list[ChatMessage]) -> str:
    for m in reversed(messages):
        if m.role == "user":
            t = _content_text(m.content).strip()
            extra = _sibling_file_names(m)
            if extra:
                t = f"{t}\n{extra}".strip() if t else extra
            if t:
                return t
    return "\n".join(
        f"{m.role}: {_content_text(m.content)}" for m in messages
    ).strip() or "hello"


def _last_user_teacher_input(messages: list[ChatMessage]) -> tuple[str, tuple[str, ...]]:
    for m in reversed(messages):
        if m.role == "user":
            t = _content_text(m.content).strip()
            extra = _sibling_file_names(m)
            if extra:
                t = f"{t}\n{extra}".strip() if t else extra
            if t:
                return _content_text_only(m.content).strip(), _message_file_names(m)
    return "", ()


def _history_for_agent(
    messages: list[ChatMessage], *, preserve_text: bool = False
) -> list[dict[str, Any]]:
    """Prior turns only (exclude the latest user message — runner appends it)."""
    if not messages:
        return []
    # drop trailing user message(s) that form current prompt
    trimmed = list(messages)
    while trimmed and trimmed[-1].role == "user":
        trimmed.pop()
    out: list[dict[str, Any]] = []
    for m in trimmed[-20:]:  # cap context
        if m.role not in ("user", "assistant"):
            continue
        text = _content_text(m.content)
        if not preserve_text:
            text = _strip_pico_markers(text).strip()
        if text:
            out.append({"role": m.role, "content": text})
    return out



def _conversation_id_from(
    body: ChatCompletionRequest,
    x_conversation_id: str | None,
) -> str | None:
    if x_conversation_id and x_conversation_id.strip():
        return x_conversation_id.strip()[:128]
    if body.metadata:
        for k in ("conversation_id", "conversationId", "convo_id"):
            v = body.metadata.get(k)
            if v:
                return str(v)[:128]
    # parse 【Pico-Convo:xxx】 from latest user message
    import re
    prompt = _last_user_prompt(body.messages)
    m = re.search(r"【Pico-Convo:([^】]+)】", prompt)
    if m:
        return m.group(1).strip()[:128]
    if body.user and body.user.strip() and body.user not in {"default", "user"}:
        return body.user.strip()[:128]
    return None


def _workspace_id_from(
    body: ChatCompletionRequest,
    x_workspace_id: str | None,
) -> str | None:
    if x_workspace_id and x_workspace_id.strip():
        return x_workspace_id.strip()[:36]
    if body.metadata:
        v = body.metadata.get("workspace_id") or body.metadata.get("workspaceId")
        if v:
            return str(v)[:36]
    return None


async def _day_use_system_block(
    principal: Principal, display_header: str | None
) -> str:
    """SSO name + recent ledger titles → SYSTEM appendix. Fail soft; never a memory OS."""
    from pico_orchestrator.day_use import build_day_use_block, decode_display_name_header

    name = decode_display_name_header(display_header)
    titles: list[str] = []
    try:
        from app.run_service import list_artifacts_for_principal

        factory = session_factory()
        async with factory() as session:
            rows = await list_artifacts_for_principal(session, principal, limit=12)
        titles = [str(getattr(row, "title", "") or "") for row in rows]
    except Exception:  # noqa: BLE001 — missing ledger must not block chat
        titles = []
    return build_day_use_block(display_name=name, recent_titles=titles)


async def _caps_with_turn(caps: Any, principal: Principal, conversation_id: str | None) -> Any:
    """Stamp which teacher message this is, counted from this member's ledger (#1151).

    Only tasks with a run are messages: an uploaded attachment gets its own
    task in the conversation (edu-read) and must not push the count up.
    """
    if not conversation_id:
        return caps
    from dataclasses import replace

    from sqlalchemy import func, select

    try:
        async with session_factory()() as session:
            n = await session.scalar(
                select(func.count(func.distinct(TaskRow.id)))
                .select_from(TaskRow)
                .join(RunRow, RunRow.task_id == TaskRow.id)
                .where(
                    TaskRow.school_id == principal.school_id,
                    TaskRow.membership_id == principal.membership_id,
                    TaskRow.conversation_id == conversation_id,
                )
            )
    except Exception:  # noqa: BLE001 — a missing count only drops the label
        return caps
    return replace(caps, turn_no=int(n or 0))


async def _supersede_active_turns(principal: Principal, conversation_id: str | None) -> int:
    """A new agent turn stops the teacher's still-running turn in this conversation (#1250).

    Cancel is the same sticky stop as the 停止 button; the old turn's runtime
    sees it within a second and releases the workspace, which the new turn's
    outputs snapshot already waits for. Never blocks the new turn.
    """
    if not conversation_id:
        return 0
    from pico_orchestrator.ask_user import cancel as cancel_ask

    from app.run_service import cancel_active_runs_for_conversation

    try:
        async with session_factory()() as session:
            results = await cancel_active_runs_for_conversation(
                session,
                school_id=principal.school_id,
                membership_id=principal.membership_id,
                conversation_id=conversation_id,
            )
            for result in results:
                old_id = str(result.run.id)
                cancel_ask(old_id)
                if result.request_recorded:
                    await append_event(
                        session, old_id, "run.cancel_requested", {"source": "superseded"}
                    )
                if result.status_changed:
                    await append_event(
                        session, old_id, "run.status", {"status": "cancelled", "reason": "superseded"}
                    )
    except Exception:  # runner busy stays the last line
        logger.exception("supersede active turns failed conv=%s", conversation_id[:24])
        return 0
    return len(results)


def _chat_task_source(principal: Principal) -> str | None:
    return "sidebar" if entry_of(principal) == "sidebar.propose" else None


async def _ledger_task_run(
    *,
    principal: Principal,
    prompt: str,
    model: str,
    conversation_id: str | None,
    workspace_id: str | None,
    request_message_id: str | None = None,
    skill_snapshot: dict[str, Any] | None = None,
    delivery_basis: dict[str, Any] | None = None,
    status: str = "running",
) -> tuple[str, str]:
    """Create Task+Run rows for any chat completion path."""
    from pico_orchestrator.delivery_policy import DELIVERY_BASIS_KEY

    from app.db import _utcnow, init_db

    await init_db()
    factory = session_factory()
    task_id = new_id()
    run_id = new_id()
    title = prompt[:80]
    # Running rows must stamp started_at so A5/G9 overlap timelines are auditable.
    started = _utcnow() if status == "running" else None
    initial_usage: dict[str, Any] = {}
    if skill_snapshot:
        initial_usage["skill_snapshot"] = skill_snapshot
    if delivery_basis is not None:
        initial_usage[DELIVERY_BASIS_KEY] = delivery_basis
    async with factory() as session:
        session.add(
            TaskRow(
                id=task_id,
                school_id=principal.school_id,
                membership_id=principal.membership_id,
                title=title,
                conversation_id=conversation_id,
                workspace_id=workspace_id,
                source=_chat_task_source(principal),
            )
        )
        session.add(
            RunRow(
                id=run_id,
                task_id=task_id,
                status=status,
                prompt=prompt,
                model=model or "",
                request_message_id=request_message_id,
                started_at=started,
                token_usage_json=json.dumps(initial_usage, ensure_ascii=False),
            )
        )
        await session.commit()
    return task_id, run_id


from pico_orchestrator.delivery_policy import (
    extract_file_artifacts as _extract_file_artifacts,
)


def _this_round_delivery_plan(
    raw_prompt: str,
    *,
    prior_artifact_titles: list[str] | None = None,
) -> Any:
    """Never set min_artifacts / force_agent from a user-prompt word list.

    Tools stay mounted. The post-run gate only fails a chat-only *claim*.
    """
    del raw_prompt, prior_artifact_titles
    from pico_orchestrator.delivery_policy import no_guess_plan

    return no_guess_plan()


def _sticky_delivery_plan(
    raw_prompt: str,
    history: list[dict[str, Any]] | None,
    *,
    prior_artifact_titles: list[str] | None = None,
) -> Any:
    """T-GROK-PATH: no prior-turn force_agent; no prompt word table."""
    del history
    return _this_round_delivery_plan(
        raw_prompt, prior_artifact_titles=prior_artifact_titles
    )


def _resolve_skill_for_prompt(
    raw_prompt: str,
    skill_snapshot: dict[str, Any] | None,
    *,
    prior_artifact_titles: list[str] | None = None,
    history: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, Any]:
    """Keep an explicit hung skill. Do not guess-and-attach deliverable/engineering.

    Returns (skill_snapshot, DeliveryPlan). Tools stay on the allowlist either way.
    """
    plan = _sticky_delivery_plan(
        raw_prompt,
        history,
        prior_artifact_titles=prior_artifact_titles,
    )
    return skill_snapshot, plan


def _caps_with_landing_min(caps: Any, delivery_plan: Any, skill_snapshot: dict | None) -> Any:
    """Post-run min_artifacts only. Do not floor because a skill name was guessed."""
    from dataclasses import replace as _dc_replace

    del skill_snapshot
    need = 0
    if delivery_plan is not None:
        need = int(getattr(delivery_plan, "min_artifacts", 0) or 0)
    if need > 0:
        return _dc_replace(caps, min_artifacts=need)
    return caps


def _caps_with_images(caps: Any, images: list[dict[str, Any]] | None) -> Any:
    """Keep chat image parts; switch backend to a vision model when present."""
    from pico_orchestrator.vision import apply_images_to_caps

    return apply_images_to_caps(caps, images or [])


def _personal_cfg_for_images(cfg: Any, images: list[dict[str, Any]] | None) -> Any:
    """pico#1331 vision: never forward a school vision model id to a
    teacher's own endpoint.

    ``apply_images_to_caps``/``true_pi.runtime`` swap ``caps.backend_model``
    to ``DEFAULT_DEEPSEEK_VISION`` (a *school* model id) whenever the current
    backend can't read images — that swap happens regardless of which
    provider is in scope. If a personal provider stayed in scope, the swapped
    id would be sent straight to the teacher's own base_url, which almost
    never serves that model: a guaranteed, confusing error. So when the
    turn carries images and the teacher's own model can't read them
    (``model_accepts_image`` false), drop personal scope for this one turn —
    it then runs on the school provider + school vision model, billed
    normally (``bill_to`` is never "personal" for a turn that never touched
    the teacher's key). When the teacher's own model *can* read images,
    nothing changes: stay personal.
    """
    if cfg is None or not images:
        return cfg
    from pico_orchestrator.vision import model_accepts_image

    return cfg if model_accepts_image(getattr(cfg, "model", None)) else None


def _caps_with_dual_mode(
    caps: Any, model: str | None, *, trial_model: str | None = None
) -> Any:
    """Apply the dual-mode runtime policy onto RunCaps (Pico 快速 / Pico 深度).

    LAW #865: lanes do not hard-cap the upstream window. Deep lane thinks;
    fast lane stays off so the first visible character is not waiting on
    medium reasoning.
    """
    from dataclasses import replace as _dc_replace

    from pico_orchestrator.provider import runtime_policy_for_model

    low = "pico-fast" if trial_model else (model or "").strip().lower()
    if low not in {"pico-fast", "pico-deep"}:
        return caps
    policy = runtime_policy_for_model(low)
    fields: dict[str, Any] = {
        "max_steps": int(policy.get("max_steps", caps.max_steps)),
        "max_tokens": int(policy.get("max_tokens", caps.max_tokens)),
        "thinking_on": bool(policy.get("thinking", False)),
        "ui_model": low,
        "backend_model": trial_model or str(policy.get("backend_model") or ""),
    }
    if hasattr(caps, "max_context"):
        fields["max_context"] = int(policy.get("max_context", caps.max_context))
    return _dc_replace(caps, **fields)


def _thinking_override(reasoning_effort: str | None) -> bool | None:
    """Per-request `reasoning_effort` → thinking on/off/None (lane default)."""
    low = str(reasoning_effort or "").strip().lower()
    if not low:
        return None
    if low in {"none", "off"}:
        return False
    if low in {"minimal", "low", "medium", "high", "xhigh"}:
        return True
    return None


def _caps_with_request_thinking(caps: Any, override: bool | None, effort: str | None = None) -> Any:
    """Keep the explicit request choice alongside the lane boolean (Pi path).
    The sidebar rule still applies its fast lane without losing explicit off
    or the named level."""
    if override is None:
        return caps
    from dataclasses import replace as _dc_replace

    level = str(effort or "").strip().lower() if override else ""
    return _dc_replace(caps, thinking_on=override, thinking_override=override, thinking_level=level)


def _direct_thinking(*, json_only: bool, override: bool | None) -> bool | None:
    """Direct (toolless) path: `reasoning_effort: none` is off and a named level
    is on, json_only too (edu 细则生成 asks medium; dropping it left Gemini at low,
    edu-core#4576). No field: json_only is off, else the lane policy decides."""
    if override is not None:
        return override
    return False if json_only else None


def _caps_with_sidebar_thinking(caps: Any, *, edu_sidebar: bool) -> Any:
    """Edu rail only paints `content`, so it keeps the fast lane boolean.
    Explicit none/off remains in thinking_override and a named level in
    thinking_level; absent keeps Pi's low level.
    """
    if not edu_sidebar or not getattr(caps, "thinking_on", False):
        return caps
    from dataclasses import replace as _dc_replace

    return _dc_replace(caps, thinking_on=False)


def _caps_with_sidebar(caps: Any, *, edu_sidebar: bool, box_turn: bool) -> Any:
    """A box turn reads its own progress line (edu-core#5685): it keeps thinking."""
    if box_turn:
        from dataclasses import replace as _dc_replace

        return _dc_replace(caps, sidebar_box=True)
    return _caps_with_sidebar_thinking(caps, edu_sidebar=edu_sidebar)


def _require_box_turn(conversation_id: str | None, membership_id: str | None) -> None:
    """The box keys its files and workspace by conversation; no runner, no box."""
    from pico_orchestrator.true_pi.runner import runner_enabled

    if not conversation_id:
        raise HTTPException(
            status_code=400,
            detail={"code": "conversation_required", "message": "X-Conversation-Id required"},
        )
    if not runner_enabled(membership_id):
        raise HTTPException(
            status_code=503,
            detail={"code": "runner.unavailable", "message": "工作区盒子没开，这一步现在做不了。"},
        )


def _sidebar_step(text: str, *, box_turn: bool) -> tuple[str, str]:
    """A tool step line: rides `content` on the school rail, its own line in a box turn."""
    if box_turn:
        return ("progress", f"\n{text}\n")
    return ("delta", f"{text}\n")


def _caps_with_page_hands(
    caps: Any, page_affordances: list[dict[str, Any]] | None, page_title: str
) -> Any:
    """edu page reported affordances → this run may stage left-page proposals."""
    if not page_affordances:
        return caps
    from dataclasses import replace as _dc_replace

    return _dc_replace(
        caps, page_affordances=list(page_affordances), page_title=str(page_title or "")
    )


def _mutations_envelope(
    page_affordances: list[dict[str, Any]] | None,
    mutations: list[dict[str, Any]] | None,
    proposal_call: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Top-level ``pico_mutations`` for the school shell (edu-core#604 confirm card).

    Present whenever the page brought affordances — an empty list is a real
    answer (nothing to change), not a missing field. ``pico_proposal_call`` sits
    beside it only when batch actions were staged.
    """
    if not page_affordances:
        return None
    envelope: dict[str, Any] = {"pico_mutations": list(mutations or [])}
    if proposal_call:
        envelope["pico_proposal_call"] = proposal_call
    return envelope


def _request_plan_on(body: ChatCompletionRequest, header: str | None = None) -> bool:
    """Teacher 先计划 toggle. Header / body / metadata; never default on."""
    # Direct calls (integration tests) pass FastAPI's Header() sentinel, not a str.
    raw = header.strip().lower() if isinstance(header, str) else ""
    if raw in {"1", "true", "yes", "on"}:
        return True
    if bool(getattr(body, "pico_plan", False)):
        return True
    meta = body.metadata if isinstance(body.metadata, dict) else None
    return bool(meta and meta.get("pico_plan"))


def _caps_with_plan(caps: Any, plan_on: bool) -> Any:
    from dataclasses import replace as _dc_replace

    if not plan_on:
        return caps
    return _dc_replace(caps, plan_on=True)


def _instruction_with_delivery(
    skill_snapshot: dict[str, Any] | None,
    prompt: str,
    plan: Any | None = None,
    *,
    prior_artifact_titles: list[str] | None = None,
) -> str:
    """Explicit hung-skill catalog text only. Do not weld per-turn Landing N into it."""
    from pico_orchestrator.skill_policy import instruction_for_snapshot

    del prompt, plan, prior_artifact_titles
    return instruction_for_snapshot(skill_snapshot)


async def _finalize_run(
    run_id: str,
    *,
    status: str,
    error: str | None = None,
    final_text: str | None = None,
    task_id: str | None = None,
    user_prompt: str | None = None,
    display_prompt: str | None = None,
    change_proposal: dict | None = None,
    token_usage: dict[str, Any] | None = None,
    bill_to: str | None = None,
    backend_model: str | None = None,
    failed_status_event: dict[str, Any] | None = None,
    claimed_out: dict[str, bool] | None = None,
) -> RunRow | None:
    """Return the ledger outcome, including a stop that won the terminal update."""
    from sqlalchemy import case, select, update

    from app.ask_mask import mask_values, take_typed
    from app.db import ArtifactRow, ChangeProposalRow, EventRow, TaskRow, _utcnow
    from app.run_service import _allow_inflight_to_finish, _json_dict, _skill_s7_payload

    terminal = ("succeeded", "failed", "cancelled")
    if status not in terminal:
        raise ValueError(f"invalid terminal run status: {status}")
    typed = take_typed(run_id)

    _allow_inflight_to_finish()
    factory = session_factory()
    async with factory() as session:
        requested_status = status
        mark_cancel = status == "cancelled"
        values: dict = {
            "status": case(
                (RunRow.cancel_requested != 0, "cancelled"),
                else_=status,
            ),
            "error": case(
                (RunRow.cancel_requested != 0, None),
                else_=error,
            ),
            "ended_at": _utcnow(),
        }
        if mark_cancel:
            values["cancel_requested"] = case(
                (RunRow.cancel_requested != 0, RunRow.cancel_requested),
                else_=1,
            )

        claimed = await session.execute(
            update(RunRow)
            .where(
                RunRow.id == run_id,
                RunRow.status.not_in(terminal),
            )
            .values(**values)
        )
        if claimed.rowcount != 1:
            if claimed_out is not None:
                claimed_out["won"] = False
            await session.rollback()
            from app.run_service import bill_stopped_run

            await bill_stopped_run(
                run_id, token_usage, source="openai_compat", bill_to=bill_to
            )
            return await session.get(RunRow, run_id)

        run = await session.get(RunRow, run_id)
        if not run:
            await session.rollback()
            return
        if task_id is not None and task_id != run.task_id:
            await session.rollback()
            raise ValueError("run/task mismatch during finalize")
        status = run.status
        if status == "cancelled":
            # Honest ledger when stop only tears down the stream.
            await append_event(
                session,
                run_id,
                "run.cancel_requested",
                {
                    "source": (
                        "stream_or_finalize"
                        if requested_status == "cancelled"
                        else "flag_before_finalize"
                    )
                },
                commit=False,
            )
            await append_event(
                session,
                run_id,
                "run.status",
                {"status": "cancelled"},
                commit=False,
            )
        elif status == "failed" and failed_status_event is not None:
            await append_event(
                session,
                run_id,
                "run.status",
                enrich_fail_payload(failed_status_event),
                commit=False,
            )

        from app.run_resume import SPEC_KEY

        usage = _json_dict(run.token_usage_json)
        # Only the resume spec expires. Later turns still need the teacher's original input.
        removed_spec = usage.pop(SPEC_KEY, None) is not None
        if token_usage:
            snapshot = usage.get("skill_snapshot")
            usage.update({k: v for k, v in token_usage.items() if k != "skill_snapshot"})
            for key in list(usage):
                if str(key).lower() in {
                    "cost",
                    "price",
                    "currency",
                    "charge",
                    "amount",
                    "billing",
                    "rate",
                    "scale",
                    "formula",
                    "per_token",
                    "multiplier",
                }:
                    usage.pop(key, None)
            if isinstance(snapshot, dict):
                usage["skill_snapshot"] = snapshot
        if removed_spec or token_usage:
            run.token_usage_json = json.dumps(usage, ensure_ascii=False)
        skill_snapshot = usage.get("skill_snapshot")
        if isinstance(skill_snapshot, dict) and status == "succeeded":
            existing_skill_event = await session.execute(
                select(EventRow.id)
                .where(EventRow.run_id == run_id, EventRow.type == "skill.snapshot")
                .limit(1)
            )
            if existing_skill_event.scalar_one_or_none() is None:
                await append_event(
                    session,
                    run_id,
                    "skill.snapshot",
                    skill_snapshot,
                    commit=False,
                )

        unknown_skill = (
            isinstance(skill_snapshot, dict)
            and skill_snapshot.get("name") == "skill.unknown"
        )
        if final_text and status == "succeeded" and not unknown_skill:
            existing = await session.execute(
                select(ArtifactRow.kind, ArtifactRow.title).where(
                    ArtifactRow.run_id == run_id
                )
            )
            existing_keys = {(kind, title) for kind, title in existing.all()}
            # Fenced blocks become files only when the run delivered nothing
            # else: a reply quoting part of clean.py must not sit beside the
            # real clean.py from the workspace (#1090 LC4).
            files = [] if existing_keys else _extract_file_artifacts(final_text)
            for name, body in files:
                key = ("file", name)
                if key in existing_keys:
                    continue
                import hashlib

                raw_bytes = body.encode("utf-8")
                artifact = ArtifactRow(
                    id=new_id(),
                    task_id=run.task_id,
                    run_id=run_id,
                    kind="file",
                    title=name,
                    inline=body,
                    content_encoding="utf8",
                    content_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    byte_size=len(raw_bytes),
                )
                session.add(artifact)
                existing_keys.add(key)
                await append_event(
                    session,
                    run_id,
                    "artifact.created",
                    {
                        "artifact_id": artifact.id,
                        "title": name,
                        "user_label": name,
                        "kind": "file",
                        "download_path": (
                            f"/v1/artifacts/{artifact.id}/content?download=true"
                        ),
                    },
                    commit=False,
                )

            # T-GROK-PATH: 回复摘要 stays in run.final_text (bookkeeping), not
            # a result-area Artifact. Do not mint a downloadable 回复摘要 chip.
        if (
            isinstance(skill_snapshot, dict)
            and skill_snapshot.get("requires_s7")
            and status == "succeeded"
        ):
            existing_change = await session.execute(
                select(ChangeProposalRow.id).where(ChangeProposalRow.run_id == run_id).limit(1)
            )
            if existing_change.scalar_one_or_none() is None:
                task_row = await session.get(TaskRow, run.task_id)
                if task_row is None:
                    await session.rollback()
                    return
                prop = _skill_s7_payload(
                    prompt=run.prompt,
                    final_text=final_text,
                    snapshot=skill_snapshot,
                )
                change = ChangeProposalRow(
                    id=new_id(),
                    school_id=task_row.school_id,
                    membership_id=task_row.membership_id,
                    task_id=run.task_id,
                    run_id=run.id,
                    title=prop["title"],
                    summary=prop["summary"],
                    payload_json=json.dumps(prop["payload"], ensure_ascii=False),
                    status="proposed",
                )
                session.add(change)
                await append_event(
                    session,
                    run_id,
                    "change.proposed",
                    {"change_id": change.id, "title": change.title},
                    commit=False,
                )
        # Tool-path S7: persist pico_propose_change even when skill does not require_s7.
        if change_proposal and status in ("succeeded", "failed"):
            existing_tool_change = await session.execute(
                select(ChangeProposalRow.id).where(ChangeProposalRow.run_id == run_id).limit(1)
            )
            if existing_tool_change.scalar_one_or_none() is None:
                task_row = await session.get(TaskRow, run.task_id)
                if task_row is not None:
                    prop = change_proposal.get("proposal") or change_proposal
                    if isinstance(prop, dict):
                        change = ChangeProposalRow(
                            id=new_id(),
                            school_id=task_row.school_id,
                            membership_id=task_row.membership_id,
                            task_id=run.task_id,
                            run_id=run.id,
                            title=str(prop.get("title") or "变更提案"),
                            summary=str(prop.get("summary") or ""),
                            payload_json=json.dumps(
                                prop.get("payload") or {}, ensure_ascii=False
                            ),
                            status="proposed",
                        )
                        session.add(change)
                        await append_event(
                            session,
                            run_id,
                            "change.proposed",
                            {"change_id": change.id, "title": change.title},
                            commit=False,
                        )

        # Fail-closed delivery: real artifacts required when intent demands them.
        # Shared gate (app.delivery_gate.apply_delivery_gate) — same gate is
        # applied by the retry / REST / automation path (_execute_run) so re-runs
        # cannot bypass #375 fail-closed semantics. Single source of truth.
        from app.delivery_gate import apply_delivery_gate

        await apply_delivery_gate(
            session,
            run,
            final_text=final_text,
            user_prompt=user_prompt,
        )

        from app.conversations_route import _recoverable_run

        if final_text and final_text.strip() and await session.scalar(
            select(_recoverable_run()).where(RunRow.id == run_id)
        ):
            task_row = await session.get(TaskRow, run.task_id)
            if task_row is not None and task_row.conversation_id and task_row.source == "sidebar":
                existing_final = await session.execute(
                    select(EventRow.id)
                    .where(EventRow.run_id == run_id, EventRow.type == "message.final")
                    .limit(1)
                )
                if existing_final.scalar_one_or_none() is None:
                    from pico_orchestrator.redact import redact_tenant_text

                    payload: dict[str, str] = {
                        "text": redact_tenant_text(
                            final_text,
                            school_id=task_row.school_id,
                            membership_id=task_row.membership_id,
                        )
                    }
                    if display_prompt and display_prompt != run.prompt:
                        payload["prompt"] = redact_tenant_text(
                            display_prompt,
                            school_id=task_row.school_id,
                            membership_id=task_row.membership_id,
                        )
                    payload = {k: mask_values(v, typed) for k, v in payload.items()}
                    await append_event(session, run_id, "message.final", payload, commit=False)

        await session.commit()
        if claimed_out is not None:
            claimed_out["won"] = True

        # #1175 PR-3: succeeded + conversation bound to a school field →
        # page/material artifacts land as grey drafts. Background, never flips the run.
        from app.edu_auto_land import schedule_auto_land

        schedule_auto_land(run_id)

    # Usage meter is best-effort and must never roll back the Run path.
    from app.usage_ledger import emit_llm_usage_after_run

    # SQL round-trips plain text. Keep the tag only when this failure won the
    # terminal update, so a stop or an earlier terminal result still wins.
    if isinstance(error, (ChannelClosed, UpstreamTimeout)) and run.status == "failed":
        run.error = error
    status, error = run.status, run.error
    failure = None
    if status != "succeeded":
        # Failed turns are on the bill too, with why (edu-core#5295).
        http, code, _ = _failure_code(error, status=status)
        failure = {"error_code": code, "http_status": http, "error": str(error or "")[:200]}
    await emit_llm_usage_after_run(
        run_id,
        token_usage=token_usage,
        prompt=user_prompt,
        completion=final_text,
        source="openai_compat",
        bill_to=bill_to,
        # Direct path: the model that answered, a backup after failover (#1248).
        model=backend_model,
        failure=failure,
    )
    return run


async def _run_and_collect(
    prompt: str,
    principal: Principal,
    settings: Settings,
    *,
    run_id: str,
    model: str | None = None,
    trial_model: str | None = None,
    history: list[dict[str, Any]] | None = None,
    skill_snapshot: dict[str, Any] | None = None,
    delivery_plan: Any | None = None,
    allowed_tools: list[str] | None = None,
    system_prompt: str = "",
    conversation_id: str | None = None,
    images: list[dict[str, Any]] | None = None,
    day_use: str = "",
    plan_on: bool = False,
    native_files: list | None = None,
    edu_sidebar: bool = False,
    box_turn: bool = False,
    page_affordances: list[dict[str, Any]] | None = None,
    page_title: str = "",
    thinking_override: bool | None = None,
    reasoning_effort: str | None = None,
) -> Any:
    from pico_orchestrator.llm_file_pass import remember_turn_files
    from pico_orchestrator.runtime import run_agent_runtime

    from app.artifact_store import LedgerArtifactStore

    remember_turn_files(run_id, list(native_files or []))
    factory = session_factory()

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        async with factory() as session:
            await append_event(session, run_id, event_type, payload)

    async def is_cancelled() -> bool:
        async with factory() as session:
            run = await session.get(RunRow, run_id)
            return bool(run and (run.cancel_requested or run.status == "cancelled"))

    caps = settings.delivery_run_caps(
        allowed_tools=_resolve_allowed_tools(skill_snapshot, allowed_tools),
        skill_instruction=_instruction_with_delivery(
            skill_snapshot, prompt, delivery_plan
        ),
    )
    # Dual-mode: Pico 快速 / Pico 深度 set their own steps/tokens/thinking.
    caps = _caps_with_dual_mode(caps, model, trial_model=trial_model)
    caps = _caps_with_request_thinking(caps, thinking_override, reasoning_effort)
    caps = _caps_with_sidebar(caps, edu_sidebar=edu_sidebar, box_turn=box_turn)
    caps = _caps_with_plan(caps, plan_on)
    caps = _caps_with_images(caps, images)
    # Landing gate: force min_artifacts into Pi so chat-only "done" cannot succeed.
    caps = _caps_with_landing_min(caps, delivery_plan, skill_snapshot)
    if system_prompt:
        from dataclasses import replace as _dc_replace_sys

        caps = _dc_replace_sys(caps, system_prompt=system_prompt)
    caps = _caps_with_page_hands(caps, page_affordances, page_title)
    caps = await _caps_with_turn(caps, principal, conversation_id)
    if day_use:
        from dataclasses import replace as _dc_replace_day

        caps = _dc_replace_day(caps, day_use=day_use)
    if skill_snapshot:
        await emit("skill.snapshot", skill_snapshot)
    if delivery_plan is not None and getattr(delivery_plan, "engineering", False):
        await emit(
            "delivery.plan",
            {
                "multi_deliverable": delivery_plan.multi_deliverable,
                "pipeline": delivery_plan.pipeline,
                "revision": delivery_plan.revision,
                "runnable_html": delivery_plan.runnable_html,
                "min_artifacts": delivery_plan.min_artifacts,
                "implicit_package": bool(
                    getattr(delivery_plan, "implicit_package", False)
                ),
                "structure_item_count": int(
                    getattr(delivery_plan, "structure_item_count", 0) or 0
                ),
                "prior_artifact_count": int(
                    getattr(delivery_plan, "prior_artifact_count", 0) or 0
                ),
            },
        )
    result = await run_agent_runtime(
        use_pi_agent=settings.pico_pi_agent_runtime,
        pi_agent_canary_principals=settings.pi_agent_canary_principal_set,
        pi_agent_allow_all=settings.pi_agent_default_all,
        use_kimi_agent=settings.legacy_kimi_enabled,
        kimi_agent_canary_principals=(
            settings.kimi_agent_canary_principal_set
        ),
        kimi_agent_allow_all=settings.kimi_agent_default_all,
        legacy_agent_loop_emergency=settings.pico_legacy_agent_loop_emergency,
        prompt=prompt,
        principal=principal,  # structural Principal protocol
        emit=emit,
        is_cancelled=is_cancelled,
        caps=caps,
        history=history,
        artifact_store=LedgerArtifactStore(
            factory, run_id=run_id, conversation_id=conversation_id
        ),
        conversation_id=conversation_id,
        persist_pi_session=True,
        run_id=run_id,
    )
    return result


# Non-stream callers (edu) get the run's real outcome on the status line (#1195):
# a failed or empty run is never a 200 whose body they cannot parse.
_CLIENT_GONE_POLL_S = 1.0
_CLIENT_GONE_GRACE_S = 20.0
# Edu's steward gives up after 15 s while the relay sometimes needs 20–40 s
# (pico#1257); the kept answer lands in the replay cache for the next visit.
_KEEP_CAP_S = 120.0
_KEPT: set[asyncio.Task] = set()
_TIMEOUT_MARKS = ("timeout", "timed out", "524", "超时", "wall")
_OVERLOAD_MARKS = ("429", "503", "529", "overload", "rate limit", "频繁")


_EMPTY_OUTPUT = "empty model output"
# Thinking spent the whole max_tokens and wrote nothing (finish = length): the same
# prompt will spend it again, so callers must not resend it as-is (edu-core#5941).
_EXHAUSTED_OUTPUT = "empty model output: thinking used the whole token budget"
# Upstream safety filter cut off the reply mid-stream or before output (pico#2077).
_CONTENT_FILTER_OUTPUT = "model output blocked by upstream content_filter"


def _is_content_filter_finish(finish: str | None) -> bool:
    return str(finish or "").strip().lower() in ("content_filter", "safety")


def _empty_output_error(finish: str | None, usage: dict[str, Any] | None, max_tokens: int) -> str:
    """Empty reply: exhausted only when the output tokens really reached max_tokens. The provider also
    says length for a short think that wrote nothing (#1116); that one is worth one more ask."""
    spent = int((usage or {}).get("completion_tokens") or 0)
    return _EXHAUSTED_OUTPUT if finish == "length" and spent >= max_tokens else _EMPTY_OUTPUT


def _direct_output_error(
    text: str, finish: str | None, usage: dict[str, Any] | None, max_tokens: int
) -> str | None:
    if _is_content_filter_finish(finish):
        return _CONTENT_FILTER_OUTPUT
    return None if text.strip() else _empty_output_error(finish, usage, max_tokens)


def _failure_code(error: str | None, *, status: str, empty: bool = False) -> tuple[int, str, bool]:
    """(http, code, retryable) for a turn that did not succeed — reply body and usage row share it."""
    low = str(error or "").lower()
    if status == "cancelled":
        return 409, "run_cancelled", False
    if error == _CONTENT_FILTER_OUTPUT:
        return 502, "content_filter", False
    if error == _EXHAUSTED_OUTPUT:
        return 502, "output_exhausted", False
    if (
        empty
        or error in (_EMPTY_OUTPUT, EMPTY_RESPONSE_ERROR)
        or "empty model response" in low
    ):
        return 502, "empty_output", True
    if isinstance(error, ChannelClosed):
        return 503, "channel_closed", True
    if isinstance(error, UpstreamTimeout) or any(mark in low for mark in _TIMEOUT_MARKS):
        return 504, "upstream_timeout", True
    if any(mark in low for mark in _OVERLOAD_MARKS):
        return 503, "upstream_overloaded", True
    return 502, "upstream_error", True


def _failure_details(
    error: str | None,
    *,
    status: str,
    empty: bool = False,
    run_code: str | None = None,
) -> tuple[int, str, bool, str]:
    """Return the shared machine failure fields for bodies and SSE chunks."""
    http, code, retryable = _failure_code(error, status=status, empty=empty)
    entry = FAIL_CODES.get(run_code or "")
    if entry is None and status == "cancelled":
        entry = FAIL_CODES.get("cancelled")
    if entry is not None:
        retryable = entry.retryable
    owner = entry.owner if entry is not None else OWNER_MODEL
    return http, code, retryable, owner


def _pico_error_extra(
    error: str | None,
    *,
    status: str,
    run_code: str | None = None,
) -> dict[str, Any]:
    """Top-level SSE metadata for a failed turn."""
    _, code, retryable, owner = _failure_details(error, status=status, run_code=run_code)
    return {"pico_error": {"code": code, "retryable": retryable, "owner": owner}}


def _failure_message(error: str | None, run_code: str | None = None) -> str:
    if error == _CONTENT_FILTER_OUTPUT:
        return "内容触发上游安全审查，模型未输出完整结果。"
    if error == _EXHAUSTED_OUTPUT:
        return "模型把这次的额度都用在推理上，没写出内容；原样再问也一样。"
    if run_code:
        return user_message_for_error(error, code=run_code)
    if not error or error == _EMPTY_OUTPUT:
        return "这次没有返回内容，请再发一次。"
    return user_message_for_error(error)


def _failure_response(
    error: str | None,
    *,
    status: str,
    run_id: str,
    empty: bool = False,
    run_code: str | None = None,
    machine_code: str | None = None,
) -> JSONResponse:
    """Use the original runtime code for copy, even when the ledger supplies metadata."""
    http, code, retryable, owner = _failure_details(
        error, status=status, empty=empty, run_code=machine_code or run_code
    )
    message = _failure_message(error, run_code)
    if status == "cancelled":
        message = user_message_for_error(None, code="cancelled")
    return JSONResponse(
        status_code=http,
        content={
            "error": {
                "message": message,
                "type": "upstream_error",
                "code": code,
                "retryable": retryable,
                "owner": owner,
                "detail": "" if error == _EMPTY_OUTPUT else str(error or "")[:500],
            },
            "pico_run_id": run_id,
        },
    )


async def _join_running(request: Request | None, work: asyncio.Task | None) -> Response | None:
    """Wait on an identical json_only call already in flight (pico#1271 / #1259).

    None = nothing to join, or it did not finish with an answer: the caller
    makes its own call then.
    """
    if work is None:
        return None
    while True:
        done, _ = await asyncio.wait({work}, timeout=_CLIENT_GONE_POLL_S)
        if done:
            break
        if request is not None and await request.is_disconnected():
            return Response(status_code=499)
    if work.cancelled() or work.exception() is not None:
        return None
    out = work.result()
    if isinstance(out, dict):
        return JSONResponse(out, headers={"X-Pico-Replay": "inflight"})
    return out


async def _client_gone_first(
    request: Request | None,
    work: asyncio.Task,
    run_id: str,
    *,
    grace: float = 0.0,
    keep: bool = False,
) -> bool:
    """Wait for ``work``; True when the non-stream caller hung up first.

    The run is cancelled on the ledger; a Pi run gets ``grace`` to abort on its
    own cancel poll (and report usage), then the task is cancelled. The handler
    returns, which frees the caller's concurrency slot (#1195).

    ``keep``: a replayable answer finishes in the background instead, so the
    caller's identical re-send gets it at once (pico#1257).
    """
    while True:
        done, _ = await asyncio.wait({work}, timeout=_CLIENT_GONE_POLL_S)
        if done:
            return False
        if request is not None and await request.is_disconnected():
            break
    if keep:
        _KEPT.add(work)
        work.add_done_callback(_KEPT.discard)
        asyncio.get_running_loop().call_later(_KEEP_CAP_S, work.cancel)
        async with session_factory()() as session:
            await append_event(
                session, run_id, "run.client_gone", {"source": "non_stream", "kept": True}
            )
        return True
    from app.run_service import request_cancel

    async with session_factory()() as session:
        run = await session.get(RunRow, run_id)
        if run is not None:
            with suppress(ValueError):
                await request_cancel(session, run)
        await append_event(session, run_id, "run.client_gone", {"source": "non_stream"})
    if grace > 0:
        await asyncio.wait({work}, timeout=grace)
    if not work.done():
        work.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await work
    return True


def _sse_chunk(data: dict[str, Any]) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


class _JsonOnlyStream(StreamingResponse):
    """Wait for the first model outcome before committing the SSE HTTP status."""

    first_status: int | None = None

    async def stream_response(self, send: Send) -> None:
        # The role and retry notices can precede a terminal 503. Prime inside
        # Starlette's disconnect scope, on the same task that consumes the rest.
        stream = self.body_iterator
        prefix = []
        async for frame in stream:
            if frame != SSE_COMMENT_KEEPALIVE:
                prefix.append(frame)
            if self.first_status is not None:
                self.status_code = self.first_status
                break

        async def frames():
            for frame in prefix:
                yield frame
            async for frame in stream:
                yield frame

        self.body_iterator = frames()
        await super().stream_response(send)


@router.get("/v1/models")
async def list_models(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> dict:
    enforce_scope(_principal_from_auth(authorization, settings), "ai:read")
    from pico_orchestrator.provider import (
        DEFAULT_DEEPSEEK_MODEL,
        KNOWN_DEEPSEEK_MODELS,
        KNOWN_KIMI_MODELS,
        owned_by_for_model,
    )

    # Product default = DeepSeek first (LibreChat uses first OPENAI_MODELS entry;
    # API list order stays aligned for honest branding).
    if settings.deepseek_api_key.strip() and settings.pico_model_provider.strip().lower() != "kimi":
        default = settings.deepseek_model or DEFAULT_DEEPSEEK_MODEL
        known = list(KNOWN_DEEPSEEK_MODELS) + list(KNOWN_KIMI_MODELS)
    else:
        default = settings.kimi_model or settings.deepseek_model or DEFAULT_DEEPSEEK_MODEL
        known = list(KNOWN_KIMI_MODELS) + list(KNOWN_DEEPSEEK_MODELS)
    # Production allowlist (first entry = shell default) wins when set.
    allow = settings.allowed_model_list
    if allow:
        ids: list[str] = []
        for mid in allow:
            bare = _normalized_model(mid)
            if bare and bare not in ids:
                ids.append(bare)
    else:
        ids = []
        for mid in [default, *known, "pico-agent"]:
            if mid not in ids:
                ids.append(mid)
    # Pico UI exposes ONLY the two product modes (F4). Any legacy/raw SKU that
    # leaked in (deepseek-chat / deepseek-reasoner / kimi-* / pico-agent) is
    # filtered out — the product surface is exactly {pico-fast, pico-deep}.
    # This also makes /v1/models deterministic regardless of allowlist breadth.
    ids = [mid for mid in ids if _normalized_model(mid) in {"pico-fast", "pico-deep"}]
    if "pico-fast" not in ids:
        ids.insert(0, "pico-fast")
    if "pico-deep" not in ids:
        ids.insert(1 if "pico-fast" in ids else 0, "pico-deep")
    return {
        "object": "list",
        "data": [
            {
                "id": mid,
                "object": "model",
                "owned_by": owned_by_for_model(mid),
            }
            for mid in ids
        ],
    }


class ChatSteerRequest(BaseModel):
    text: str
    conversation_id: str | None = None


@router.post("/v1/chat/steer")
async def chat_steer(
    body: ChatSteerRequest,
    authorization: str | None = Header(default=None),
    x_conversation_id: str | None = Header(default=None, alias="X-Conversation-Id"),
    x_pico_membership_id: str | None = Header(default=None, alias="X-Pico-Membership-Id"),
    settings: Settings = Depends(get_settings),
):
    """Teacher speaks while this conversation's turn still runs (pico#1318).

    202: Pi takes it after the running step and changes course; nothing done is
    thrown away. 409: no live turn here — send it as a normal new message.
    """
    from pico_orchestrator.true_pi.steer import steer, turn_key

    principal = scope_proxy_principal(
        _principal_from_auth(authorization, settings), x_pico_membership_id
    )
    enforce_scope(principal, "ai:run")
    conversation_id = (x_conversation_id or body.conversation_id or "").strip()[:128]
    key = turn_key(principal.school_id, principal.membership_id, conversation_id)
    if not await steer(key, body.text[:4000]):
        return JSONResponse({"steered": False, "code": "steer.no_live_run"}, status_code=409)
    return JSONResponse({"steered": True}, status_code=202)


def _student_text_only(body: ChatCompletionRequest, raw: dict) -> bool:
    # Pydantic drops extra fields. Check tool/file inputs without rejecting
    # unrelated options sent by edu's shared chat client.
    tool_fields = ("functions", "function_call", "tool_choice", "tool_calls", "web_search")
    file_fields = ("files", "file_ids", "attachments", "image_urls")
    if (
        body.stream
        or body.tools
        or body.allowed_tools
        or raw.get("force_agent")
        or any(raw.get(key) for key in tool_fields + file_fields)
        or not body.messages
        or body.messages[-1].role != "user"
    ):
        return False
    for msg, original in zip(body.messages, raw["messages"], strict=True):
        if msg.role not in ("system", "user", "assistant") or original.keys() - {"role", "content"}:
            return False
        if isinstance(msg.content, list) and any(
            not isinstance(part, str)
            and not (isinstance(part, dict) and part.get("type") == "text")
            for part in msg.content
        ):
            return False
    return bool(_content_text(body.messages[-1].content).strip())


def _student_failure(status: int, usage: dict | None = None) -> JSONResponse:
    busy = status == 429
    error = {
        "code": "rate_limit" if busy else "student_unavailable",
        "message": "请求繁忙，请稍后再试。" if busy else "学生问答暂时不可用。",
    }
    return JSONResponse({"error": error, **({"usage": usage} if usage else {})}, status_code=status)


async def _student_chat(
    body: ChatCompletionRequest, principal: Principal, settings: Settings
) -> dict | JSONResponse:
    import re

    from app.usage_ledger import record_usage_event

    if body.model is not None and body.model != STUDENT_MODEL:
        raise HTTPException(422, detail="student chat requires " + STUDENT_MODEL)
    cfg = student_provider()
    if cfg is None:
        return _student_failure(503)
    try:
        rate = require_rate(kind="llm", model=cfg.model)
    except ChannelToolError as exc:
        logger.warning("student channel unavailable: %s", exc.code)
        return _student_failure(503)

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    status = 503
    parsed = None
    text = None
    try:
        with upstream.caller_scope(
            conversation_id=None,
            run_id=completion_id,
            membership_id=f"{principal.school_id}:{principal.membership_id}",
        ):
            result = await student_completion(
                cfg,
                _content_text(body.messages[-1].content),
                system=_client_system_from_messages(body.messages),
                history=_history_for_agent(body.messages, preserve_text=True),
                max_tokens=_effective_max_tokens(
                    body.max_tokens, settings.pico_run_short_max_tokens, json_only=True
                ),
            )
        parsed = parse_usage_blob(getattr(result, "usage", None))
        choices = getattr(result, "choices", None)
        if choices:
            text = getattr(getattr(choices[0], "message", None), "content", None)
            if (
                parsed
                and not parsed.get("estimated")
                and isinstance(text, str)
                # edu's parsePicoJsonObject handles fences and unescaped LaTeX.
                and re.fullmatch(
                    r"(?:```(?:json)?\s*)?(?:\{.*\}|\[.*\])(?:\s*```)?",
                    text.strip(),
                    re.IGNORECASE | re.DOTALL,
                )
            ):
                status = 200
    except upstream.UpstreamBusy as exc:
        logger.info("student queue full: %s", exc)
        return _student_failure(429)
    except APIStatusError as exc:
        logger.warning("student upstream HTTP %s", exc.status_code)
        status = 429 if exc.status_code == 429 else 503
        # The SDK's exc.body unwraps error, discarding its sibling usage.
        try:
            parsed = parse_usage_blob(exc.response.json())
        except ValueError:
            logger.warning("student upstream returned a non-JSON error")
    except (OpenAIError, TimeoutError, ValueError) as exc:
        logger.warning("student upstream unavailable: %s", type(exc).__name__)

    usage = {}
    if parsed and not parsed.get("estimated"):
        usage = {
            k: parsed[k]
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if k in parsed
        }
    extra = {"channel_id": rate.id, **usage_extra_bits(parsed)}
    if status != 200:
        extra.update(status="failed", http_status=status)
    row = await record_usage_event(
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        kind="llm",
        model=cfg.model,
        source="student",
        bill_to=payer_for(principal),
        entry=entry_of(principal),
        extra=extra,
        **usage,
    )
    if status != 200:
        return _student_failure(status, usage)
    if row is None:
        return _student_failure(503, usage)
    payload = _completion_payload(completion_id, int(time.time()), cfg.model, text, "stop")
    payload["usage"] = usage
    return payload


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    authorization: str | None = Header(default=None),
    x_conversation_id: str | None = Header(default=None, alias="X-Conversation-Id"),
    request_message_id: Annotated[str | None, Header(alias="X-Pico-Request-Message-Id")] = None,
    x_workspace_id: str | None = Header(default=None, alias="X-Workspace-Id"),
    x_pico_membership_id: str | None = Header(default=None, alias="X-Pico-Membership-Id"),
    x_pico_display_name: str | None = Header(default=None, alias="X-Pico-Display-Name"),
    x_pico_output: str | None = Header(default=None, alias="X-Pico-Output"),
    x_pico_plan: str | None = Header(default=None, alias="X-Pico-Plan"),
    settings: Settings = Depends(get_settings),
    request: Request = None,  # type: ignore[assignment]
):
    import re

    principal = _principal_from_auth(authorization, settings)
    if STUDENT_SCOPE in principal.scopes:
        if (
            not is_json_only_propose(None, output_header=x_pico_output)
            or _request_plan_on(body, x_pico_plan)
            or not _student_text_only(body, await request.json())
        ):
            raise HTTPException(403, detail="student chat requires non-streaming text-only JSON")
        return await _student_chat(body, principal, settings)
    from pico_orchestrator.vision import (
        conversation_images,
        last_user_images,
        merge_images,
    )

    turn_images = last_user_images(body.messages)
    from app.edu_files import images_from_native_pdf_parts

    turn_images = merge_images(turn_images, images_from_native_pdf_parts(body.messages))
    raw_for_user = _last_user_prompt(body.messages)
    m_user = re.search(r"【Pico-User:([^】]+)】", raw_for_user)
    marker_membership = m_user.group(1).strip() if m_user else None
    if principal.raw.get("proxy") and prompt_membership_conflicts_header(
        marker_membership, x_pico_membership_id
    ):
        raise HTTPException(status_code=403, detail="proxy membership mismatch")
    principal = scope_proxy_principal(principal, x_pico_membership_id)
    enforce_scope(principal, "ai:run")
    require_billed_identity(principal, settings)
    # Exam marking: own token, own switchable models, own ledger tag (pico#1379).
    enter_grading(principal.school_id if EXAM_GRADING_SCOPE in principal.scopes else None)
    try:
        require_rate(kind="llm", model=(body.model or "").strip() or "gpt-5.6-sol")
    except ChannelToolError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": exc.code, "message": str(exc.message)},
        ) from exc
    client_system = _client_system_from_messages(body.messages)
    edu_sidebar = _is_edu_sidebar_system(client_system)
    raw_prompt_with_skill = raw_for_user
    json_only = is_json_only_propose(raw_prompt_with_skill, output_header=x_pico_output)
    entry = entry_of(principal)
    from pico_orchestrator.skill_policy import (
        snapshot_for_skill,
        snapshot_from_prompt,
    )

    raw_prompt, skill_snapshot = snapshot_from_prompt(raw_prompt_with_skill)
    # Sidebar JSON callers such as sidebar.kb-ask use their own system prompt.
    trial_sidebar = edu_sidebar or (json_only and entry.startswith("sidebar."))
    trial_models = settings.rail_trial_model_set if trial_sidebar else frozenset()
    preferred_model = _model_preference_from_prompt(raw_prompt, trial_models=trial_models)
    trial_model = preferred_model if preferred_model in trial_models else None
    if trial_model is not None:
        from pico_orchestrator.brain_ha import long_session_models
        from pico_orchestrator.provider import (
            is_deepseek_model,
            is_gemini_model,
            is_openai_responses_model,
        )

        try:
            require_rate(kind="llm", model=trial_model)
        except ChannelToolError as exc:
            raise HTTPException(
                status_code=403,
                detail={"code": exc.code, "message": str(exc.message)},
            ) from exc
        if not (
            is_gemini_model(trial_model)
            or is_deepseek_model(trial_model)
            or is_openai_responses_model(trial_model)
        ):
            raise HTTPException(
                status_code=403,
                detail={"code": "rail_trial.unsupported_model_family", "message": "试用模型族未接线"},
            )
        if json_only and trial_model in long_session_models():
            raise HTTPException(
                status_code=403,
                detail={"code": "rail_trial.long_session_only", "message": "试用模型仅支持多轮会话"},
            )
    # Rail trials use the school's New API and its usage ledger. Otherwise
    # look up the teacher's endpoint once after the Principal is final (#1331).
    from app.auth import is_steward_public
    from app.model_endpoint import personal_provider_config_for

    if trial_model is not None or is_steward_public(principal):
        personal_cfg = None
    else:
        try:
            personal_cfg = await personal_provider_config_for(principal)
        except Exception as exc:
            # user_message_for_error is already a module-level import (top of
            # file) — re-importing it here would shadow that name as local
            # for this *entire* function (Python scoping), breaking the
            # other call sites below that expect the module-level one.
            # The teacher's saved row exists but is unusable (incomplete /
            # unsafe base_url / can't decrypt) — refuse the turn before any
            # model call, the same pre-flight shape as the allowance gate
            # below. No usage_events row is written, so there is nothing to
            # bill on either the school model or a personal row.
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "personal_endpoint.broken",
                    "message": user_message_for_error(str(exc)),
                },
            ) from exc

    def _bill_to_for_turn(p: Principal) -> str:
        return "personal" if personal_cfg is not None else payer_for(p)

    # #1042: teacher switches + today's allowance.
    # Gate only at turn start; a running turn is never cut.
    if _normalized_model(body.model) == "pico-deep":
        enforce_feature(principal, "deep")
    if body.metadata and not skill_snapshot:
        skill_snapshot = snapshot_for_skill(
            body.metadata.get("pico_skill_id")
            or body.metadata.get("skill_id")
            or body.metadata.get("skillId")
        )
    # Lesson-prep rail (edu-core#5685): Pi works in the box with its own hands only.
    box_turn = sidebar_box(edu_sidebar=edu_sidebar, json_only=json_only, entry=entry)
    thinking_override = _thinking_override(body.reasoning_effort)
    if trial_model and thinking_override is True:
        # Trials retain their named-level policy, but explicit none/off is universal.
        thinking_override = None
    direct_thinking = (
        False if trial_model else _direct_thinking(json_only=json_only, override=thinking_override)
    )
    native_files: list = []
    request_tools = _normalize_allowed_tools(body.allowed_tools)
    if request_tools is None:
        request_tools = _normalize_allowed_tools(body.tools)
    if box_turn:
        request_tools = []
    plan_on = _request_plan_on(body, x_pico_plan)
    conversation_id = _conversation_id_from(body, x_conversation_id)
    if box_turn:
        _require_box_turn(conversation_id, principal.membership_id)
    turn_images = merge_images(turn_images, conversation_images(conversation_id))
    workspace_id = _workspace_id_from(body, x_workspace_id)
    # T-HARNESS-SLIM: do not fetch prior titles to guess a delivery plan.
    # strip ledger markers from model-visible prompt; project instruction → system
    m_proj = re.search(r"【项目指令：([^】]+)】", raw_prompt)
    project_instruction = m_proj.group(1).strip() if m_proj else ""
    user_text = _strip_pico_markers(raw_prompt).strip() or raw_prompt
    raw_teacher_text, turn_attached_files = _last_user_teacher_input(body.messages)
    teacher_text = _strip_pico_markers(raw_teacher_text).strip()
    from pico_orchestrator.delivery_policy import (
        DELIVERY_BASIS_KEY,
        turn_input_files,
        turn_teacher_prompt,
    )

    turn_teacher_prompt.set(teacher_text)
    turn_input_files.set(turn_attached_files)
    delivery_basis = {
        "teacher_prompt": teacher_text,
        "input_files": list(turn_attached_files),
    }
    prompt = user_text
    # Left-page hands (edu-core#604): only a sidebar Pi turn whose page reported
    # affordances gets propose_page_mutation. json_only keeps its own envelope.
    page_affordances: list[dict[str, Any]] = []
    page_title = ""
    if edu_sidebar and not json_only and not box_turn:
        from pico_orchestrator.page_mutations import (
            affordances_from_request,
            page_title_from_request,
        )

        page_affordances = affordances_from_request(body.metadata, client_system, prompt)
        page_title = page_title_from_request(client_system)
    try:
        # Use the module-level session_factory. A local `from app.db import
        # session_factory` here makes it a cell of chat_completions; the
        # nested event_stream then NameErrors on edu sidebar (this import
        # is skipped) when the Pi path calls session_factory().
        from app.edu_school import (
            excerpts_for_conversation,
            inject_named_school_materials,
        )

        factory = session_factory()
        async with factory() as named_session:
            named_items = await excerpts_for_conversation(
                principal, conversation_id or "", named_session, settings
            )
            from app.edu_files import uploads_for_conversation

            upload_items = await uploads_for_conversation(
                named_session, principal, conversation_id or ""
            )
            from app.edu_files import (
                ensure_paperclip_pdf_pages,
                images_from_upload_rows,
                native_files_from_rows,
            )

            await ensure_paperclip_pdf_pages(
                named_session, principal, conversation_id or "", upload_items
            )
            native_files = await native_files_from_rows(
                named_session, list(upload_items) + list(named_items or [])
            )
            from pico_orchestrator.true_pi.runner import (
                remember_conversation_files,
                runner_enabled,
            )

            box_files: list[tuple[str, bytes]] = []
            if conversation_id and runner_enabled(principal.membership_id):
                # Workspace box reads every upload itself (card #1093).
                from app.edu_files import inline_workspace_files, workspace_files_from_rows

                box_files = await workspace_files_from_rows(named_session, list(upload_items))
                if box_turn:
                    box_files += inline_workspace_files(body.messages)
                remember_conversation_files(
                    principal.membership_id, conversation_id, box_files
                )
            turn_images = merge_images(
                turn_images,
                await images_from_upload_rows(named_session, upload_items),
            )
        extra_inputs: list[str] = list(turn_attached_files)
        if not edu_sidebar:
            for row in named_items or []:
                if isinstance(row, dict):
                    for key in ("title", "filename", "workspace_title"):
                        val = str(row.get(key) or "").strip()
                        if val:
                            extra_inputs.append(val)
            for row in upload_items or []:
                if isinstance(row, dict):
                    for key in ("attachment_name", "title", "filename", "workspace_title"):
                        val = str(row.get(key) or "").strip()
                        if val:
                            extra_inputs.append(val)
            prompt = inject_named_school_materials(prompt, named_items)
            from app.edu_files import inject_conversation_uploads

            prompt = inject_conversation_uploads(prompt, upload_items)
        for path_or_name, _raw in box_files:
            base = str(path_or_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
            if base:
                extra_inputs.append(base)
        merged_inputs = tuple(dict.fromkeys(extra_inputs))
        turn_input_files.set(merged_inputs)
        delivery_basis["input_files"] = list(merged_inputs)
    except Exception:
        if box_turn:
            # The draft + cw only reach attachments/ here: no box without them.
            raise
        logger.exception("named school materials inject failed")
    turn_images = merge_images(turn_images, conversation_images(conversation_id))
    # pico#1331「我的接口」看图: turn_images is fully merged by this point
    # (user message, native PDF pages, conversation memory, this turn's
    # uploads) — the exact set that will reach the model. personal_cfg may
    # drop back to None here (see _personal_cfg_for_images); every later use
    # of it (_bill_to_for_turn, personal_provider_scope(personal_cfg)) reads
    # this same closure variable, so the school fallback + normal billing
    # happen automatically with no extra branch in true_pi / pi_runtime.
    personal_cfg = _personal_cfg_for_images(personal_cfg, turn_images)
    max_chars = int(getattr(settings, "pico_chat_max_prompt_chars", 100000) or 100000)
    # Sidebar propose packs a whitelist JSON. Cap the asked field only; the
    # marker is explicit so this must not 400 a legal affordance table.
    length_basis = prompt
    if json_only:
        try:
            parsed_ask = json.loads(prompt)
            if isinstance(parsed_ask, dict) and parsed_ask.get("asked") is not None:
                length_basis = str(parsed_ask.get("asked") or "")
        except json.JSONDecodeError:
            length_basis = prompt
    if len(length_basis) > max_chars:
        # Explicit reject — never silent-truncate then execute (stage #260 A1).
        raise HTTPException(
            status_code=400,
            detail=(
                f"输入过长（{len(length_basis)} 字，上限 {max_chars} 字）。"
                "请缩短问题后重试；系统不会静默截断后继续执行。"
            ),
        )

    # LibreChat auto-title / auxiliary requests: answer without durable Task/Run.
    if _is_title_generation_request(prompt, body.messages):
        title = _synthetic_title_from_messages(body.messages, prompt)
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        model = body.model or "pico-agent"
        if body.stream:

            async def title_event_stream() -> AsyncIterator[bytes]:
                def chunk(delta: dict, *, finish: str | None = None) -> bytes:
                    return _sse_chunk(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": delta,
                                    "finish_reason": finish,
                                }
                            ],
                        }
                    ).encode()

                yield chunk({"role": "assistant"})
                if title:
                    yield chunk({"content": title})
                yield chunk({}, finish="stop")
                yield b"data: [DONE]\n\n"

            return StreamingResponse(
                title_event_stream(),
                media_type="text/event-stream",
                headers=dict(SSE_STREAM_HEADERS),
            )
        return _title_completion_payload(
            completion_id=completion_id,
            created=created,
            model=model,
            title=title,
            prompt=prompt,
        )

    # The endpoint is final after merging images. Synthetic titles start no turn.
    if personal_cfg is None:
        from app.usage_ledger import enforce_allowance

        try:
            await enforce_allowance(None, principal)
        except HTTPException as exc:
            # The OpenAI SDK reads error, while the sidebar reads detail.
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": exc.detail, "detail": exc.detail},
            )
    # The sidebar must not see the teacher's workbench cabinet.
    teacher_extra = (
        "" if edu_sidebar else await _day_use_system_block(principal, x_pico_display_name)
    )

    history = _history_for_agent(body.messages)
    # edu sidebar (附属标记) is chat, not delivery — never land files.
    # Routing does not guess min_artifacts / force_agent from the prompt.
    chat_only = _sidebar_chat_only(edu_sidebar=edu_sidebar, json_only=json_only)
    sidebar_system = client_system or None
    if chat_only:
        skill_snapshot = None
        delivery_plan = None
        if json_only and not sidebar_system:
            from pico_orchestrator.page_mutations import affordances_from_request

            # The summary/mutations shape is the sidebar propose contract only.
            # Header-only callers (exam grading) ask for their own JSON (#1195).
            if is_json_only_propose(raw_prompt_with_skill) or affordances_from_request(
                body.metadata, None, prompt
            ):
                sidebar_system = (
                    "只输出一个 JSON 对象，不要文件或 Markdown 解释："
                    '{"summary":"一句话","mutations":[{"affordanceId":"id","params":{},"label":"短标签"}]}'
                )
            else:
                sidebar_system = (
                    "只输出用户要求的那个 JSON，结构、字段照用户原样，"
                    "不要文件、不要 Markdown 代码块、不要另加外壳。"
                )
        if edu_sidebar:
            # json_only propose has affordances but no Pico tools: page hint only.
            sidebar_system = (
                f"{sidebar_system}\n{SIDEBAR_PROPOSE_HINT}"
                if sidebar_system
                else SIDEBAR_PROPOSE_HINT
            )
    else:
        skill_snapshot, delivery_plan = _resolve_skill_for_prompt(
            prompt,
            skill_snapshot,
            history=history,
        )
    model = (
        preferred_model
        or body.model
        or settings.deepseek_model
        or settings.kimi_model
        or "pico-fast"
    )
    if trial_model is None:
        # Skill/tool path: preserve explicit dual-mode choice (pico-fast keeps thinking
        # off + tight budget; pico-deep keeps thinking on + breaker). Only remap
        # legacy agent SKUs / unknown ids onto pico-deep when a skill was hung.
        if skill_snapshot and skill_snapshot.get("tools"):
            low = str(model or "").strip().lower()
            if low not in {"pico-fast", "pico-deep"}:
                model = "pico-deep"
        # Residual LibreChat prefs may still say kimi-k2.x after product default
        # moved to DeepSeek. Remount onto the product brain when Kimi is not in the
        # production allowlist so default-path chat does not 400.
        model = _coerce_default_model(model, settings)
        _assert_model_allowed(model, settings)
    # Direct model = short tier; pico-agent = delivery tier for token ceiling.
    # json_only must not enter pi-agent even when the SKU is pico-fast.
    use_direct = _use_direct_model(
        model, chat_only=chat_only, edu_sidebar=edu_sidebar, json_only=json_only
    )
    if native_files and not json_only:
        use_direct = False
    # pico#1502: grading ticket asking for pico-ocr-verify always runs direct, even without X-Pico-Output.
    verify_direct = (
        EXAM_GRADING_SCOPE in principal.scopes
        and _normalized_model(model).lower() == "pico-ocr-verify"
    )
    if verify_direct:
        use_direct = True
    mark_turn_writers(
        _turn_has_tools(
            use_direct=use_direct,
            skill_snapshot=skill_snapshot,
            request_tools=request_tools,
            membership_id=principal.membership_id,
        )
    )
    if (use_direct or trial_model is not None) and turn_images and personal_cfg is None:
        # pico#1331: when personal_cfg is still set here, turn_images is
        # already known-compatible with it (the vision check right after
        # turn_images was finalized above nulls personal_cfg back to school
        # otherwise) — direct_accepts_images() only knows about the school
        # model id and must not 400 a personal model it never resolves.
        from pico_orchestrator.provider import direct_accepts_images
        from pico_orchestrator.vision import model_accepts_image

        accepts_images = (
            model_accepts_image(trial_model) if trial_model else direct_accepts_images(model)
        )
        if not accepts_images:
            # Never answer an image question without the image (#1195).
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "images_unsupported",
                    "message": "这一档读不了图，图片没有发出；请换一档再发。",
                },
            )
    token_ceiling = (
        settings.pico_run_short_max_tokens if use_direct else settings.pico_run_max_tokens
    )
    effective_max_tokens = _effective_max_tokens(
        body.max_tokens, token_ceiling, json_only=json_only, thinking=thinking_override is True
    )
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    async def _finish_agent_turn(run_id: str, task_id: str, result: RunResult) -> str | None:
        """Apply the ledger outcome and return the code for machine fields only."""
        empty_response_reclassified = False
        if (
            result.status == "succeeded"
            and not (result.final_text or "").strip()
            and not result.page_mutations
            and not result.change_proposal
            and not result.proposal_call
        ):
            from app.run_service import run_has_deliverable

            async with session_factory()() as session:
                if not await run_has_deliverable(session, run_id):
                    result.status, result.error = "failed", EMPTY_RESPONSE_ERROR
                    result.final_text, result.code = "", "pi.empty_response"
                    empty_response_reclassified = True
        claimed: dict[str, bool] = {}
        failed_status_event = (
            {
                "status": "failed",
                "code": "pi.empty_response",
                "reason": result.error,
                "runtime": "fail-closed",
            }
            if empty_response_reclassified
            else None
        )
        run = await _finalize_run(
            run_id,
            status=result.status,
            error=result.error,
            final_text=result.final_text,
            task_id=task_id,
            user_prompt=prompt,
            display_prompt=user_text,
            change_proposal=getattr(result, "change_proposal", None),
            token_usage=getattr(result, "token_usage", None),
            bill_to=_bill_to_for_turn(principal),
            failed_status_event=failed_status_event,
            claimed_out=claimed,
        )
        if run is not None:
            if not claimed.get("won") or result.status != run.status:
                result.code = None
            result.status, result.error = run.status, run.error
        if result.status != "failed":
            return None
        code = result.code
        if not code:
            # Hosted Pi records the code on run.status but omits it from RunResult.
            from sqlalchemy import func, select

            from app.db import EventRow

            async with session_factory()() as session:
                code = await session.scalar(
                    select(func.json_extract(EventRow.payload_json, "$.code"))
                    .where(
                        EventRow.run_id == run_id,
                        EventRow.type == "run.status",
                        func.json_extract(EventRow.payload_json, "$.status") == "failed",
                    )
                    .order_by(EventRow.seq.desc())
                    .limit(1)
                )
        return "timeout" if is_wall_timeout_code(code, result.error) else code

    async def _sidebar_web_receipt(run_id: str) -> dict[str, Any]:
        if not edu_sidebar or box_turn:
            return {}
        from pico_orchestrator.web_tools import collect_web_hits
        from sqlalchemy import select

        from app.db import EventRow

        async with session_factory()() as session:
            rows = await session.scalars(
                select(EventRow.payload_json)
                .where(EventRow.run_id == run_id, EventRow.type == "search.sources")
                .order_by(EventRow.seq)
            )
            hits = collect_web_hits([json.loads(raw) for raw in rows])
        return {"pico_web_search": shape_web_hits(hits)} if hits else {}

    # Direct Kimi (or DeepSeek) for non-agent models — real HTTPS API, not mock
    if not body.stream:
        replay_key: str | None = None
        web_receipt: dict[str, Any] = {}

        def _reply(
            text: str,
            finish: str | None,
            usage_blob: Any,
            mutations: Any,
            proposal_call: Any = None,
        ) -> dict[str, Any]:
            payload = _completion_payload(completion_id, created, model, text, finish or "stop")
            usage = _compat_usage_payload(prompt, text, usage_blob)
            if usage:
                payload["usage"] = usage
            payload.update(web_receipt)
            envelope = _mutations_envelope(page_affordances, mutations, proposal_call)
            if envelope:
                payload.update(envelope)
            if (
                replay_key
                and payload["choices"][0]["finish_reason"] == "stop"
                and json_only_replay.holds_json(text)
            ):
                json_only_replay.put(replay_key, payload)
            return payload

        if use_direct:
            system = (
                client_system
                if verify_direct and client_system
                else (
                    sidebar_system
                    if (json_only or edu_sidebar) and sidebar_system
                    else (
                        "你是 Pico，面向学校场景的 AI 助手。"
                        "回答准确、结构清晰；需要分点时用简洁列表；中文优先。"
                        "不要编造不存在的学校数据。"
                        "若用户要求创建或生成纯文本文件（如 hello.txt），请在回复中用代码块输出完整内容，"
                        "格式为 ```file:文件名 换行 正文 换行```；中文说明可附在代码块外。"
                        "禁止用代码块或改后缀冒充 .html / .docx / .pptx；此类交付须走专用生成工具路径。"
                    )
                )
            )
            if project_instruction:
                system = system + "\n【项目约束】" + project_instruction
            delivery_instr = _instruction_with_delivery(
                skill_snapshot, prompt, delivery_plan
            )
            if delivery_instr:
                system = system + "\n" + delivery_instr
            if teacher_extra:
                system = system + "\n\n" + teacher_extra
            # #1204: edu's steward re-sends the same JSON envelope; replay the
            # last answer. Header-only json_only (exam grading) re-runs on purpose.
            if (
                is_json_only_propose(raw_prompt_with_skill)
                and not turn_images
                and not native_files
            ):
                replay_key = json_only_replay.replay_key(
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                    model=model,
                    system=system,
                    history=history,
                    prompt=prompt,
                    max_tokens=effective_max_tokens,
                    thinking=direct_thinking,
                    affordances=page_affordances,
                )
                replayed = json_only_replay.get(replay_key)
                if replayed is not None:
                    return JSONResponse(replayed, headers={"X-Pico-Replay": "1"})
                joined = await _join_running(request, json_only_replay.running(replay_key))
                if joined is not None:
                    return joined
        if not use_direct:
            await _supersede_active_turns(principal, conversation_id)
        task_id, run_id = await _ledger_task_run(
            principal=principal,
            prompt=prompt,
            model=model,
            conversation_id=conversation_id,
            workspace_id=workspace_id,
            skill_snapshot=skill_snapshot,
            request_message_id=request_message_id,
            delivery_basis=delivery_basis,
        )
        if use_direct:
            from pico_orchestrator.provider import stream_chat

            from app.run_service import _track_inflight

            direct_usage: dict[str, Any] = {}
            direct_finish: dict[str, Any] = {}

            async def _direct_text() -> str:
                parts: list[str] = []
                with upstream.caller_scope(
                    conversation_id=conversation_id, run_id=run_id, membership_id=principal.membership_id
                ):
                    async for piece in stream_chat(
                        prompt,
                        max_tokens=effective_max_tokens,
                        history=history,
                        system=system,
                        model=model,
                        backend_model=trial_model,
                        thinking=direct_thinking,
                        effort=None if trial_model else body.reasoning_effort,
                        usage_out=direct_usage,
                        finish_out=direct_finish,
                        images=turn_images,
                    ):
                        if piece:
                            parts.append(piece)
                return "".join(parts)

            async def _direct_reply() -> dict[str, Any] | Response:
                try:
                    text = await _direct_text()
                except asyncio.CancelledError:
                    await _finalize_run(
                        run_id,
                        status="cancelled",
                        error="client disconnected",
                        task_id=task_id,
                        token_usage=direct_usage or None,
                        bill_to=_bill_to_for_turn(principal),
                    )
                    raise
                except Exception as e:  # noqa: BLE001
                    text, error = "", direct_error(e)
                else:
                    error = _direct_output_error(
                        text,
                        direct_finish.get("finish_reason"),
                        direct_usage,
                        effective_max_tokens,
                    )
                status = "failed" if error is not None else "succeeded"
                run = await _finalize_run(
                    run_id,
                    status=status,
                    error=error,
                    final_text=text,
                    task_id=task_id,
                    user_prompt=prompt,
                    display_prompt=user_text,
                    token_usage=direct_usage or None,
                    bill_to=_bill_to_for_turn(principal),
                    backend_model=direct_finish.get("model"),
                )
                if run is not None:
                    status, error = run.status, run.error
                if status != "succeeded":
                    return _failure_response(error, status=status, run_id=run_id)
                return _reply(text, direct_finish.get("finish_reason"), direct_usage, None)

            # pico#1331: the task copies the contextvar at creation time, so
            # the scope only needs to wrap this call, not the later await.
            with personal_provider_scope(personal_cfg):
                work = asyncio.create_task(_direct_reply())
            _track_inflight(work)
            if replay_key is not None:
                json_only_replay.track(replay_key, work)
            if await _client_gone_first(request, work, run_id, keep=replay_key is not None):
                return Response(status_code=499)
            return work.result()
        else:
            # pico#1331: the task copies the contextvar at creation time, so
            # the scope only needs to wrap this call, not the later await.
            with personal_provider_scope(personal_cfg):
                work = asyncio.create_task(_run_and_collect(
                    prompt,
                    principal,
                    settings,
                    run_id=run_id,
                    model=model,
                    trial_model=trial_model,
                    history=history,
                    skill_snapshot=skill_snapshot,
                    delivery_plan=delivery_plan,
                    allowed_tools=request_tools,
                    system_prompt=client_system if edu_sidebar else "",
                    conversation_id=conversation_id,
                    images=turn_images,
                    day_use=teacher_extra,
                    plan_on=plan_on,
                    native_files=native_files,
                    edu_sidebar=edu_sidebar,
                    box_turn=box_turn,
                    page_affordances=page_affordances,
                    page_title=page_title,
                    thinking_override=thinking_override,
                    reasoning_effort=body.reasoning_effort,
                ))
            if await _client_gone_first(request, work, run_id, grace=_CLIENT_GONE_GRACE_S):
                gone = None
                if work.done() and not work.cancelled() and work.exception() is None:
                    gone = work.result()
                await _finalize_run(
                    run_id,
                    status="cancelled",
                    error="client disconnected",
                    task_id=task_id,
                    token_usage=getattr(gone, "token_usage", None),
                    bill_to=_bill_to_for_turn(principal),
                )
                return Response(status_code=499)
            try:
                result = work.result()
            except Exception as e:  # noqa: BLE001
                result = RunResult(status="failed", final_text="", error=str(e))
            machine_code = await _finish_agent_turn(run_id, task_id, result)
            text = result.final_text or ""
            if result.status != "succeeded":
                return _failure_response(
                    result.error,
                    status=result.status,
                    run_id=run_id,
                    run_code=result.code,
                    machine_code=machine_code,
                )
            web_receipt = await _sidebar_web_receipt(run_id)
        return _reply(
            text,
            None,
            getattr(result, "token_usage", None),
            getattr(result, "page_mutations", None),
            getattr(result, "proposal_call", None),
        )

    async def event_stream() -> AsyncIterator[bytes]:
        def chunk(
            delta: dict,
            *,
            finish: str | None = None,
            usage: dict | None = None,
            extra: dict[str, Any] | None = None,
        ) -> bytes:
            body: dict[str, Any] = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish,
                    }
                ],
            }
            if usage:
                body["usage"] = usage
            if extra:
                body.update(extra)
            return _sse_chunk(body).encode()

        seen_retries = 0

        def retry_frames(run_id: str | None) -> list[bytes]:
            nonlocal seen_retries
            notices = upstream.retry_notices(run_id)
            fresh = notices[seen_retries:]
            seen_retries = len(notices)
            return [
                chunk(
                    {},
                    extra={
                        "pico_retry": {
                            "attempt": notice.attempt,
                            "wait_s": notice.wait_s,
                        }
                    },
                )
                for notice in fresh
            ]

        async def with_retry_frames(
            agen: AsyncIterator[Any], run_id: str | None
        ) -> AsyncIterator[tuple[str, Any]]:
            it = agen.__aiter__()
            nxt = asyncio.create_task(it.__anext__())
            try:
                while True:
                    done, _ = await asyncio.wait({nxt}, timeout=SSE_IDLE_POLL_SECONDS)
                    # A single read can schedule several retries and then yield, fail or end.
                    # Drain them on every wake-up before result() exposes that outcome.
                    for frame in retry_frames(run_id):
                        yield "frame", frame
                    if not done:
                        continue
                    try:
                        item = nxt.result()
                    except StopAsyncIteration:  # swallow-ok: async iterator ended normally
                        return
                    yield "piece", item
                    nxt = asyncio.create_task(it.__anext__())
            finally:
                if not nxt.done():
                    nxt.cancel()
                    with suppress(BaseException):  # swallow-ok: closing reader ignores cancelled iteration
                        await nxt

        yield chunk({"role": "assistant"})

        # Direct model (moonshot/deepseek/*) → real token stream (GPT-like handfeel)
        use_direct = _use_direct_model(
            model, chat_only=chat_only, edu_sidebar=edu_sidebar, json_only=json_only
        )
        if native_files and not json_only:
            use_direct = False
        if verify_direct:
            use_direct = True
        mark_turn_writers(
            _turn_has_tools(
                use_direct=use_direct,
                skill_snapshot=skill_snapshot,
                request_tools=request_tools,
                membership_id=principal.membership_id,
            )
        )
        if use_direct:
            from pico_orchestrator.provider import stream_chat

            task_id, run_id = await _ledger_task_run(
                principal=principal,
                prompt=prompt,
                model=model,
                conversation_id=conversation_id,
                workspace_id=workspace_id,
                skill_snapshot=skill_snapshot,
                request_message_id=request_message_id,
                delivery_basis=delivery_basis,
            )
            system = (
                client_system
                if verify_direct and client_system
                else (
                    sidebar_system
                    if (json_only or edu_sidebar) and sidebar_system
                    else (
                        "你是 Pico，面向学校场景的 AI 助手。"
                        "回答准确、结构清晰；需要分点时用简洁列表；中文优先。"
                        "不要编造不存在的学校数据。"
                        "若用户要求创建或生成纯文本文件（如 hello.txt），请在回复中用代码块输出完整内容，"
                        "格式为 ```file:文件名 换行 正文 换行```；中文说明可附在代码块外。"
                        "禁止用代码块或改后缀冒充 .html / .docx / .pptx；此类交付须走专用生成工具路径。"
                    )
                )
            )
            if project_instruction:
                system = system + "\n【项目约束】" + project_instruction
            delivery_instr = _instruction_with_delivery(
                skill_snapshot, prompt, delivery_plan
            )
            if delivery_instr:
                system = system + "\n" + delivery_instr
            if teacher_extra:
                system = system + "\n\n" + teacher_extra
            parts: list[str] = []
            stream_usage: dict[str, Any] = {}
            stream_finish: dict[str, Any] = {}
            finalized = False
            try:
                # pico#1331: this loop runs inline (no asyncio.create_task),
                # so the scope must stay open for the whole iteration — a
                # generator's body only runs during __anext__, not at
                # creation, and contextvars follow the current task's live
                # scope, not the generator object.
                with (
                    personal_provider_scope(personal_cfg),
                    upstream.caller_scope(
                        conversation_id=conversation_id, run_id=run_id, membership_id=principal.membership_id
                    ),
                ):
                    async for kind, piece in with_retry_frames(
                        iter_with_idle_ticks(
                            stream_chat(
                                prompt,
                                max_tokens=effective_max_tokens,
                                history=history,
                                system=system,
                                model=model,
                                backend_model=trial_model,
                                thinking=direct_thinking,
                                effort=None if trial_model else body.reasoning_effort,
                                usage_out=stream_usage,
                                finish_out=stream_finish,
                                images=turn_images,
                            )
                        ),
                        run_id,
                    ):
                        if kind == "frame":
                            yield piece
                            continue
                        if piece is None:
                            yield SSE_COMMENT_KEEPALIVE
                            continue
                        if piece:
                            if not parts and isinstance(response, _JsonOnlyStream):
                                response.first_status = 200
                            parts.append(piece)
                            yield chunk({"content": piece})
                text = "".join(parts)
                empty_error = _direct_output_error(
                    text,
                    stream_finish.get("finish_reason"),
                    stream_usage,
                    effective_max_tokens,
                )
                run = await _finalize_run(
                    run_id,
                    status="failed" if empty_error else "succeeded",
                    error=empty_error,
                    final_text=text,
                    task_id=task_id,
                    user_prompt=prompt,
                    display_prompt=user_text,
                    token_usage=stream_usage or None,
                    bill_to=_bill_to_for_turn(principal),
                    backend_model=stream_finish.get("model"),
                )
                finalized = True
            except Exception as e:  # noqa: BLE001
                run = await _finalize_run(
                    run_id,
                    status="failed",
                    error=direct_error(e),
                    task_id=task_id,
                    token_usage=stream_usage or None,
                    bill_to=_bill_to_for_turn(principal),
                    backend_model=stream_finish.get("model"),
                )
                finalized = True
            finally:
                if not finalized:
                    await asyncio.shield(
                        _finalize_run(
                            run_id,
                            status="cancelled",
                            error="stream disconnected",
                            task_id=task_id,
                            bill_to=_bill_to_for_turn(principal),
                        )
                    )
            if run is not None and run.status == "failed":
                if not parts and isinstance(response, _JsonOnlyStream):
                    http, code, _ = _failure_code(run.error, status=run.status)
                    response.first_status = http if code == "channel_closed" else 200
                yield chunk(
                    {"content": f"【错误】{_failure_message(run.error)}"},
                    extra=_pico_error_extra(run.error, status=run.status),
                )
            yield chunk(
                {},
                finish=stream_finish.get("finish_reason") or "stop",
                usage=_compat_usage_payload(prompt, "".join(parts), stream_usage or None),
            )
            yield b"data: [DONE]\n\n"
            return

        # pico-agent: progressive deltas from agent loop (not wait-then-fake-chunk)
        from pico_orchestrator.runtime import run_agent_runtime

        from app.db import init_db

        await init_db()
        await _supersede_active_turns(principal, conversation_id)
        factory = session_factory()
        task_id = new_id()
        run_id = new_id()
        async with factory() as session:
            session.add(
                TaskRow(
                    id=task_id,
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                    title=prompt[:80],
                    conversation_id=conversation_id,
                    workspace_id=workspace_id,
                    source=_chat_task_source(principal),
                )
            )
            from app.db import _utcnow

            initial_usage: dict[str, Any] = {DELIVERY_BASIS_KEY: delivery_basis}
            if skill_snapshot:
                initial_usage["skill_snapshot"] = skill_snapshot
            session.add(
                RunRow(
                    id=run_id,
                    task_id=task_id,
                    status="running",
                    prompt=prompt,
                    model=model,
                    request_message_id=request_message_id,
                    started_at=_utcnow(),
                    token_usage_json=json.dumps(initial_usage, ensure_ascii=False),
                )
            )
            await session.commit()

        q: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        detach = settings.pico_run_detach_on_disconnect and not edu_sidebar
        runtime_label: str | None = None

        async def _deliverable() -> bool:
            try:
                async with factory() as session:
                    from app.run_service import run_has_deliverable

                    return await run_has_deliverable(session, run_id)
            except Exception:  # noqa: BLE001 — stream path stays up
                return False

        async def emit(event_type: str, payload: dict[str, Any]) -> None:
            nonlocal runtime_label
            if event_type == "run.status":
                runtime_label = payload.get("runtime", runtime_label)
            if event_type == "thinking.delta":
                # Token-level thoughts: stream only. Do not flood the ledger.
                text = str(payload.get("text") or "")
                if text:
                    await q.put(("think", text))
                return
            if event_type == "message.stream":
                # Official Pi text_delta. Stream only — token ledger flood
                # is the OOM we already banned on message_update.
                text = str(payload.get("text") or "")
                if text:
                    await q.put(("progress" if box_turn else "delta", text))
                return
            async with factory() as session:
                if event_type == "run.usage":
                    # A paid call's usage must commit before cancellation leaves emit.
                    write_task = asyncio.create_task(
                        append_event(session, run_id, event_type, payload)
                    )
                    try:
                        await asyncio.shield(write_task)
                    except asyncio.CancelledError:
                        while not write_task.done():
                            with suppress(asyncio.CancelledError):
                                await asyncio.shield(write_task)
                        write_task.result()
                        raise
                else:
                    await append_event(session, run_id, event_type, payload)
                # Checkpoint survives client detach (package B).
                if event_type == "tool.result":
                    tool_name = payload.get("name") or payload.get("tool") or "tool"
                    await append_event(
                        session,
                        run_id,
                        "run.checkpoint",
                        {
                            "kind": "tool.result",
                            "tool": tool_name,
                            "summary": str(
                                payload.get("summary") or payload.get("ok") or ""
                            )[:200],
                        },
                    )
            if event_type == "message.delta":
                text = str(payload.get("text") or "")
                if text and not payload.get("ledger_only"):
                    # Box turn: talk between tool calls is the work line; the
                    # answer is final_text at done (edu-core#5685).
                    await q.put(("progress" if box_turn else "delta", text))
            elif event_type == "run.steer":
                # pico#1318: a thought marks the turn; the workbench then opens a
                # fresh text part below the teacher's interjection.
                await q.put(("think", f"\n收到插话：{payload.get('text') or ''}\n"))
            elif event_type in {
                "compaction.begin",
                "compaction.end",
                "compaction.failed",
                "ui.prompt.begin",
                "ui.prompt.end",
            }:
                # Process chrome only. 在整理上文 / 已压缩 / 在等你选 must not become the bubble.
                text = str(payload.get("text") or "").strip()
                if not text:
                    text = {
                        "compaction.begin": "在整理上文",
                        "compaction.end": "已压缩",
                        "compaction.failed": "压缩失败",
                        "ui.prompt.begin": "在等你选",
                        "ui.prompt.end": "已选",
                    }.get(event_type, "")
                if text:
                    await q.put(("status", f"{text}\n"))
            elif event_type == "page.action":
                await q.put(("page_action", {"run_id": run_id, **payload}))
            elif event_type == "plan.progress":
                from pico_orchestrator.human_package import public_progress_delta

                # Process chrome only, like 在等你选: one line per tick must not pile up in the bubble.
                text = public_progress_delta(payload)
                if text:
                    await q.put(("status", f"{text}\n"))
            elif event_type == "agent.step" and payload.get("phase") == "model":
                # G2: user main channel stays human-package only.
                # Tool/step process lives in ledger + ResultPanel timeline, not bubble.
                if payload.get("step") == 1:
                    await q.put(("status", "正在准备…\n"))
            elif event_type == "tool.call":
                # Workbench: ledger + TaskRunBar. Sidebar rail has neither —
                # process must ride content so the model can keep looping.
                if edu_sidebar:
                    from pico_orchestrator.workbench_progress import (
                        sidebar_progress_delta,
                    )

                    text = sidebar_progress_delta(event_type, payload)
                    if text:
                        await q.put(_sidebar_step(text, box_turn=box_turn))
            elif event_type == "tool.result":
                if edu_sidebar:
                    from pico_orchestrator.workbench_progress import (
                        sidebar_progress_delta,
                    )

                    text = sidebar_progress_delta(event_type, payload)
                    if text:
                        await q.put(_sidebar_step(text, box_turn=box_turn))
            elif event_type == "run.heartbeat":
                elapsed = payload.get("elapsed_seconds")
                if elapsed is not None:
                    await q.put(("status", f"\n仍在处理…（已用时 {elapsed}s）\n"))
                else:
                    await q.put(("status", "\n仍在处理…\n"))
            elif event_type == "run.checkpoint":
                # Checkpoint is engineer state — do not spam the user bubble.
                pass

        async def is_cancelled() -> bool:
            async with factory() as session:
                run = await session.get(RunRow, run_id)
                return bool(run and (run.cancel_requested or run.status == "cancelled"))

        async def run() -> None:
            runtime_task: asyncio.Task[Any] | None = None
            true_pi_selected = False
            result = None
            try:
                from app.artifact_store import LedgerArtifactStore

                # Detach-on mode uses durable wall so leave-and-return jobs can exceed 900s.
                skill_instr = _instruction_with_delivery(
                    skill_snapshot, prompt, delivery_plan
                )
                if detach:
                    caps = settings.durable_run_caps(
                        allowed_tools=_resolve_allowed_tools(skill_snapshot, request_tools),
                        skill_instruction=skill_instr,
                    )
                else:
                    caps = settings.delivery_run_caps(
                        allowed_tools=_resolve_allowed_tools(skill_snapshot, request_tools),
                        skill_instruction=skill_instr,
                    )
                # Stream path must apply the same dual-mode policy as non-stream.
                caps = _caps_with_dual_mode(caps, model, trial_model=trial_model)
                caps = _caps_with_request_thinking(caps, thinking_override, body.reasoning_effort)
                caps = _caps_with_sidebar(caps, edu_sidebar=edu_sidebar, box_turn=box_turn)
                caps = _caps_with_plan(caps, plan_on)
                caps = _caps_with_images(caps, turn_images)
                # Stream path must apply the same landing min as non-stream.
                caps = _caps_with_landing_min(caps, delivery_plan, skill_snapshot)
                if edu_sidebar and client_system:
                    from dataclasses import replace as _dc_replace_sys_stream

                    caps = _dc_replace_sys_stream(caps, system_prompt=client_system)
                caps = _caps_with_page_hands(caps, page_affordances, page_title)
                caps = await _caps_with_turn(caps, principal, conversation_id)
                if teacher_extra:
                    from dataclasses import replace as _dc_replace_day_stream

                    caps = _dc_replace_day_stream(caps, day_use=teacher_extra)
                from app import run_resume

                await run_resume.save_spec(
                    run_id,
                    run_resume.build_spec(
                        caps=caps,
                        principal=principal,
                        conversation_id=conversation_id,
                        task_id=task_id,
                    ),
                )
                from pico_orchestrator.true_pi.runner import runner_enabled

                # Keep preparation drainable until the resume spec is durable.
                if conversation_id and runner_enabled(principal.membership_id):
                    _track_inflight(bg_task, cancel_on_shutdown=True)
                if skill_snapshot:
                    await emit("skill.snapshot", skill_snapshot)
                if delivery_plan is not None and getattr(
                    delivery_plan, "engineering", False
                ):
                    await emit(
                        "delivery.plan",
                        {
                            "multi_deliverable": delivery_plan.multi_deliverable,
                            "pipeline": delivery_plan.pipeline,
                            "revision": delivery_plan.revision,
                            "runnable_html": delivery_plan.runnable_html,
                            "min_artifacts": delivery_plan.min_artifacts,
                            "implicit_package": bool(
                                getattr(delivery_plan, "implicit_package", False)
                            ),
                            "structure_item_count": int(
                                getattr(delivery_plan, "structure_item_count", 0) or 0
                            ),
                            "prior_artifact_count": int(
                                getattr(delivery_plan, "prior_artifact_count", 0) or 0
                            ),
                        },
                    )
                await emit(
                    "run.durable",
                    {
                        "detach_on_disconnect": detach,
                        "max_seconds": caps.max_seconds,
                        "policy": "client_is_subscriber",
                    },
                )
                from pico_orchestrator.llm_file_pass import remember_turn_files

                remember_turn_files(run_id, native_files)
                if getattr(run_agent_runtime, "__wrapped__", run_agent_runtime).__module__ == (
                    "pico_orchestrator.runtime"
                ):
                    from pico_orchestrator import runtime as orch_runtime
                    from pico_orchestrator.true_pi.config import (
                        should_use_true_pi,
                        true_pi_available,
                    )

                    # run.status may still be buffered before the first model output.
                    true_pi_selected = (
                        orch_runtime._PI_IMPL is None
                        and orch_runtime.should_use_pi_agent(
                            use_pi_agent=settings.pico_pi_agent_runtime,
                            school_id=principal.school_id,
                            membership_id=principal.membership_id,
                            canary_principals=settings.pi_agent_canary_principal_set,
                            pi_agent_allow_all=settings.pi_agent_default_all,
                        )
                        and should_use_true_pi(
                            school_id=principal.school_id,
                            membership_id=principal.membership_id,
                        )
                        and true_pi_available()
                    )
                runtime_work = run_agent_runtime(
                    use_pi_agent=settings.pico_pi_agent_runtime,
                    pi_agent_canary_principals=settings.pi_agent_canary_principal_set,
                    pi_agent_allow_all=settings.pi_agent_default_all,
                    use_kimi_agent=settings.legacy_kimi_enabled,
                    kimi_agent_canary_principals=(
                        settings.kimi_agent_canary_principal_set
                    ),
                    kimi_agent_allow_all=settings.kimi_agent_default_all,
                    legacy_agent_loop_emergency=settings.pico_legacy_agent_loop_emergency,
                    prompt=prompt,
                    principal=principal,
                    emit=emit,
                    is_cancelled=is_cancelled,
                    caps=caps,
                    history=history,
                    artifact_store=LedgerArtifactStore(
                        factory,
                        task_id=task_id,
                        run_id=run_id,
                        conversation_id=conversation_id,
                    ),
                    conversation_id=conversation_id,
                    persist_pi_session=True,
                    run_id=run_id,
                )
                if detach:
                    result = await runtime_work
                else:
                    # True Pi aborts on the committed flag and returns full usage
                    # after closing its workspace. Hosted/Kimi need task cancellation
                    # to interrupt an in-flight model/tool call.
                    runtime_task = asyncio.create_task(runtime_work)
                    result = await asyncio.shield(runtime_task)
                if result.status == "failed" and await run_resume.should_defer_to_reconcile(run_id):
                    return
                machine_code = await _finish_agent_turn(run_id, task_id, result)
                await q.put(("done", (result, machine_code)))
            except asyncio.CancelledError:
                # Stream disconnect / explicit stop / shutdown drain cancels this task.
                from pico_orchestrator.true_pi.config import HOSTED_RUNTIME_LABEL, RUNTIME_LABEL

                from app import run_resume

                if runtime_task is not None:
                    is_true_pi = runtime_label == RUNTIME_LABEL or (
                        runtime_label is None and true_pi_selected
                    )
                    stop_checked = False
                    while not runtime_task.done():
                        with suppress(asyncio.CancelledError):
                            if not stop_checked:
                                if not is_true_pi or not await is_cancelled():
                                    # Interrupt execution once; later cancels only end this wait.
                                    runtime_task.cancel()
                                stop_checked = True
                            await asyncio.shield(runtime_task)
                    if not runtime_task.cancelled():
                        result = runtime_task.result()
                if await run_resume.should_defer_to_reconcile(run_id):
                    raise
                token_usage = getattr(result, "token_usage", None)
                if not token_usage:
                    from app.usage_ledger import _spent_usage_so_far

                    async with factory() as session:
                        token_usage = await _spent_usage_so_far(session, run_id)
                        if runtime_label == HOSTED_RUNTIME_LABEL:
                            from pico_orchestrator.usage_parse import add_usage
                            from sqlalchemy import select

                            from app.db import EventRow

                            # Hosted records each paid call before starting its tools.
                            rows = await session.scalars(
                                select(EventRow.payload_json).where(
                                    EventRow.run_id == run_id, EventRow.type == "run.usage"
                                ).order_by(EventRow.seq)
                            )
                            for raw in rows:
                                token_usage = add_usage(token_usage, json.loads(raw))
                        elif runtime_label == "kimi-agent" and not token_usage:
                            from pico_orchestrator.usage_parse import add_usage
                            from sqlalchemy import select

                            from app.db import EventRow

                            # Kimi stores run totals on each step's usage event.
                            rows = await session.scalars(
                                select(EventRow.payload_json).where(
                                    EventRow.run_id == run_id, EventRow.type == "run.usage"
                                ).order_by(EventRow.seq.desc())
                            )
                            for raw in rows:
                                usage = json.loads(raw)
                                if "cumulative_total_tokens" in usage:
                                    token_usage = add_usage(None, {
                                        "input_tokens": usage.get("cumulative_input_tokens"),
                                        "output_tokens": usage.get("cumulative_output_tokens"),
                                        "total_tokens": usage.get("cumulative_total_tokens"),
                                        "cached_tokens": usage.get("cumulative_input_cache_read"),
                                        "cache_write_tokens": usage.get(
                                            "cumulative_input_cache_creation"
                                        ),
                                    })
                                    break
                await asyncio.shield(
                    _finalize_run(
                        run_id,
                        status="cancelled",
                        error="run cancelled",
                        task_id=task_id,
                        token_usage=token_usage,
                        bill_to=_bill_to_for_turn(principal),
                    )
                )
                raise
            except Exception as e:  # noqa: BLE001
                from app import run_resume

                if await run_resume.should_defer_to_reconcile(run_id):
                    return
                result = RunResult(status="failed", final_text="", error=str(e))
                machine_code = await _finish_agent_turn(run_id, task_id, result)
                kind = "error" if result.status == "failed" else "done"
                await q.put((kind, (result, machine_code)))

        # pico#1331: the task copies the contextvar at creation time, so
        # the scope only needs to wrap this call, not the later await.
        with personal_provider_scope(personal_cfg):
            bg_task = asyncio.create_task(run())
        # Share drain set with run_service so deploy SIGTERM can soft-wait.
        from app.run_service import _track_inflight

        _track_inflight(bg_task)
        saw_text = False
        pending_status: list[str] = []
        native_usage: dict[str, int] | None = None
        native_mutations: list[dict[str, Any]] | None = None
        native_proposal_call: dict[str, Any] | None = None
        native_finish = "stop"
        web_receipt: dict[str, Any] = {}
        last_wire = time.monotonic()
        client_disconnected = False
        try:
            while True:
                for frame in retry_frames(run_id):
                    last_wire = time.monotonic()
                    yield frame
                try:
                    kind, payload = await asyncio.wait_for(q.get(), timeout=1.0)
                except TimeoutError:
                    if bg_task.done():
                        # Drain any terminal item that raced the timeout.
                        if not q.empty():
                            kind, payload = q.get_nowait()
                        else:
                            break
                    else:
                        if time.monotonic() - last_wire >= SSE_KEEPALIVE_SECONDS:
                            last_wire = time.monotonic()
                            yield SSE_COMMENT_KEEPALIVE
                        continue
                for frame in retry_frames(run_id):
                    last_wire = time.monotonic()
                    yield frame
                if kind == "delta":
                    saw_text = True
                    # Drop buffered system chrome (「正在准备…」/heartbeat) —
                    # never leak it into the settled bubble (#461 L1).
                    pending_status.clear()
                    last_wire = time.monotonic()
                    yield chunk({"content": str(payload)})
                elif kind == "progress":
                    # Box turn work line (edu-core#5685): top-level, never `content`.
                    last_wire = time.monotonic()
                    yield chunk({}, extra={"pico_progress": str(payload)})
                elif kind == "page_action":
                    # The open page runs these now and answers page-result (edu-core#11560).
                    last_wire = time.monotonic()
                    yield chunk({}, extra={"pico_page_action": payload})
                elif kind == "think":
                    # Official Pi thinking_delta → OpenAI reasoning_content.
                    # Must not become the product bubble (`content`).
                    last_wire = time.monotonic()
                    yield chunk(
                        {
                            "reasoning_content": str(payload),
                            "reasoning": str(payload),
                        }
                    )
                elif kind == "status":
                    # Buffer status chrome; only flush on the failure path where
                    # no product text ever arrives (user still sees progress).
                    # Box turn: content is the answer only, chrome rides the rail line.
                    if box_turn:
                        last_wire = time.monotonic()
                        yield chunk({}, extra={"pico_progress": f"\n{payload}\n"})
                    elif not saw_text:
                        pending_status.append(str(payload))
                elif kind == "error":
                    if not saw_text and pending_status:
                        for p in pending_status:
                            last_wire = time.monotonic()
                            yield chunk({"content": p})
                    last_wire = time.monotonic()
                    has_file = await _deliverable()
                    result, machine_code = payload
                    raw, code = result.error, result.code
                    msg = user_message_for_error(raw, code=code, has_deliverable=has_file)
                    prefix = "" if is_wall_timeout_code(code, raw) else "【错误】"
                    yield chunk(
                        {"content": f"{prefix}{msg}"},
                        extra=_pico_error_extra(raw, status="failed", run_code=machine_code),
                    )
                    break
                elif kind == "done":
                    result, machine_code = payload
                    native_usage = _compat_usage_payload(
                        prompt,
                        getattr(result, "final_text", None) or "",
                        getattr(result, "token_usage", None),
                    )
                    if getattr(result, "status", None) == "cancelled":
                        break
                    failed = getattr(result, "status", None) == "failed"
                    if not failed:
                        native_mutations = getattr(result, "page_mutations", None)
                        native_proposal_call = getattr(result, "proposal_call", None)
                    code = getattr(result, "code", None)
                    failure_extra = (
                        _pico_error_extra(
                            result.error, status="failed", run_code=machine_code
                        )
                        if failed
                        else None
                    )
                    if not saw_text:
                        # final_text is already complete + human-package cleaned;
                        # buffered chrome must NOT be prepended (would re-pollute
                        # the bubble with「正在准备…」).
                        text = getattr(result, "final_text", None) or ""
                        if not text and failed:
                            # Prefer Chinese user_message for timeout / max_steps / token_cap
                            text = user_message_for_error(
                                getattr(result, "error", None),
                                code=getattr(result, "code", None),
                                has_deliverable=await _deliverable(),
                            )
                        if not text:
                            text = getattr(result, "error", None) or ""
                        if (
                            not str(text).strip()
                            and not native_mutations
                            and not native_proposal_call
                        ):
                            text = user_message_for_error(
                                EMPTY_RESPONSE_ERROR,
                                code="pi.empty_response",
                            )
                        # small pieces if only final blob
                        step = 32
                        for i in range(0, len(text), step):
                            last_wire = time.monotonic()
                            yield chunk(
                                {"content": text[i : i + step]},
                                extra=(
                                    failure_extra
                                    if i == 0
                                    and failed
                                    and not getattr(result, "final_text", None)
                                    else None
                                ),
                            )
                    if failed:
                        if code == "output.truncated":
                            native_finish = "length"
                        if saw_text or getattr(result, "final_text", None):
                            raw = getattr(result, "error", None)
                            msg = user_message_for_error(
                                raw, code=code, has_deliverable=await _deliverable(),
                            )
                            prefix = "" if is_wall_timeout_code(code, raw) else "【错误】"
                            last_wire = time.monotonic()
                            yield chunk(
                                {"content": f"\n\n{prefix}{msg}"},
                                extra=failure_extra,
                            )
                    elif result.status == "succeeded":
                        web_receipt = await _sidebar_web_receipt(run_id)
                    break
        except (asyncio.CancelledError, GeneratorExit):
            client_disconnected = True
            # Client closed the SSE. Durable default: keep bg_task alive.
            if detach and not bg_task.done():
                with CancelScope(shield=True):
                    await emit(
                        "run.client_detached",
                        {
                            "reason": "sse_disconnect",
                            "message": "客户端已断开；任务在云端继续。",
                            "run_id": run_id,
                            "task_id": task_id,
                        },
                    )
                # Do not cancel bg_task — ledger remains source of truth.
                return
            raise
        finally:
            if not detach and client_disconnected:
                # ASGI disconnect cancellation must not interrupt ledger/box cleanup.
                with CancelScope(shield=True):
                    if not bg_task.done():
                        from app.run_service import request_cancel

                        async with factory() as session:
                            run_row = await session.get(RunRow, run_id)
                            if run_row is not None:
                                # The finalizer may have won the terminal-state update.
                                with suppress(ValueError):
                                    await request_cancel(session, run_row)
                            await append_event(
                                session, run_id, "run.client_gone", {"source": "stream"}
                            )
                        # A successful finalizer may still be writing its usage row.
                        if run_row is not None and run_row.status == "cancelled":
                            bg_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await bg_task
            elif not detach or bg_task.done():
                # Client stayed connected: surface background cancellation instead
                # of ending the SSE with a normal completion chunk.
                with suppress(Exception):
                    await bg_task

        if detach and not bg_task.done():
            # Client left the generator normally without consuming done — keep job.
            await emit(
                "run.client_detached",
                {
                    "reason": "stream_end_while_running",
                    "message": "客户端流结束；任务在云端继续。",
                    "run_id": run_id,
                    "task_id": task_id,
                },
            )
            return

        yield chunk(
            {},
            finish=native_finish,
            usage=native_usage,
            extra=web_receipt
            | (
                _mutations_envelope(page_affordances, native_mutations, native_proposal_call)
                or {}
            ),
        )
        yield b"data: [DONE]\n\n"

    response_cls = _JsonOnlyStream if json_only else StreamingResponse
    response = response_cls(
        event_stream(),
        media_type="text/event-stream",
        headers=dict(SSE_STREAM_HEADERS),
    )
    return response
