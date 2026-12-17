"""Park a true-Pi turn until the teacher picks an option.

One verb, no second HITL OS. LibreChat answers via POST /v1/runs/{id}/ask-answer.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

ASK_TIMEOUT_SEC = 180.0
_MAX_Q = 400
_MAX_OPT = 80
_MAX_OPTS = 6


class AskTimedOut(Exception):
    """HITL park expired with no answer. This is not a teacher choice."""

    def __init__(self, question: str = "") -> None:
        super().__init__("ask timeout")
        self.question = question or ""

_PENDING: dict[str, asyncio.Future[str]] = {}
_QUESTIONS: dict[str, dict[str, Any]] = {}
LateSink = Callable[[str, str], Awaitable[None]]
_LATE_SINKS: dict[str, tuple[asyncio.Lock, LateSink]] = {}


def register_late_sink(run_id: str, fn: LateSink, *, lock: asyncio.Lock) -> None:
    _LATE_SINKS[run_id] = (lock, fn)


def unregister_late_sink(run_id: str) -> None:
    _LATE_SINKS.pop(run_id, None)


@asynccontextmanager
async def late_sink(run_id: str) -> AsyncIterator[LateSink | None]:
    """Serialize the event read through the closing end with other picks and turn finish."""
    entry = _LATE_SINKS.get(run_id)
    if entry is None:
        yield None
        return
    lock, send = entry
    async with lock:
        yield send if _LATE_SINKS.get(run_id) is entry else None


def pending(run_id: str) -> dict[str, Any] | None:
    return _QUESTIONS.get(run_id)


def answer(run_id: str, text: str) -> bool:
    chosen = (text or "").strip()[:_MAX_Q]
    if not chosen:
        return False
    fut = _PENDING.get(run_id)
    if fut is None or fut.done():
        return False
    fut.set_result(chosen)
    return True


def cancel(run_id: str) -> None:
    fut = _PENDING.pop(run_id, None)
    _QUESTIONS.pop(run_id, None)
    if fut is not None and not fut.done():
        fut.cancel()


def _clean_options(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        label = str(item).strip()[:_MAX_OPT]
        if not label or label in seen:
            continue
        seen.add(label)
        out.append(label)
        if len(out) >= _MAX_OPTS:
            break
    return out


async def park(
    run_id: str,
    question: str,
    options: Any,
    emit: Any,
    *,
    timeout: float = ASK_TIMEOUT_SEC,
    require_answer: bool = False,
) -> dict[str, Any]:
    q = (question or "").strip()[:_MAX_Q]
    opts = _clean_options(options)
    if not q:
        return {"ok": False, "error": "question required"}
    if len(opts) < 2:
        return {"ok": False, "error": "need at least two options"}
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[str] = loop.create_future()
    # Pi can ask again before the preceding steer ack. Its receipt must
    # precede this begin or it would close the new question on replay.
    async with late_sink(run_id):
        _PENDING[run_id] = fut
        _QUESTIONS[run_id] = {"question": q, "options": opts}
    try:
        if emit is not None:
            await emit(
                "ui.prompt.begin",
                {
                    "source": "true-pi",
                    "waiting": True,
                    "text": q,
                    "options": opts,
                },
            )
        chosen = await asyncio.wait_for(fut, timeout=timeout)
        if emit is not None:
            await emit(
                "ui.prompt.end",
                {
                    "source": "true-pi",
                    "waiting": False,
                    "text": "已选",
                    "answer": chosen,
                },
            )
        return {"ok": True, "answer": chosen, "question": q}
    except TimeoutError:
        _QUESTIONS.pop(run_id, None)
        async with late_sink(run_id):
            if emit is not None:
                await emit(
                    "ui.prompt.end",
                    {
                        "source": "true-pi",
                        "waiting": False,
                        **({} if require_answer else {"pending": True}),
                        "text": "超时未选" if require_answer else "先按自己的判断往下做了，仍可回答",
                    },
                )
        # Explicit plan approval still needs the teacher; a preference does not.
        if require_answer:
            return {"ok": False, "error": "timeout", "question": q}
        return {
            "answered": False,
            "pending": True,
            "question": q,
            "note": (
                "老师 3 分钟内没有回答。按最稳妥、事后最容易改的做法继续，不要再问同一个问题；"
                "交付说明里写明这一处是你自己定的、按什么定的。"
                "老师稍后如果回答，会作为一条插话送到你这里，到时按老师的答案调整。"
            ),
        }
    except asyncio.CancelledError:
        if emit is not None:
            await emit(
                "ui.prompt.end",
                {"source": "true-pi", "waiting": False, "text": "已取消"},
            )
        raise
    finally:
        _PENDING.pop(run_id, None)
        _QUESTIONS.pop(run_id, None)
