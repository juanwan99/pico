"""A password the AI typed into a page becomes *** in the teacher's ask (edu-core#11313).

The sidecar only says which boxes were password boxes; the browser hand matches them to its
own arguments and calls ``mask_ask``. An ask written at the end of the turn uses ``take_typed``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from pico_orchestrator.delivery_policy import DELIVERY_BASIS_KEY
from sqlalchemy import and_, select

from app.db import EventRow, RunRow, TaskRow, lock_sqlite_writer, session_factory

MASK = "***"
# What the teacher said, by event: a choice, a mid-run message, the shown ask.
_ASK_EVENTS = ("ui.prompt.end", "run.steer", "message.final")
_ASK_KEYS = ("text", "answer", "prompt")
# run_id → passwords typed in that run. In memory only, dropped when the run ends.
_typed: dict[str, set[str]] = {}


def mask_values(text: str, values: Iterable[str]) -> str:
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, MASK)
    return text


def take_typed(run_id: str) -> set[str]:
    return _typed.pop(run_id, set())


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
