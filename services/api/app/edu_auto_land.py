"""#1175 PR-3: a finished run lands its page / material artifacts as grey
drafts in the school field the conversation is bound to.

Thin adapter over the existing ``membership/land`` call (app.edu_school):

* The only switch is ``edu_named_bind.field_id`` — the teacher named the field
  in the conversation (``edu_save_to_field``), or edu's 「去办」 handed it over.
  No bound field → nothing leaves Pico, one ledger line says so; Pico never
  guesses a destination.
* Images only land when the person names them: a run's illustrations must not
  pile up in the field's drafts (edu-core#11553).
* Copy mode: the Pico artifact stays in 「我的文件」; edu gets a grey draft.
  Publishing (green / public) stays in edu — edu refuses silent green.
* Landing never flips the run. Each outcome is one ledger event
  (``artifact.landed`` / ``artifact.land_failed``) so the person can see
  what reached the school field; the reply body has already streamed.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import Principal
from app.db import ArtifactRow, EventRow, RunRow, TaskRow, append_event

logger = logging.getLogger(__name__)

LANDED_EVENT = "artifact.landed"
FAILED_EVENT = "artifact.land_failed"
SKIPPED_EVENT = "artifact.land_skipped"
AUTO_LAND_ISS = "pico-auto-land"
# The same person's write ticket is minted from school_id + membership_id;
# scopes here only shape the local Principal, not the edu ticket.
AUTO_LAND_SCOPES = ["ai:read", "ai:run"]
MAX_ARTIFACTS_PER_RUN = 20


async def saved_names(session: AsyncSession, run: RunRow) -> set[str]:
    """What this run's conversation saved into school fields, by the names the files got there (#2012)."""
    task = await session.get(TaskRow, run.task_id)
    same = TaskRow.conversation_id == task.conversation_id if task.conversation_id else TaskRow.id == task.id
    mine = select(RunRow.id).join(TaskRow, RunRow.task_id == TaskRow.id)
    mine = mine.where(TaskRow.school_id == task.school_id, TaskRow.membership_id == task.membership_id, same)
    rows = await session.scalars(select(EventRow).where(EventRow.run_id.in_(mine), EventRow.type == LANDED_EVENT))
    return {row.payload["saved_as"] for row in rows if "saved_as" in row.payload}


async def land_and_record(
    session: AsyncSession,
    run_id: str,
    principal: Principal,
    *,
    title: str,
    inline: str | None,
    encoding: str | None,
    field_id: str,
    conversation_id: str,
    artifact_id: str = "",
    task_id: str = "",
    field_before: str | None = None,
) -> dict[str, Any]:
    """Land one file (as the ledger stores it) and write its event. The same bytes under the
    same name go to one field once per run: saved when the teacher named it
    (edu_save_to_field), then met again when the run ends."""
    from app.artifact_store import decode_artifact_payload
    from app.edu_school import land_generated_artifact

    payload: dict[str, Any] = {
        "artifact_id": artifact_id,
        "title": title,
        "field_id": field_id,
        "mode": "copy",
        **({} if field_before is None else {"field_before": field_before}),
    }
    try:
        raw = decode_artifact_payload(inline, encoding)
        payload["sha256"] = hashlib.sha256(raw).hexdigest()
        landed_before = await session.scalars(
            select(EventRow).where(EventRow.run_id == run_id, EventRow.type == LANDED_EVENT)
        )
        for row in landed_before:
            if all(row.payload.get(key) == payload[key] for key in ("field_id", "title", "sha256")):
                return row.payload
        outcome = await land_generated_artifact(
            principal,
            title=title,
            content=raw,
            field_id=field_id,
            conversation_id=conversation_id,
            artifact_id=artifact_id,
            task_id=task_id,
            session=session,
        )
    except Exception as exc:  # one bad artifact must not stop the rest
        logger.exception("land failed for artifact %s in run %s", artifact_id, run_id)
        outcome = {
            "ok": False,
            "landed": False,
            "code": "auto_land.error",
            "error": str(exc)[:200],
        }
    landed = outcome.get("landed") is True
    payload["landed"] = landed
    payload["code"] = str(outcome.get("code") or ("landed" if landed else "edu.land_failed"))
    if landed:
        payload["edu_id"] = outcome.get("id")
        payload["saved_as"] = outcome.get("title") or title  # the field numbers a name it already has
        payload["kind"] = outcome.get("kind") or ""
        payload["zone"] = outcome.get("zone") or "draft"
    else:
        payload["error"] = str(outcome.get("error") or outcome.get("user_message") or "")[:300]
    await append_event(session, run_id, LANDED_EVENT if landed else FAILED_EVENT, payload)
    return payload


async def auto_land_run_artifacts(session: AsyncSession, run_id: str) -> list[dict[str, Any]]:
    """Land this run's page / material artifacts into the bound field.

    Returns one result dict per attempted artifact. Must be called after the
    run's terminal status is committed; it opens its own transactions so the
    edu round-trip never holds a write lock (#1135).
    """
    from app.edu_school import (
        _BOOKKEEPING,
        _IMAGE_EXT,
        classify_land_kind,
        load_named_field_id,
    )

    run = await session.get(RunRow, run_id)
    if run is None or run.status != "succeeded":
        return []
    task = await session.get(TaskRow, run.task_id)
    if task is None:
        return []
    convo = str(task.conversation_id or "").strip()
    if not convo:
        return []
    field_id = await load_named_field_id(session, task.school_id, task.membership_id, convo)
    landed = select(EventRow).where(EventRow.run_id == run_id, EventRow.type == LANDED_EVENT)
    named = [row.payload for row in await session.scalars(landed.order_by(EventRow.seq))]
    if named:  # a field named in this run is for the turns to come: end with the one it began with
        field_id = named[0].get("field_before", field_id)
    done = {(row["title"], row["sha256"]) for row in named}
    rows = (
        (
            await session.execute(
                select(ArtifactRow)
                .where(ArtifactRow.run_id == run.id)
                .order_by(ArtifactRow.created_at, ArtifactRow.id)
            )
        )
        .scalars()
        .all()
    )
    candidates = [
        row
        for row in rows
        if str(row.title or "").strip()
        and str(row.title or "").strip() not in _BOOKKEEPING
        and classify_land_kind(str(row.title or "")) in {"page", "material"}
        and str(row.title or "").strip().lower().rsplit(".", 1)[-1] not in _IMAGE_EXT
        and (str(row.title or "").strip(), row.content_sha256) not in done
    ]
    if not candidates:
        return []
    if not field_id:
        await append_event(
            session,
            run.id,
            SKIPPED_EVENT,
            {
                "skipped": len(candidates),
                "titles": [str(row.title or "")[:120] for row in candidates[:50]],
                "reason": "没选部门，没存进学校",
            },
        )
        return []
    principal = Principal(
        school_id=task.school_id,
        membership_id=task.membership_id,
        scopes=list(AUTO_LAND_SCOPES),
        iss=AUTO_LAND_ISS,
        aud="pico-api",
        exp=0,
        raw={},
    )
    results: list[dict[str, Any]] = []
    for artifact in candidates[:MAX_ARTIFACTS_PER_RUN]:
        results.append(
            await land_and_record(
                session,
                run.id,
                principal,
                title=str(artifact.title or "").strip(),
                inline=artifact.inline,
                encoding=artifact.content_encoding,
                field_id=field_id,
                conversation_id=convo,
                artifact_id=artifact.id,
                task_id=str(task.id),
            )
        )
    dropped = candidates[MAX_ARTIFACTS_PER_RUN:]
    if dropped:
        # Honest ledger: say which ones did not go, instead of silently stopping.
        await append_event(
            session,
            run.id,
            SKIPPED_EVENT,
            {
                "field_id": field_id,
                "skipped": len(dropped),
                "titles": [str(row.title or "")[:120] for row in dropped[:50]],
                "reason": f"每次最多落 {MAX_ARTIFACTS_PER_RUN} 份，其余请在我的文件里手动转存",
            },
        )
    return results


async def auto_land_after_run(session: AsyncSession, run_id: str) -> None:
    """Best-effort hook for the run finalizers. Never raises."""
    try:
        await auto_land_run_artifacts(session, run_id)
    except Exception:
        logger.exception("auto land skipped for run %s", run_id)
        try:
            await session.rollback()
        except Exception:
            logger.exception("auto land rollback failed for run %s", run_id)


def schedule_auto_land(run_id: str) -> asyncio.Task[None] | None:
    """Finalizer hook. Lands in the background so the reply's last chunk is
    never held by an edu round-trip (write timeout ≥ 20 s per artifact).
    Tracked as inflight so prod-update drains it like a run. Never raises."""
    try:
        from app.db import session_factory
        from app.run_service import _track_inflight

        async def _job() -> None:
            async with session_factory()() as session:
                await auto_land_after_run(session, run_id)

        task = asyncio.create_task(_job())
        _track_inflight(task)
        return task
    except Exception:
        logger.exception("auto land not scheduled for run %s", run_id)
        return None
