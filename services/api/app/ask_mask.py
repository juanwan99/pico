"""A password the AI typed into a page becomes *** in the teacher's ask (edu-core#11313).

The sidecar only says which boxes were password boxes; the browser hand matches them to its
own arguments and calls ``mask_ask``. An ask written at the end of the turn uses ``take_typed``.
The workbench keeps its own copy of the chat and has it masked here once its turn is over.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterable
from typing import Any

from pi_runner.session_mask import MASK, mask_values
from pico_orchestrator.delivery_policy import DELIVERY_BASIS_KEY
from sqlalchemy import and_, select

from app.db import EventRow, RunRow, TaskRow, lock_sqlite_writer, session_factory

# What the teacher said, by event: a choice, a mid-run message, the shown ask.
_ASK_EVENTS = ("ui.prompt.end", "run.steer", "message.final")
_ASK_KEYS = ("text", "answer", "prompt")
# run_id → passwords typed in that run. In memory only, dropped when the run ends.
_typed: dict[str, set[str]] = {}
# run_id → (its conversation, the same passwords), kept a little longer: the workbench asks
# after the run has ended.
_chats: dict[str, tuple[tuple[str, str, str], set[str]]] = {}
CHAT_KEEP_S = 600
# What was said, in a workbench message, its parts, or the parts a summary holds. Other keys
# are links and ids.
_SAID_KEYS = ("text", "think", "steer", "error", "content", "quotes", "summary")


def typed_in(run_id: str) -> set[str]:
    return set(_typed.get(run_id, ()))


def take_typed(run_id: str) -> set[str]:
    if run_id in _chats:
        asyncio.get_running_loop().call_later(CHAT_KEEP_S, _chats.pop, run_id, None)
    return _typed.pop(run_id, set())


def typed_in_chat(chat: tuple[str, str, str]) -> set[str]:
    return {v for key, values in _chats.values() if key == chat for v in values}


def _words(text: str) -> str:
    """What a title is cut from: no 【…】 markers; spaces are not compared."""
    return "".join(re.sub(r"【[^】]+】", "", text).split())


def _mask_title(title: str, messages: list[dict[str, Any]], values: set[str]) -> str:
    """The workbench cuts the first message into a title: a password cut there is only half.
    It is one only if a message says the whole title and goes on with the rest."""
    cut = title.removesuffix("…")
    asks = [_words(m.get("text") or "") for m in messages] if cut != title else []
    halves = (
        v[:n]
        for v in values
        for n in range(1, len(v))
        if cut.endswith(v[:n]) and any(_words(cut + v[n:]) in ask for ask in asks)
    )
    half = max(halves, key=len, default="")
    if not half:
        return mask_values(title, values)
    return f"{mask_values(cut.removesuffix(half), values)}{MASK}…"


def _mask_said(said: Any, values: set[str]) -> Any:
    if isinstance(said, str):
        return mask_values(said, values)
    if isinstance(said, list):
        return [_mask_said(part, values) for part in said]
    if isinstance(said, dict):
        return {k: _mask_said(v, values) if k in _SAID_KEYS else v for k, v in said.items()}
    return said


def mask_chat(title: str, messages: list[dict[str, Any]], values: set[str]) -> dict[str, Any]:
    """The title, and the messages that change: the workbench writes just those back."""
    clean = [(message, _mask_said(message, values)) for message in messages]
    return {
        "title": _mask_title(title, messages, values),
        "messages": [new for old, new in clean if new != old],
    }


async def mask_ask(run_id: str, values: Iterable[str]) -> None:
    """Every stored ask of this teacher's conversation: the password may have been given
    turns before the AI typed it."""
    values = {v for v in values if v}
    if not values:
        return
    _typed.setdefault(run_id, set()).update(values)
    async with session_factory()() as session:
        await lock_sqlite_writer(session)
        task = await session.scalar(select(TaskRow).join(RunRow).where(RunRow.id == run_id))
        if task is None:
            return
        if task.conversation_id:
            chat = (task.school_id, task.membership_id, task.conversation_id)
            _chats.setdefault(run_id, (chat, set()))[1].update(values)
        same = (
            and_(
                TaskRow.school_id == task.school_id,
                TaskRow.membership_id == task.membership_id,
                TaskRow.conversation_id == task.conversation_id,
            )
            if task.conversation_id
            else TaskRow.id == task.id
        )
        rows = (await session.execute(select(RunRow, TaskRow).join(TaskRow).where(same))).all()
        for run, owner in rows:
            clean = mask_values(run.prompt, values)
            # The title is the ask's first 80 characters: a password cut there would not match.
            cut = owner.title == run.prompt[:80]
            owner.title = clean[:80] if cut else mask_values(owner.title, values)
            run.prompt = clean
            usage = json.loads(run.token_usage_json or "{}")
            basis = usage.get(DELIVERY_BASIS_KEY)
            if basis and (asked := mask_values(basis["teacher_prompt"], values)) != basis["teacher_prompt"]:
                basis["teacher_prompt"] = asked
                run.token_usage_json = json.dumps(usage, ensure_ascii=False)
        # By run id: joined to the conversation instead, SQLite reads every event of these types.
        events = await session.scalars(
            select(EventRow).where(
                EventRow.run_id.in_([run.id for run, _ in rows]), EventRow.type.in_(_ASK_EVENTS)
            )
        )
        for event in events:
            payload = event.payload
            said = {k: mask_values(payload[k], values) for k in _ASK_KEYS if isinstance(payload.get(k), str)}
            if any(payload[k] != v for k, v in said.items()):
                event.payload_json = json.dumps({**payload, **said}, ensure_ascii=False)
        await session.commit()
