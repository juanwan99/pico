"""Park a true-Pi turn until the teacher picks an option.

One verb, no second HITL OS. LibreChat answers via POST /v1/runs/{id}/ask-answer.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Self
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from app.db import EventRow

ASK_TIMEOUT_SEC = 180.0
_MAX_Q = 400
_MAX_OPT = 80
_MAX_OPTS = 6


class AskTimedOut(Exception):
    """HITL park expired with no answer. This is not a teacher choice."""

    def __init__(self, question: str = "") -> None:
        super().__init__("ask timeout")
        self.question = question or ""


_PARK_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_PENDING: dict[str, asyncio.Future[str]] = {}
_QUESTIONS: dict[str, dict[str, Any]] = {}
LateSink = Callable[["EventRow", str], Awaitable[None]]
_LATE_SINKS: dict[str, tuple[asyncio.Lock, LateSink]] = {}


class LateAnswer(str):
    """Carry the teacher's own words and begin ID through LiveTurn's string queue."""

    event_id: str
    answer: str

    def __new__(cls, begin: EventRow, answer: str) -> Self:
        text = (
            f"老师回答了你前面的问题「{begin.payload['text']}」：{answer}。"
            "按老师的答案调整，已经按自己判断做了的部分改成老师要的。"
        )
        item = super().__new__(cls, text)
        item.event_id = begin.id
        item.answer = answer
        return item


def questions(events: list[EventRow]) -> Iterator[tuple[EventRow, dict[str, Any] | None]]:
    """Newest choice first. A pending end cannot reopen a closed question."""
    end = None
    for event in reversed(events):
        if event.type == "ui.prompt.end":
            if end is None or end.get("pending") is True:
                end = event.payload
        elif event.type == "ui.prompt.begin" and event.payload.get("options"):
            yield event, end
            end = None


def _waiting_ended(require_answer: bool) -> dict[str, Any]:
    return {
        "source": "true-pi",
        "waiting": False,
        **({} if require_answer else {"pending": True}),
        "text": "超时未选" if require_answer else "先按自己的判断往下做了，仍可回答",
    }


def late_receipt(answer: str | None) -> dict[str, Any]:
    return {
        "source": "true-pi",
        "waiting": False,
        "late": True,
        "answer": answer,
        "text": "已收到回答，正在按你的选择调整",
    }


async def restore_after_restart(
    run_id: str, factory: Any, emit: Any, carried: list[str],
) -> list[str]:
    from app.run_service import list_events

    from pico_orchestrator.true_pi.client import PLAN_NEXT_QUESTION

    async with factory() as session:
        events = await list_events(session, run_id)
    injected = {
        e.payload["ask_event_id"]: e.payload.get("answer")
        for e in events if e.type == "run.steer" and "ask_event_id" in e.payload
    }
    # A model switch may already be carrying an accepted answer in this process.
    queued = {item.event_id for item in carried if isinstance(item, LateAnswer)}
    replay = []
    unanswered = []
    for index, (begin, end) in enumerate(questions(events)):
        if begin.id in injected:
            # Injection can precede the RPC ack and thus the closing receipt.
            if index == 0 and (end is None or end.get("pending")):
                await emit("ui.prompt.end", late_receipt(injected[begin.id]))
            continue
        if index == 0 and end is None:
            # Before require_answer was persisted, Pi used its fixed plan dialog.
            plan = begin.payload.get("require_answer", begin.payload["text"] == PLAN_NEXT_QUESTION)
            end = _waiting_ended(plan)
            await emit("ui.prompt.end", end)
        if end and end.get("pending"):
            unanswered.append(begin.payload["text"])
        elif end and end.get("late") and begin.id not in queued:
            replay.append(LateAnswer(begin, end["answer"]))
    carried[:0] = reversed(replay)
    return unanswered[::-1]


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
    free_text: bool = True,
    disconnect: asyncio.Task[None] | None = None,
) -> dict[str, Any]:
    q = (question or "").strip()[:_MAX_Q]
    opts = _clean_options(options)
    if not q:
        return {"ok": False, "error": "question required"}
    if len(opts) < 2:
        return {"ok": False, "error": "need at least two options"}
    async with _PARK_LOCKS.setdefault(run_id, asyncio.Lock()):
        return await _park(run_id, q, opts, emit, timeout, require_answer, free_text, disconnect)


async def _park(
    run_id: str, q: str, opts: list[str], emit: Any, timeout: float, require_answer: bool,
    free_text: bool, disconnect: asyncio.Task[None] | None,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[str] = loop.create_future()
    allow_free_text = bool(free_text)
    # Pi can ask again before the preceding steer ack. Its receipt must
    # precede this begin or it would close the new question on replay.
    async with late_sink(run_id):
        _PENDING[run_id] = fut
        _QUESTIONS[run_id] = {"question": q, "options": opts, "free_text": allow_free_text}
    try:
        if emit is not None:
            await emit(
                "ui.prompt.begin",
                {
                    "source": "true-pi",
                    "waiting": True,
                    "require_answer": require_answer,
                    "free_text": allow_free_text,
                    "text": q,
                    "options": opts,
                },
            )
        # Neither the timer nor a tool disconnect should cancel the answer
        # or interrupt a ledger write. Check the choice before yielding again.
        waiters = {fut} if disconnect is None else {fut, disconnect}
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if fut.done():
            chosen = fut.result()
            if emit is not None:
                await emit(
                    "ui.prompt.end",
                    {"source": "true-pi", "waiting": False, "text": "已选", "answer": chosen},
                )
            return {"ok": True, "answer": chosen, "question": q}
    except asyncio.CancelledError:
        from app.run_resume import shutting_down

        # Only explicit cancellation closes the question on a running API.
        if emit is not None and run_id not in _PENDING and not shutting_down():
            await emit(
                "ui.prompt.end",
                {"source": "true-pi", "waiting": False, "text": "已取消"},
            )
        raise
    finally:
        _PENDING.pop(run_id, None)
        _QUESTIONS.pop(run_id, None)

    async with late_sink(run_id):
        if emit is not None:
            await emit("ui.prompt.end", _waiting_ended(require_answer))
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
