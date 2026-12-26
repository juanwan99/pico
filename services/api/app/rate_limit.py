"""Single-instance chat admission control.

The production deployment runs one API instance. Keep this deliberately small;
multi-instance deployments must replace it with a shared limiter.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict, deque
from collections.abc import MutableMapping
from typing import Any

from fastapi import HTTPException

from app.auth import EXAM_GRADING_SCOPE, decode_token, scope_proxy_principal
from app.settings import get_settings


class ChatAdmission:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._requests: MutableMapping[str, deque[float]] = defaultdict(deque)
        self._active: MutableMapping[str, int] = defaultdict(int)

    def reset(self) -> None:
        self._requests.clear()
        self._active.clear()

    def snapshot(self) -> dict[str, int]:
        """Counts only — no membership or school ids (public /health)."""
        by_school: dict[str, int] = defaultdict(int)
        ip_inflight = 0
        for key, n in self._active.items():
            school = school_from_key(key)
            if school:
                by_school[school] += int(n)
            else:
                ip_inflight += int(n)
        counts = list(by_school.values())
        return {
            "inflight_total": int(sum(self._active.values())),
            "school_count": len(by_school),
            "inflight_max": max(counts) if counts else 0,
            "ip_inflight": ip_inflight,
        }

    async def acquire(
        self,
        key: str,
        *,
        rpm: int,
        max_concurrent: int,
        school_max_concurrent: int = 0,
    ) -> str | None:
        now = time.monotonic()
        async with self._lock:
            recent = self._requests[key]
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if len(recent) >= rpm:
                return "rate_limit"
            if self._active[key] >= max_concurrent:
                return "concurrency_limit"
            school = school_from_key(key)
            if school and school_max_concurrent > 0:
                school_active = sum(
                    n for k, n in self._active.items() if school_from_key(k) == school
                )
                if school_active >= school_max_concurrent:
                    return "concurrency_limit"
            recent.append(now)
            self._active[key] += 1
            return None

    async def release(self, key: str) -> None:
        async with self._lock:
            if self._active[key] <= 1:
                self._active.pop(key, None)
            else:
                self._active[key] -= 1


_ADMISSION = ChatAdmission()


def get_chat_admission() -> ChatAdmission:
    return _ADMISSION


def school_from_key(key: str) -> str | None:
    """Parse ``membership:{school}:{member}``. IP keys have no school."""
    if not key.startswith("membership:"):
        return None
    parts = key.split(":", 2)
    if len(parts) < 3:
        return None
    school = parts[1].strip()
    return school or None


def parse_chat_caps_json(raw: str) -> dict[str, dict[str, int]]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        blob = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(blob, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for key, val in blob.items():
        name = str(key or "").strip()
        if not name or not isinstance(val, dict):
            continue
        parsed: dict[str, int] = {}
        for field in ("rpm", "max_concurrent", "school_max_concurrent"):
            if field not in val:
                continue
            try:
                parsed[field] = int(val[field])
            except (TypeError, ValueError):
                continue
        if parsed:
            out[name] = parsed
    return out


# Edu exam marking transcription (edu-core#3927). Its own per-person bucket so a
# 400-sheet batch neither waits on the chat cap nor eats a teacher's chat slots.
OCR_LANE = "pico-ocr"
OCR_VERIFY_LANE = "pico-ocr-verify"
RUBRIC_LANE = "pico-rubric"
OCR_LANES = frozenset({OCR_LANE, OCR_VERIFY_LANE, RUBRIC_LANE})
OCR_KEY_SUFFIX = ":" + OCR_LANE


def resolve_chat_caps(key: str, settings: Any) -> tuple[int, int, int]:
    """Return (rpm, person_max, school_max). school_max 0 = unlimited."""
    rpm = int(settings.pico_chat_rpm)
    person = int(settings.pico_chat_max_concurrent)
    if key.startswith("membership:") and key.endswith(OCR_KEY_SUFFIX):
        rpm = int(settings.pico_ocr_rpm)
        person = int(settings.pico_ocr_max_concurrent)
    school_max = int(getattr(settings, "pico_chat_school_max_concurrent", 16) or 0)
    overrides = parse_chat_caps_json(getattr(settings, "pico_chat_caps_json", "") or "")
    school = school_from_key(key)
    if school:
        school_over = overrides.get(f"school:{school}")
        if school_over:
            rpm = int(school_over.get("rpm", rpm))
            if "school_max_concurrent" in school_over:
                school_max = int(school_over["school_max_concurrent"])
            elif "max_concurrent" in school_over:
                school_max = int(school_over["max_concurrent"])
    member_over = overrides.get(key)
    if member_over:
        rpm = int(member_over.get("rpm", rpm))
        person = int(member_over.get("max_concurrent", person))
    return rpm, person, school_max


class ChatRateLimitMiddleware:
    """Apply membership RPM and concurrency caps to the expensive chat endpoint."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.admission = get_chat_admission()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") != "/v1/chat/completions":
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        principal = _principal(scope, settings)
        if principal is not None and EXAM_GRADING_SCOPE in principal.scopes:
            # 阅卷独立通道：不排队、不拒，并发由 edu 每个阅卷任务自己管。
            await self.app(scope, receive, send)
            return
        key = _key_for(scope, principal)
        if key.startswith("membership:"):
            body, receive = await _buffer_body(receive)
            if _request_model(body) in OCR_LANES:
                key += OCR_KEY_SUFFIX
        rpm, person, school_max = resolve_chat_caps(key, settings)
        reason = await self.admission.acquire(
            key,
            rpm=rpm,
            max_concurrent=person,
            school_max_concurrent=school_max,
        )
        if reason:
            # Human-readable Chinese for teachers; no bare 429 stacks.
            if reason == "concurrency_limit":
                message = "当前对话繁忙（并发已满）。请稍后再试，或关闭其他进行中的任务。"
            else:
                message = "请求过于频繁（限流）。请稍后再试，勿并行轰炸。"
            body = json.dumps(
                {
                    "detail": {
                        "code": reason,
                        "message": message,
                        "user_message": message,
                    }
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        (b"retry-after", b"1" if reason == "concurrency_limit" else b"60"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        try:
            await self.app(scope, receive, send)
        finally:
            await self.admission.release(key)


async def _buffer_body(receive: Any) -> tuple[bytes, Any]:
    """Read the request body once and hand back a receive that replays it."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            # Client went away before the body arrived; let the app see it.
            async def gone(message: dict = message) -> dict:
                return message

            return b"", gone
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    body = b"".join(chunks)
    sent = False

    async def replay() -> dict:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return body, replay


def _request_model(body: bytes) -> str:
    try:
        blob = json.loads(body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    model = blob.get("model") if isinstance(blob, dict) else None
    if not isinstance(model, str):
        return ""
    model = model.strip()
    return model.split("/")[-1] if "/" in model else model


def _principal(scope: dict, settings: Any) -> Any:
    """The bearer's principal, or None when there is no usable token."""
    headers = {key.lower(): value for key, value in scope.get("headers", [])}
    authorization = headers.get(b"authorization", b"").decode("latin-1")
    membership_header = headers.get(b"x-pico-membership-id", b"").decode("latin-1")
    if authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        if token:
            try:
                principal = decode_token(token, settings)
                return scope_proxy_principal(principal, membership_header)
            except HTTPException:
                # Authentication remains the endpoint's responsibility. An
                # unparseable principal still receives the conservative IP cap.
                pass
    return None


def _rate_limit_key(scope: dict, settings: Any) -> str:
    """Prefer an authenticated tenant membership, falling back to client IP."""
    return _key_for(scope, _principal(scope, settings))


def _key_for(scope: dict, principal: Any) -> str:
    if principal is not None:
        return f"membership:{principal.school_id}:{principal.membership_id}"

    client = scope.get("client")
    client_ip = str(client[0]) if client else "unknown"
    return f"ip:{client_ip}"
