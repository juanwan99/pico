"""Model HTTPS provider adapters. Product default = DeepSeek; Kimi optional fallback."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace

import httpx
from openai import APIConnectionError, AsyncOpenAI
from openai.types.chat import ChatCompletion

from pico_orchestrator import upstream
from pico_orchestrator.brain_ha import is_channel_dead, is_model_dead
from pico_orchestrator.grading_models import (
    current_grading_school,
    get_pinned_verify_model,
    grading_api_key,
    grading_model,
    pin_verify_model,
)
from pico_orchestrator.sse_keepalive import is_proxy_first_byte_timeout
from pico_orchestrator.user_errors import PERSONAL_ENDPOINT_ERROR_TAG

DEFAULT_DEEPSEEK_MODEL = "deepseek-v4-flash"
DEFAULT_DEEPSEEK_REASONER = "deepseek-reasoner"
DEFAULT_DEEPSEEK_VISION = "deepseek-flash"
STUDENT_MODEL = "deepseek-flash"
# Owner-named Vertex Gemini chat id. Do not silently pin 2.5-flash/pro.
DEFAULT_GEMINI_FLASH = "gemini-3.8-flash"
DEFAULT_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
KNOWN_DEEPSEEK_MODELS = (
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
    "deepseek-chat",
    "deepseek-reasoner",
)

# Optional fallback (legacy / dual-key ops)
DEFAULT_KIMI_MODEL = "kimi-k2.6"
DEFAULT_KIMI_BASE = "https://api.moonshot.cn/v1"
KNOWN_KIMI_MODELS = (
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-k2.7-code-highspeed",
    "kimi-k2.6",
    "kimi-k2.5",
    "moonshot-v1-8k",
    "moonshot-v1-32k",
    "moonshot-v1-128k",
    "moonshot-v1-8k-vision-preview",
    "moonshot-v1-32k-vision-preview",
    "moonshot-v1-128k-vision-preview",
)


@dataclass
class ProviderConfig:
    name: str
    api_key: str
    base_url: str
    model: str


# pico#1331「我的接口」: the teacher's own OpenAI-compatible endpoint, scoped
# to the one in-flight turn via a contextvar (set in openai_compat.py right
# before the model-call dispatch is created, after the Principal is known).
# resolve_provider() / resolve_provider_for_model() check this first — every
# caller of those two functions (direct chat, Pi hosted runtime, true Pi)
# picks it up with no further wiring.
_personal_provider: ContextVar[ProviderConfig | None] = ContextVar(
    "pico_personal_provider", default=None
)

PERSONAL_PROVIDER_NAME = "personal"


@contextmanager
def personal_provider_scope(cfg: ProviderConfig | None):
    """Scope resolve_provider()/resolve_provider_for_model() to ``cfg``.

    A no-op when ``cfg`` is None (school model, as today). Safe across
    ``asyncio.create_task`` — the task copies the context at creation time,
    so setting this before the task is created is enough; this manager's own
    exit/reset never reaches back into an already-spawned task.
    """
    if cfg is None:
        yield
        return
    token = _personal_provider.set(cfg)
    try:
        yield
    finally:
        _personal_provider.reset(token)


def current_personal_provider() -> ProviderConfig | None:
    return _personal_provider.get()


def _bare_model(requested: str | None) -> str:
    req = (requested or "").strip()
    if "/" in req:
        return req.split("/")[-1]
    return req


def is_deepseek_model(model: str | None) -> bool:
    bare = _bare_model(model).lower()
    if not bare:
        return False
    if bare in {m.lower() for m in KNOWN_DEEPSEEK_MODELS}:
        return True
    return bare.startswith("deepseek")


def is_kimi_model(model: str | None) -> bool:
    bare = _bare_model(model).lower()
    if not bare:
        return False
    if bare in {m.lower() for m in KNOWN_KIMI_MODELS}:
        return True
    return bare.startswith(("kimi", "moonshot"))


def is_agent_model(model: str | None) -> bool:
    bare = _bare_model(model)
    return not bare or bare in {"pico-agent", "pico", "pico-fast", "pico-deep"} or bare.startswith("pico-")


def is_gemini_model(model: str | None) -> bool:
    return _bare_model(model).lower().startswith("gemini-")


def is_openai_responses_model(model: str | None) -> bool:
    """Ids that ride New API OpenAI Responses (gpt-5.6-sol, grok-4.6, …). Not DeepSeek."""
    bare = _bare_model(model).lower()
    return bare.startswith(("gpt-", "grok-"))


def uses_new_api_openai_overlay(cfg: ProviderConfig | None = None) -> bool:
    """Pi talks OpenAI protocol to New API loopback (Gemini chat/completions, GPT/Grok responses)."""
    target = cfg if cfg is not None else resolve_provider()
    if target is None:
        return False
    if target.name == PERSONAL_PROVIDER_NAME:
        # The teacher's endpoint is a plain OpenAI-compatible chat/completions
        # server, never our New API loopback — a model name that happens to
        # start with gpt-/grok- must not get routed onto it (#1331).
        return False
    base = (target.base_url or "").strip().lower()
    if "deepseek.com" in base:
        return False
    if "127.0.0.1:3000" in base or "localhost:3000" in base:
        return True
    return "/openai" in base


def uses_openai_responses_brain(cfg: ProviderConfig | None = None) -> bool:
    """True when the product brain is an OpenAI Responses proxy, not DeepSeek.

    Codex-class relays (AIProxy ``base_url=…/openai`` + ``wire_api=responses``)
    keep using the DEEPSEEK_* env slot as the brain key, but Pi must spawn
    ``--provider openai`` and overlay ``baseUrl``.
    """
    target = cfg if cfg is not None else resolve_provider()
    if target is None:
        return False
    if target.name == PERSONAL_PROVIDER_NAME:
        return False
    base = (target.base_url or "").strip().lower()
    if "deepseek.com" in base:
        return False
    if is_openai_responses_model(target.model):
        return True
    return "/openai" in base


def product_backend_model(*, deep: bool) -> str:
    """Lane backend id. Gemini: env id for both lanes unless PICO_BRAIN_DEEP_MODEL.

    Do not invent a Gemini Pro the owner did not name. pico-deep is the same
    Gemini id with thinking on, unless operators set PICO_BRAIN_DEEP_MODEL.
    """
    cfg = resolve_provider()
    if cfg is not None and cfg.name == PERSONAL_PROVIDER_NAME:
        # One model, no fast/deep split: the teacher configured exactly what
        # they want to pay for (#1331).
        return cfg.model
    school = current_grading_school()
    if school is not None:
        # Exam marking scores on its own switchable model (pico#1379); no fast/deep split.
        scored = grading_model("score", school)
        if scored:
            return scored
    # DeepSeek behind New API names its own ids (deepseek-flash, edu-core#3522); the
    # legacy deepseek-v4-flash / deepseek-reasoner names map onto Gemini in channel 4.
    if cfg is not None and (
        is_gemini_model(cfg.model)
        or (is_deepseek_model(cfg.model) and uses_new_api_openai_overlay(cfg))
    ):
        flash = (cfg.model or "").strip() or DEFAULT_GEMINI_FLASH
        deep_id = (os.environ.get("PICO_BRAIN_DEEP_MODEL") or "").strip() or flash
        return deep_id if deep else flash
    if cfg is not None and uses_openai_responses_brain(cfg):
        return cfg.model
    return DEFAULT_DEEPSEEK_REASONER if deep else DEFAULT_DEEPSEEK_MODEL


OCR_LANE = "pico-ocr"
OCR_VERIFY_LANE = "pico-ocr-verify"
RUBRIC_LANE = "pico-rubric"


def ocr_backend_model() -> str:
    """Handwriting transcription lane: ``PICO_OCR_MODEL``, else the fast lane.

    Owner 10-22: DeepSeek is the brain, Gemini only reads handwriting for
    marking (edu-core#3522). Edu asks for ``pico-ocr`` on exactly those calls.
    """
    cfg = resolve_provider()
    if cfg is not None and cfg.name == PERSONAL_PROVIDER_NAME:
        return cfg.model
    school = current_grading_school()
    if school is not None:
        read = grading_model("ocr", school)
        if read:
            return read
    return (os.environ.get("PICO_OCR_MODEL") or "").strip() or product_backend_model(deep=False)


def ocr_verify_backend_model() -> str:
    """Formula/interval secondary verification lane (pico#1502, edu-core#7209):
    ``grading-models.json`` ``verify`` → ``PICO_OCR_VERIFY_MODEL`` → product fast brain
    (never follows ``score``, so verify stays distinct when ocr == score).
    Pinned once per grading request so rate check and upstream call share one model.
    """
    cfg = resolve_provider()
    if cfg is not None and cfg.name == PERSONAL_PROVIDER_NAME:
        return cfg.model
    school = current_grading_school()
    if school is not None:
        pinned = get_pinned_verify_model()
        if pinned:
            return pinned
        chosen = (
            grading_model("verify", school)
            or (os.environ.get("PICO_OCR_VERIFY_MODEL") or "").strip()
            or ((cfg.model or "").strip() if cfg is not None else "")
            or product_backend_model(deep=False)
        )
        pin_verify_model(chosen)
        return chosen
    env_model = (os.environ.get("PICO_OCR_VERIFY_MODEL") or "").strip()
    if env_model:
        return env_model
    if cfg is not None and (cfg.model or "").strip():
        return cfg.model.strip()
    return product_backend_model(deep=False)


def rubric_backend_model() -> str:
    """Rubric generation lane: rubric override, then OCR/Gemini fallbacks."""
    cfg = resolve_provider()
    if cfg is not None and cfg.name == PERSONAL_PROVIDER_NAME:
        return cfg.model
    school = current_grading_school()
    if school is not None:
        from pico_orchestrator.grading_models import get_pinned_rubric_model, pin_rubric_model

        pinned = get_pinned_rubric_model()
        if pinned:
            return pinned
        chosen = (
            grading_model("rubric", school)
            or grading_model("ocr", school)
            or (os.environ.get("PICO_RUBRIC_MODEL") or "").strip()
            or (os.environ.get("PICO_OCR_MODEL") or "").strip()
            or product_backend_model(deep=False)
        )
        pin_rubric_model(chosen)
        return chosen
    return (
        (os.environ.get("PICO_RUBRIC_MODEL") or "").strip()
        or (os.environ.get("PICO_OCR_MODEL") or "").strip()
        or product_backend_model(deep=False)
    )


def exam_read_model() -> str:
    """Exam extraction model: ``PICO_EXAM_READ_MODEL``, else the fast lane."""
    cfg = resolve_provider()
    if cfg is not None and cfg.name == PERSONAL_PROVIDER_NAME:
        return cfg.model
    model = (os.environ.get("PICO_EXAM_READ_MODEL") or "").strip()
    return model or product_backend_model(deep=False)


def _deepseek_config() -> ProviderConfig | None:
    ds_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if current_grading_school() is not None:
        # Marking rides its own New API token / group (pico#1379): own channels, own slots.
        ds_key = grading_api_key() or ds_key
    if not ds_key:
        return None
    return ProviderConfig(
        name="deepseek",
        api_key=ds_key,
        base_url=os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE).strip()
        or DEFAULT_DEEPSEEK_BASE,
        model=os.environ.get("DEEPSEEK_MODEL", DEFAULT_DEEPSEEK_MODEL).strip()
        or DEFAULT_DEEPSEEK_MODEL,
    )


def student_provider() -> ProviderConfig | None:
    """Student Q&A uses only its own New API token, independent of teacher routing."""
    key = os.environ.get("PICO_STUDENT_API_KEY", "").strip()
    base = os.environ.get("DEEPSEEK_BASE_URL", "").strip()
    if not key or not base or base.rstrip("/") == DEFAULT_DEEPSEEK_BASE:
        return None
    return ProviderConfig(name="deepseek", api_key=key, base_url=base, model=STUDENT_MODEL)


def _kimi_config() -> ProviderConfig | None:
    kimi_key = os.environ.get("KIMI_API_KEY", "").strip() or os.environ.get(
        "MOONSHOT_API_KEY", ""
    ).strip()
    if not kimi_key:
        return None
    return ProviderConfig(
        name="kimi",
        api_key=kimi_key,
        base_url=os.environ.get("KIMI_BASE_URL", DEFAULT_KIMI_BASE).strip()
        or DEFAULT_KIMI_BASE,
        model=os.environ.get("KIMI_MODEL", DEFAULT_KIMI_MODEL).strip() or DEFAULT_KIMI_MODEL,
    )


def resolve_provider() -> ProviderConfig | None:
    """Prefer DeepSeek (product brain); fall back to Kimi if only that key exists.

    Override order with ``PICO_MODEL_PROVIDER=deepseek|kimi`` when both keys set.

    pico#1331「我的接口」: a personal provider scoped to this turn (contextvar,
    set in openai_compat.py after the Principal is known) always wins — this
    is the one place every caller (direct chat, Pi hosted runtime, true Pi)
    reads the model provider from.
    """
    personal = _personal_provider.get()
    if personal is not None:
        return personal
    prefer = (os.environ.get("PICO_MODEL_PROVIDER") or "deepseek").strip().lower()
    deepseek = _deepseek_config()
    kimi = _kimi_config()

    if prefer == "kimi":
        return kimi or deepseek
    # default deepseek first
    return deepseek or kimi


def resolve_provider_for_model(requested: str | None) -> ProviderConfig | None:
    """Pick the HTTPS provider that owns the requested model family.

    Critical: never send a Kimi model id to DeepSeek (or the reverse). That
    mismatch is the owner-facing "服务出错" when the UI still defaults to
    kimi-k2.x while ``PICO_MODEL_PROVIDER=deepseek``.

    pico#1331: a personal provider scoped to this turn wins over whatever
    model id the UI lane requested — the teacher has exactly one model.
    """
    personal = _personal_provider.get()
    if personal is not None:
        return personal
    if is_agent_model(requested):
        return resolve_provider()

    if is_deepseek_model(requested):
        cfg = _deepseek_config()
        if cfg is not None:
            return cfg
        # DeepSeek selected but no key — do not silently call Kimi with a
        # deepseek-* model name.
        return None

    if is_kimi_model(requested):
        cfg = _kimi_config()
        if cfg is not None:
            return cfg
        # Legacy UI default (kimi-k2.x) with only DeepSeek configured:
        # remount onto the product default provider so default chat works
        # without requiring operators to wipe every user preference first.
        # Brand honesty is handled by listing DeepSeek first and owned_by.
        fallback = _deepseek_config()
        if fallback is not None:
            return fallback
        return None

    # Unknown / custom id → preferred product provider
    return resolve_provider()


def resolve_model_id(requested: str | None, cfg: ProviderConfig) -> str:
    """Pick model for this request: UI selection if it matches provider, else default.

    Prevents ``kimi-k2.6`` from being forwarded to the DeepSeek HTTPS API when the
    only available key (or remount fallback) is DeepSeek.
    """
    if cfg.name == PERSONAL_PROVIDER_NAME:
        # One model, no fast/deep lane remap, no kimi-id passthrough (#1331).
        return cfg.model
    if is_agent_model(requested):
        low = str(requested).strip().lower()
        if low == "pico-fast":
            return product_backend_model(deep=False)
        if low == "pico-deep":
            return product_backend_model(deep=True)
        if low == OCR_LANE:
            return ocr_backend_model()
        if low == OCR_VERIFY_LANE:
            return ocr_verify_backend_model()
        if low == RUBRIC_LANE:
            return rubric_backend_model()
        return cfg.model

    bare = _bare_model(requested)
    if not bare:
        return cfg.model

    if cfg.name == "deepseek":
        if is_deepseek_model(bare):
            return bare
        if bare == "pico-fast":
            return product_backend_model(deep=False)
        if bare == "pico-deep":
            return product_backend_model(deep=True)
        if bare == OCR_LANE:
            return ocr_backend_model()
        if bare == OCR_VERIFY_LANE:
            return ocr_verify_backend_model()
        if bare == RUBRIC_LANE:
            return rubric_backend_model()
        # Kimi / other labels remounted onto DeepSeek → use product default
        return cfg.model

    if cfg.name == "kimi":
        if is_kimi_model(bare):
            return bare
        return cfg.model

    return bare


def runtime_policy_for_model(model: str | None) -> dict[str, object]:
    """Lane labels only. LAW #865: Pico does not hard-cap the upstream window.

    GPT / OpenAI Responses brain: deep lane thinks (medium). Fast lane stays
    off so the first visible character is not waiting on reasoning (T3).
    DeepSeek flash: thinking off is a provider quirk (empty HTTP 200), not a
    Pico window cap — steps/tokens/context still match the upstream lane.
    """
    requested = (model or "").strip()
    low = requested.lower()
    cfg = resolve_provider()
    gpt_brain = cfg is not None and uses_openai_responses_brain(cfg)
    deep = low in {"pico-deep", "pico-agent", "pico"}
    ui = "pico-agent" if low in {"pico-agent", "pico"} else (low or "pico-fast")
    thinking = bool(deep)
    if low == OCR_LANE:
        backend = fallback = ocr_backend_model()
    elif low == OCR_VERIFY_LANE:
        backend = fallback = ocr_verify_backend_model()
    elif low == RUBRIC_LANE:
        backend = fallback = rubric_backend_model()
    else:
        backend = product_backend_model(deep=deep)
        fallback = product_backend_model(deep=bool(gpt_brain or deep))
    return {
        "ui_model": ui if ui.startswith("pico-") else (low or "pico-fast"),
        "backend_model": backend,
        "thinking": thinking,
        "max_steps": 60,
        "max_tokens": 32000,
        "max_context": 256000,
        "fallback": fallback,
    }


def thinking_extra_body(
    model: str | None,
    *,
    thinking: bool | None = None,
    effort: str | None = None,
) -> dict[str, object]:
    """Honor Pico fast/deep thinking on the wire.

    DeepSeek v4: ``thinking.type`` disabled or the stream is HTTP 200 empty.
    Gemini 3.8: do **not** send DeepSeek's thinking object (empty content);
    both lanes use ``reasoning_effort``: fast = low, deep = high (pico#1320).
    A thinking request that names its level (``effort``) gets that level on Gemini:
    edu 细则生成 asks medium, sent as high it thought 15.7k of 16k and the JSON
    was cut; medium thinks ~6k and finishes (edu-core#5603).
    DeepSeek gets the named level too (pico#1974): with none it thinks at its
    default, high. It has low / high / max and runs medium as high.
    """
    policy = runtime_policy_for_model(model)
    if thinking is None:
        thinking = bool(policy.get("thinking", False))
    backend = str(policy.get("backend_model") or model or "")
    # A backup on the wire is named as itself: deepseek-flash's lane policy still
    # names the Gemini primary as backend (edu-core#3509).
    deepseek = is_deepseek_model(model)
    level = str(effort or "").strip().lower()
    named = thinking and level != "none" and level in _GEMINI_THINKING_LEVEL
    if not deepseek and (is_gemini_model(backend) or is_gemini_model(model)):
        # pico#1320 (owner 10-16): fast lane thinks lightly, deep lane thinks hard.
        if not named:
            level = "high" if thinking else "low"
        return {"reasoning_effort": level, **gemini_thinking_wire(level)}
    wire: dict[str, object] = {"thinking": {"type": "enabled" if thinking else "disabled"}}
    if named and (deepseek or is_deepseek_model(backend)):
        wire["reasoning_effort"] = level
    return wire


# reasoning_effort → Gemini 3 thinking_level ("none" cannot switch Gemini 3 off; minimal is the floor)
_GEMINI_THINKING_LEVEL = {
    "none": "minimal",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
}


def gemini_thinking_wire(effort: str | None) -> dict[str, object]:
    """``extra_body`` that carries a Gemini thinking level through New API.

    New API turns OpenAI chat into Gemini and drops ``reasoning_effort`` for
    gemini-3 ids; only ``extra_body.google.thinking_config`` reaches Vertex.
    Without it Gemini 3 thinks at its default (high): one exam structure read
    thought 15.4k of 16k output and cut the paper after question 4
    (edu-core#3508). {} when the effort is unknown.
    """
    level = _GEMINI_THINKING_LEVEL.get(str(effort or "").strip().lower())
    if not level:
        return {}
    return {"extra_body": {"google": {"thinking_config": {"thinking_level": level}}}}


def gemini_sent_level(model: str, effort: str | None) -> str:
    """The thinking_level a Gemini chat call leaves with; "" when the effort is unknown."""
    level = _GEMINI_THINKING_LEVEL.get(str(effort or "").strip().lower(), "")
    minimal_ok = model.strip().lower().startswith(("gemini-3.5-flash", "gemini-3-flash"))
    return "low" if level == "minimal" and not minimal_ok else level


def should_circuit_break(
    *,
    tool_exec_count: int,
    repeated_no_progress: int,
    wall_seconds: float,
    thinking_on: bool,
) -> bool:
    """Deep mode breaker: stop empty or runaway loops before OOM / infinite stall.

    The guard is intentionally conservative: if the deep lane has no useful tool
    progress and keeps looping, we bail out with a human-readable message.
    """
    if not thinking_on:
        return False
    if tool_exec_count <= 0 and repeated_no_progress >= 2:
        return True
    if wall_seconds >= 180 and tool_exec_count == 0:
        return True
    return repeated_no_progress >= 4


def owned_by_for_model(model_id: str) -> str:
    """Honest provider ownership label for /v1/models (not a fake Kimi brand)."""
    if is_agent_model(model_id):
        return "pico"
    if is_deepseek_model(model_id):
        return "deepseek"
    if is_kimi_model(model_id):
        return "kimi"
    return "pico"


def _messages_for_chat(
    prompt: str,
    *,
    history: list[dict] | None,
    system: str | None,
    images: list[dict] | None = None,
) -> list[dict]:
    from pico_orchestrator.vision import hosted_user_content

    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    for h in history or []:
        role = h.get("role")
        content = h.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": str(content)})
    # Images ride the user turn in caller order (#1195), never dropped.
    messages.append({"role": "user", "content": hosted_user_content(prompt, list(images or []))})
    return messages


def direct_accepts_images(model: str | None) -> bool:
    """Whether the direct path's resolved upstream id can read image parts."""
    from pico_orchestrator.vision import model_accepts_image

    cfg = resolve_provider_for_model(model)
    if cfg is None:
        return False
    return model_accepts_image(resolve_model_id(model, cfg))


def _is_auth_error(exc: Exception) -> bool:
    msg = str(exc)
    low = msg.lower()
    return "401" in msg or ("invalid" in low and "key" in low) or "unauthorized" in low


def _is_model_missing_error(exc: Exception) -> bool:
    msg = str(exc)
    low = msg.lower()
    return "404" in msg or ("model" in low and "not" in low) or "invalid_request" in low


class ChannelClosed(str):
    """The usual direct error text, tagged only for the caller's machine fields."""


class UpstreamTimeout(str):
    """The relay returned HTTP 504, even if the text never mentions a timeout."""


def direct_error(exc: Exception) -> str:
    """Classify only the last attempt. _pump keeps the relay error as its cause."""
    status = upstream.status_of(exc)
    if status == 504:
        return UpstreamTimeout(str(exc))
    raw = str(exc.__cause__ or exc).lower()
    if (
        status in upstream.BUSY_STATUS
        or is_model_dead(raw)
        or (status == 500 and ("do request failed" in raw or "do_request_failed" in raw))
    ):
        return ChannelClosed(str(exc))
    return str(exc)


# Most thinking-off calls answer within seconds; a stall before the first byte is a
# hung upstream, not a long think (#1195: a 385-token call sat 114 s on a 3600 s
# read timeout). Thinking-on keeps the long read timeout (GPT can think 10 min).
# Resending (429 / 5xx, next model) is handled in stream_chat, under
# one budget (pico#1271): nothing here retries in place.
FIRST_BYTE_TIMEOUT_S = 60.0
SCORE_FIRST_BYTE_TIMEOUT_S = 120.0
# Discounted handwriting reads can queue for minutes within edu's 240 s window.
TRANSCRIBE_FIRST_BYTE_TIMEOUT_S = 200.0


_CLIENTS: dict[tuple[int, str, str], AsyncOpenAI] = {}


def _llm_client(provider: ProviderConfig) -> AsyncOpenAI:
    """Official OpenAI SDK, one per key and event loop (pico#1271: shared pool).

    Long read timeout: GPT thinking can exceed 10 min. The SDK never retries.
    """
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    k = (loop_id, provider.base_url or "", provider.api_key or "")
    client = _CLIENTS.get(k)
    if client is None:
        if len(_CLIENTS) > 32:
            _CLIENTS.clear()
        client = _CLIENTS[k] = AsyncOpenAI(
            api_key=provider.api_key,
            base_url=provider.base_url,
            timeout=httpx.Timeout(connect=30.0, read=3600.0, write=60.0, pool=30.0),
            max_retries=0,
        )
    return client


async def call_once[T](
    provider: ProviderConfig,
    purpose: str,
    send: Callable[[], Awaitable[T]],
    *,
    run_id: str | None = None,
    budget: int = upstream.CALL_BUDGET,
) -> T:
    """One non-streamed logical call through the door (pico#1271).

    ``send()`` makes one request. It is sent with a key slot held, at most
    ``CALL_BUDGET`` times, retried only on 429 / 5xx / no answer with the
    door's pause. Callers keep no retry loop of their own.
    """

    async def one(_k: int) -> T:
        release = await upstream.acquire(provider.api_key, purpose)
        try:
            out = await send()
            upstream.note_answered(run_id)
            return out
        finally:
            release()

    result, _ = await upstream.race(
        one,
        upstream.Call(purpose, run_id=run_id, budget=budget),
        relaunch=upstream.worth_retry,
    )
    return result


async def student_completion(
    cfg: ProviderConfig, prompt: str, *, system: str, history: list[dict], max_tokens: int
) -> ChatCompletion:
    client = _llm_client(cfg)
    return await call_once(
        cfg,
        "student",
        lambda: client.chat.completions.create(
            model=cfg.model,
            messages=_messages_for_chat(prompt, history=history, system=system),
            max_tokens=max_tokens,
            stream=False,
            response_format={"type": "json_object"},
            extra_body=thinking_extra_body(cfg.model, thinking=False),
            user=upstream.caller("student"),
            timeout=FIRST_BYTE_TIMEOUT_S,
        ),
        budget=1,
    )


def _responses_input_from_messages(
    messages: list[dict],
) -> tuple[str | None, list[dict]]:
    instructions: list[str] = []
    items: list[dict] = []
    for raw in messages:
        role = str(raw.get("role") or "user")
        content = raw.get("content")
        if role == "system":
            instructions.append(str(content or ""))
            continue
        if isinstance(content, list):
            content = [_responses_part(part) for part in content]
        items.append({"role": role, "content": content if content is not None else ""})
    if not items:
        items = [{"role": "user", "content": ""}]
    joined = "\n".join(part for part in instructions if str(part).strip()) or None
    return joined, items


def _responses_part(part: dict) -> dict:
    """Chat ``text`` / ``image_url`` part → Responses ``input_text`` / ``input_image``."""
    if part.get("type") == "image_url":
        url = (part.get("image_url") or {}).get("url") or ""
        return {"type": "input_image", "image_url": url}
    if part.get("type") == "text":
        return {"type": "input_text", "text": str(part.get("text") or "")}
    return part


def _responses_text_delta(event: object) -> str:
    et = getattr(event, "type", None)
    if et is None and isinstance(event, dict):
        et = event.get("type")
    if et != "response.output_text.delta":
        return ""
    delta = getattr(event, "delta", None)
    if delta is None and isinstance(event, dict):
        delta = event.get("delta")
    return str(delta or "")


def _text_from_output_items(output: object) -> str:
    if not isinstance(output, list):
        return ""
    parts: list[str] = []
    for item in output:
        content = (
            item.get("content") if isinstance(item, dict) else getattr(item, "content", None)
        )
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("text"):
                parts.append(str(part["text"]))
                continue
            text = getattr(part, "text", None)
            if text:
                parts.append(str(text))
    return "".join(parts)


def _responses_completed_text(event: object) -> str:
    et = getattr(event, "type", None)
    if et is None and isinstance(event, dict):
        et = event.get("type")
    if et != "response.completed":
        return ""
    body = getattr(event, "response", None)
    if body is None and isinstance(event, dict):
        body = event.get("response")
    if isinstance(body, dict):
        return _text_from_output_items(body.get("output"))
    return _text_from_output_items(getattr(body, "output", None) if body is not None else None)


def _responses_completed_usage(event: object) -> dict | None:
    """Native Responses usage, including output spent on an incomplete reply."""
    et = getattr(event, "type", None)
    if et is None and isinstance(event, dict):
        et = event.get("type")
    if et not in {"response.completed", "response.incomplete", "response.failed"}:
        return None
    body = getattr(event, "response", None)
    if body is None and isinstance(event, dict):
        body = event.get("response")
    usage = body.get("usage") if isinstance(body, dict) else getattr(body, "usage", None)
    from pico_orchestrator.usage_parse import parse_usage_blob

    return parse_usage_blob(usage)


def _apply_usage_out(usage_out: dict | None, blob: dict | None) -> None:
    if usage_out is None or not blob:
        return
    from pico_orchestrator.usage_parse import add_usage

    merged = add_usage(dict(usage_out) if usage_out else None, blob)
    usage_out.clear()
    if merged:
        usage_out.update(merged)


async def _iter_openai_responses(
    provider: ProviderConfig,
    mid: str,
    messages: list[dict],
    *,
    max_tokens: int,
    thinking: bool | None,
    usage_out: dict | None = None,
    finish_out: dict | None = None,
    purpose: str = "direct",
    require_completed: bool = False,
) -> AsyncIterator[str]:
    """Official Responses stream. Never chat.completions against ``/openai``."""
    client = _llm_client(provider)
    instructions, items = _responses_input_from_messages(messages)
    kwargs: dict = {
        "model": mid,
        "input": items,
        "stream": True,
        "store": False,
        "max_output_tokens": int(max_tokens),
        "reasoning": {"effort": "low" if thinking is False else "medium"},
    }
    if instructions:
        kwargs["instructions"] = instructions
    kwargs["user"] = upstream.caller(purpose)
    # One conversation = one session upstream (pico#1344): New API passes
    # ``session_id`` through to the Codex-style relay with the cache key.
    session = upstream.CALLER.get().session
    prompt_key = session or upstream.cache_key(instructions)
    if prompt_key:
        kwargs["prompt_cache_key"] = prompt_key
    if session:
        kwargs["extra_headers"] = {"session_id": session}
    # One try: resending belongs to the race in stream_chat (pico#1271).
    yielded = False
    saw_completed = False
    stream = await client.responses.create(**kwargs)
    upstream.note_answered()
    try:
        async for event in stream:
            etype = event.get("type") if isinstance(event, dict) else getattr(event, "type", None)
            usage = _responses_completed_usage(event)
            if usage:
                _apply_usage_out(usage_out, usage)
            if etype == "response.completed":
                saw_completed = True
            elif etype in {"response.failed", "response.incomplete"}:
                resp_obj = (
                    event.get("response")
                    if isinstance(event, dict)
                    else getattr(event, "response", None)
                )
                detail = (
                    (
                        resp_obj.get("error") or resp_obj.get("incomplete_details")
                        if isinstance(resp_obj, dict)
                        else getattr(resp_obj, "error", None)
                        or getattr(resp_obj, "incomplete_details", None)
                    )
                    or (event.get("error") if isinstance(event, dict) else getattr(event, "error", None))
                    or etype
                )
                reason = (
                    detail.get("reason") if isinstance(detail, dict)
                    else getattr(detail, "reason", None)
                )
                if (
                    etype == "response.incomplete"
                    and reason == "max_output_tokens"
                    and not require_completed
                ):
                    if finish_out is not None:
                        finish_out["finish_reason"] = "length"
                else:
                    raise RuntimeError(f"模型调用失败：{etype}: {str(detail)[:200]}")
            piece = _responses_text_delta(event)
            if piece:
                yielded = True
                yield piece
                continue
            if not yielded:
                full = _responses_completed_text(event)
                if full:
                    yielded = True
                    yield full
        if require_completed and not saw_completed:
            raise RuntimeError("模型调用失败：上游响应流未完成（missing response.completed）")
    finally:
        with suppress(Exception):
            await stream.close()


async def stream_chat(
    prompt: str,
    *,
    max_tokens: int = 1024,
    history: list[dict] | None = None,
    system: str | None = None,
    model: str | None = None,
    backend_model: str | None = None,
    thinking: bool | None = None,
    effort: str | None = None,
    usage_out: dict | None = None,
    finish_out: dict | None = None,
    images: list[dict] | None = None,
) -> AsyncIterator[str]:
    """Stream assistant text deltas from the real model API (token-level).

    ``backend_model`` is the validated New API id for a sidebar trial.
    ``effort``: the request's named thinking level, honored on Gemini (thinking_extra_body).

    ``finish_out["finish_reason"]`` gets the upstream finish (e.g. ``length``).

    Raises RuntimeError if no API key is configured.

    If the UI still selects a broken Kimi model while DeepSeek is the product
    brain and has a working key, fall back to DeepSeek rather than failing the
    default path with a generic service error.
    """
    cfg = resolve_provider_for_model(backend_model or model)
    if cfg is None:
        if is_kimi_model(model) and _deepseek_config() is None:
            raise RuntimeError(
                "Kimi 模型未配置密钥：请管理员配置 KIMI_API_KEY，"
                "或将默认模型改为 deepseek-chat（推荐）。"
            )
        if is_deepseek_model(model) and _kimi_config() is None:
            raise RuntimeError(
                "DeepSeek 模型未配置密钥：请管理员配置 DEEPSEEK_API_KEY（推荐）。"
            )
        raise RuntimeError(
            "尚未配置模型密钥：请在服务端设置 DEEPSEEK_API_KEY（推荐）"
            "或 KIMI_API_KEY / MOONSHOT_API_KEY。密钥只放服务端，勿写入前端。"
        )

    messages = _messages_for_chat(prompt, history=history, system=system, images=images)
    model_id = backend_model or resolve_model_id(model, cfg)
    extra_body = thinking_extra_body(
        backend_model or model, thinking=thinking, effort=effort
    )

    async def _iter_chat_completions(
        provider: ProviderConfig, mid: str, think: bool | None
    ) -> AsyncIterator[str]:
        client = _llm_client(provider)
        kwargs: dict = {
            "model": mid,
            "messages": messages,
            "stream": True,
            "max_tokens": max_tokens,
            # A backup model gets its own wire (Gemini must not see DeepSeek's).
            "extra_body": extra_body if mid == model_id else thinking_extra_body(
                mid, thinking=think, effort=effort
            ),
            "stream_options": {"include_usage": True},
            "user": upstream.caller("direct"),
        }
        stream = await client.chat.completions.create(**kwargs)
        upstream.note_answered()
        spent = 0
        answered = False
        try:
            async for chunk in stream:
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    from pico_orchestrator.usage_parse import parse_usage_blob

                    parsed = parse_usage_blob(usage)
                    _apply_usage_out(usage_out, parsed)
                    spent = int((parsed or {}).get("completion_tokens") or 0)
                choices = getattr(chunk, "choices", None) or []
                finish = getattr(choices[0], "finish_reason", None) if choices else None
                if finish and finish_out is not None:
                    finish_out["finish_reason"] = str(finish)
                delta = choices[0].delta.content if choices else None
                if delta:
                    answered = True
                    yield delta
        finally:
            with suppress(Exception):
                await stream.close()
        # Gemini can spend the whole budget thinking and still say stop (#1116).
        if (
            finish_out is not None
            and finish_out.get("finish_reason") in (None, "stop")
            and spent
            and (spent >= max_tokens or not answered)
        ):
            finish_out["finish_reason"] = "length"

    # A backup keeps the lane's thinking, not its own default.
    lane_thinking = (
        thinking
        if thinking is not None
        else bool(runtime_policy_for_model(model).get("thinking", False))
    )

    # Marking scores wait on the marking slots too: own token, never chat's 4 / 2 (pico#1379).
    verify_lane = _bare_model(model).lower() == OCR_VERIFY_LANE
    transcribe_lane = (
        _bare_model(model).lower() == OCR_LANE and cfg.name != PERSONAL_PROVIDER_NAME
    )
    rubric_lane = (
        _bare_model(model).lower() == RUBRIC_LANE and cfg.name != PERSONAL_PROVIDER_NAME
    )
    queued_ocr = transcribe_lane or (verify_lane and cfg.name != PERSONAL_PROVIDER_NAME)
    score_lane = (
        current_grading_school() is not None
        and cfg.name != PERSONAL_PROVIDER_NAME
        and not verify_lane
        and not transcribe_lane
        and not rubric_lane
    )
    fixed_model = verify_lane or transcribe_lane or rubric_lane or score_lane
    effective_thinking = (
        lane_thinking if ((verify_lane or rubric_lane) and thinking is None) else thinking
    )
    ocr_lane = (
        _bare_model(model).lower() in {OCR_LANE, OCR_VERIFY_LANE, RUBRIC_LANE}
        or current_grading_school() is not None
    )

    async def _iter_provider(provider: ProviderConfig, mid: str) -> AsyncIterator[str]:
        think = effective_thinking if mid == model_id else lane_thinking
        release = await upstream.acquire(provider.api_key, "direct", ocr=ocr_lane)
        try:
            # On New API loopback (127.0.0.1:3000), always select protocol by the actual
            # model id sent on the wire; legacy /openai proxies keep brain protocol.
            base_low = (provider.base_url or "").strip().lower()
            new_api_loopback = (
                provider.name != PERSONAL_PROVIDER_NAME
                and ("127.0.0.1:3000" in base_low or "localhost:3000" in base_low)
            )
            responses = (
                is_openai_responses_model(mid)
                if mid == backend_model or new_api_loopback
                else uses_openai_responses_brain(provider)
            )
            if responses:
                async for piece in _iter_openai_responses(
                    provider,
                    mid,
                    messages,
                    max_tokens=max_tokens,
                    thinking=think,
                    usage_out=usage_out,
                    finish_out=finish_out,
                    require_completed=verify_lane,
                ):
                    yield piece
                return
            async for piece in _iter_chat_completions(provider, mid, think):
                yield piece
        finally:
            release()

    first_byte_s = None
    if effective_thinking is False:
        if queued_ocr:
            first_byte_s = TRANSCRIBE_FIRST_BYTE_TIMEOUT_S
        elif score_lane:
            first_byte_s = SCORE_FIRST_BYTE_TIMEOUT_S
        else:
            first_byte_s = FIRST_BYTE_TIMEOUT_S

    async def _first_byte_guard(provider: ProviderConfig, mid: str) -> AsyncIterator[str]:
        yielded = False
        pieces = _iter_provider(provider, mid)
        try:
            while True:
                try:
                    if yielded or first_byte_s is None:
                        piece = await anext(pieces)
                    else:
                        piece = await asyncio.wait_for(anext(pieces), first_byte_s)
                except StopAsyncIteration:
                    return
                except TimeoutError:
                    raise TimeoutError(
                        f"upstream first byte timeout after {int(first_byte_s or 0)}s"
                    ) from None
                yielded = True
                yield piece
        finally:
            with suppress(Exception):
                await pieces.aclose()

    async def _pump(provider: ProviderConfig, mid: str) -> AsyncIterator[str]:
        try:
            async for piece in _first_byte_guard(provider, mid):
                yield piece
        except Exception as e:
            if provider.name == PERSONAL_PROVIDER_NAME:
                # pico#1331: the teacher's own interface errored. Surface it
                # verbatim (tagged, classified by user_errors.py).
                raise RuntimeError(f"{PERSONAL_ENDPOINT_ERROR_TAG}{e}") from e
            msg = str(e)
            low = msg.lower()
            if is_proxy_first_byte_timeout(e):
                raise RuntimeError(
                    "模型中转等首包超时（HTTP 524）。长思考必须保持流式；请再试一次。"
                ) from e
            if _is_auth_error(e):
                raise RuntimeError(
                    f"{provider.name} 密钥无效或未授权，请检查服务端 API Key。"
                ) from e
            if is_channel_dead(msg) or _is_model_missing_error(e):
                raise RuntimeError(
                    f"模型不可用：{mid}。请检查 DEEPSEEK_MODEL / KIMI_MODEL。"
                ) from e
            if (
                upstream.status_of(e) in upstream.BUSY_STATUS
                or re.search(r"\b429\b", msg)
                or "rate" in low
                or "overloaded" in low
            ):
                raise RuntimeError(upstream.BUSY_TEXT) from e
            raise RuntimeError(f"模型调用失败：{msg}") from e

    def _direct_candidates(primary: str) -> list[str]:
        from pico_orchestrator.brain_ha import brain_candidates
        from pico_orchestrator.vision import can_use_for_images, vision_model_for_images

        if not images:
            return brain_candidates(primary)
        return [
            m for m in brain_candidates(vision_model_for_images(primary))
            if can_use_for_images(m)
        ]

    # Same New API, next model when the primary's channel is down (#1248).
    # Grading scores (#1643), transcription (#1630), verification (#1502), and rubric
    # generation stay on their configured model, ignoring brain_candidates / mark_down.
    models = [model_id]
    if (score_lane or rubric_lane) and finish_out is not None:
        finish_out["model"] = model_id
    if fixed_model:
        from pico_orchestrator.brain_ha import long_session_models

        if model_id in long_session_models():
            label = (
                "公式二验" if verify_lane else "阅卷细则" if rubric_lane else
                "阅卷评分" if score_lane else "阅卷转写"
            )
            raise RuntimeError(f"模型调用失败：{model_id} 只给多轮会话用，不能用于{label}")
    elif cfg.name == "deepseek" and uses_new_api_openai_overlay(cfg):
        from pico_orchestrator.brain_ha import long_session_models

        models = _direct_candidates(model_id)
        if not models and model_id in long_session_models():
            raise RuntimeError(f"模型调用失败：{model_id} 只给多轮会话用，这次没有别的模型可用")
        models = models or [model_id]
    from pico_orchestrator.brain_ha import is_failover_error, mark_down

    # One budget (pico#1271): count the first try, retries, and model switches
    # together. Skip a channel marked down during this call.
    order = (
        [models[0], models[1], models[0], *models[2:]]
        if len(models) > 1 else [models[0]] * upstream.CALL_BUDGET
    )
    plan = [(cfg if mid == model_id else replace(cfg, model=mid), mid) for mid in order]
    dead: set[str] = set()
    switched: set[int] = set()
    retry: dict[int, bool] = {}

    def start(k: int):
        while k < len(plan) and plan[k][1] in dead:
            plan.pop(k)
        if k >= len(plan):
            return None
        return _open(k)

    async def _open(k: int):
        provider, mid = plan[k]
        pieces = _pump(provider, mid)
        try:
            first = await anext(pieces)
        except StopAsyncIteration:
            first = None
        except BaseException as exc:
            with suppress(Exception):
                await pieces.aclose()
            text = f"{exc} {exc.__cause__ or ''}"
            cause = exc.__cause__
            # Plain-text SDK errors need not include the HTTP status in their message.
            status = upstream.status_of(exc)
            if queued_ocr and (isinstance(cause, TimeoutError) or status in (504, 524)):
                # Resending starts the queue over. Return the timeout to edu (#2051).
                retry[id(exc)] = False
                raise
            auth_or_missing = status in (401, 404)
            # Only a failure before the first piece can change providers. Keep
            # the remaining attempts on the backup, under the same race budget.
            if (
                not fixed_model
                and provider.name == "kimi"
                and isinstance(cause, Exception)
                and (auth_or_missing or _is_auth_error(cause) or _is_model_missing_error(cause))
            ):
                fallback = _deepseek_config()
                if fallback is not None and (candidates := _direct_candidates(fallback.model)):
                    fallback = replace(fallback, model=candidates[0])
                    for i in range(k + 1, len(plan)):
                        plan[i] = (fallback, fallback.model)
                    switched.add(id(exc))
                    retry[id(exc)] = True
                    raise
            if status is not None:
                verdict = upstream.verdict(status)
            elif isinstance(cause, (TimeoutError, httpx.HTTPError, APIConnectionError)):
                verdict = "retry"  # no answer at all
            else:
                verdict = "stop"
            # Verification retries 401/404 on its pinned model, but a channel outage
            # still stops verification. Transcription/scoring keep their own retry policy.
            retry_verify = (
                verify_lane and provider.name != PERSONAL_PROVIDER_NAME and auth_or_missing
            )
            retry_same_model = transcribe_lane or rubric_lane or score_lane or retry_verify
            if not retry_same_model and (is_model_dead(text) or verdict == "switch"):
                dead.add(mid)
                # The marking token has its own channels: its gap says nothing about chat's.
                if current_grading_school() is None:
                    mark_down(mid)
                switched.add(id(exc))
            elif not retry_same_model and str(exc).startswith("模型不可用"):
                dead.add(mid)
            # The head model failing before output gets the next model whatever the
            # relay said (#1261); from a backup only a known relay / key fault does.
            head = plan[k] == plan[0]
            retry[id(exc)] = isinstance(exc, RuntimeError) and (
                retry_verify
                or is_failover_error(text, first=head)
                or verdict in {"retry", "switch"}
                or (head and len(set(models)) > 1)
            )
            raise
        return pieces, first

    def _relaunch(exc: BaseException) -> bool:
        return retry.get(id(exc), False)

    (pieces, first), attempt = await upstream.race(
        start,
        upstream.Call("direct"),
        relaunch=_relaunch,
        # the next model goes at once; the same busy relay gets a pause
        pause=lambda exc, n: 0.0 if id(exc) in switched else upstream.backoff(exc, n),
    )
    _, mid = plan[attempt]
    try:
        if first is not None:
            yield first
        async for piece in pieces:
            yield piece
    finally:
        with suppress(Exception):
            await pieces.aclose()
    if finish_out is not None and (mid != model_id or verify_lane or rubric_lane):
        # Always report the answering model on backup failover or fixed marking lanes.
        finish_out["model"] = mid
