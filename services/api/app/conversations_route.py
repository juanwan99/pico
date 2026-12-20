"""Read recent persisted conversation turns directly from tasks/runs/events."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pico_orchestrator.redact import redact_tenant_text
from sqlalchemy import and_, exists, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth import Principal, require_scope
from app.db import UPLOAD_TASK_PREFIX, EventRow, RunRow, TaskRow, get_session
from app.run_service import ALLOWED_TASK_SOURCES

router = APIRouter(tags=["conversations"])


_BLANK_CHARS = " \t\r\n\x0b\x0c\u00a0\u3000"


def _nonempty_final_text():
    return and_(
        func.json_type(EventRow.payload_json, "$.text") == "text",
        func.trim(func.json_extract(EventRow.payload_json, "$.text"), _BLANK_CHARS) != "",
        func.coalesce(func.json_extract(EventRow.payload_json, "$.kind"), "") != "error",
    )


def _recoverable_run():
    # The existing status event is the code's source; RunRow has no code column.
    status_event = aliased(EventRow)
    return or_(
        RunRow.status == "succeeded",
        and_(
            RunRow.status == "failed",
            exists(
                select(1).where(
                    status_event.run_id == RunRow.id,
                    status_event.type == "run.status",
                    func.json_extract(status_event.payload_json, "$.status") == "failed",
                    func.json_extract(status_event.payload_json, "$.code") == "output.truncated",
                ).correlate(RunRow)
            ),
        ),
    )


def _has_recoverable_final():
    # Keep the outer scan on tasks and probe runs/events through their parent indexes.
    return exists(
        select(1).where(
            RunRow.task_id == TaskRow.id,
            _recoverable_run(),
            exists(
                select(1).where(
                    EventRow.run_id == RunRow.id,
                    EventRow.type == "message.final",
                    _nonempty_final_text(),
                )
            ),
        )
    )


async def _latest_conversation_id(
    session: AsyncSession, principal: Principal, source: str
) -> str | None:
    cid = (
        await session.execute(
            select(TaskRow.conversation_id)
            .where(
                TaskRow.school_id == principal.school_id,
                TaskRow.membership_id == principal.membership_id,
                TaskRow.source == source,
                TaskRow.conversation_id.is_not(None),
                TaskRow.conversation_id != "",
                not_(TaskRow.title.startswith(UPLOAD_TASK_PREFIX, autoescape=True)),
                _has_recoverable_final(),
            )
            .order_by(TaskRow.created_at.desc(), TaskRow.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return str(cid) if cid else None


@router.get("/v1/conversations/recent")
async def get_recent_conversation(
    source: str = "sidebar",
    conversation_id: str | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    principal: Principal = Depends(require_scope("ai:read")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if source not in ALLOWED_TASK_SOURCES:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "conversation.invalid_source",
                "message": "source 只支持 sidebar 或 mobile",
            },
        )
    requested = (conversation_id or "").strip()
    if len(requested) > 128:
        raise HTTPException(
            status_code=400,
            detail={"code": "conversation.invalid_id", "message": "无效的对话编号"},
        )
    cid = requested or await _latest_conversation_id(session, principal, source)
    if not cid:
        return {"conversation_id": None, "turns": []}

    task_rows = list(
        (
            await session.execute(
                select(TaskRow)
                .where(
                    TaskRow.school_id == principal.school_id,
                    TaskRow.membership_id == principal.membership_id,
                    TaskRow.source == source,
                    TaskRow.conversation_id == cid,
                    not_(TaskRow.title.startswith(UPLOAD_TASK_PREFIX, autoescape=True)),
                    _has_recoverable_final(),
                )
                .order_by(TaskRow.created_at.desc(), TaskRow.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    if not task_rows:
        return {"conversation_id": cid, "turns": []}

    task_ids = [t.id for t in task_rows]
    # Keep runs lookup strictly on ix_runs_task_id; SQLite turns task_id IN + OR
    # into a full ix_runs_status MULTI-INDEX OR scan when runs stats are absent (#1880).
    all_runs = list(
        (
            await session.execute(
                select(RunRow)
                .where(RunRow.task_id.in_(task_ids))
                .order_by(RunRow.created_at.desc(), RunRow.id.desc())
            )
        )
        .scalars()
        .all()
    )
    failed_ids = [r.id for r in all_runs if r.status == "failed"]
    truncated_failed_ids: set[str] = set()
    if failed_ids:
        truncated_failed_ids = set(
            (
                await session.execute(
                    select(EventRow.run_id).where(
                        EventRow.run_id.in_(failed_ids),
                        EventRow.type == "run.status",
                        func.json_extract(EventRow.payload_json, "$.status") == "failed",
                        func.json_extract(EventRow.payload_json, "$.code") == "output.truncated",
                    )
                )
            )
            .scalars()
            .all()
        )
    run_rows = [
        r
        for r in all_runs
        if r.status == "succeeded" or (r.status == "failed" and r.id in truncated_failed_ids)
    ]
    runs_by_task: dict[str, list[RunRow]] = {}
    for run in run_rows:
        runs_by_task.setdefault(run.task_id, []).append(run)

    run_ids = [r.id for r in run_rows]
    final_by_run: dict[str, dict[str, Any]] = {}
    if run_ids:
        ev_rows = (
            (
                await session.execute(
                    select(EventRow)
                    .where(
                        EventRow.run_id.in_(run_ids),
                        EventRow.type == "message.final",
                        _nonempty_final_text(),
                    )
                    .order_by(EventRow.seq.desc())
                )
            )
            .scalars()
            .all()
        )
        for ev in ev_rows:
            if ev.run_id in final_by_run:
                continue
            payload = ev.payload
            if isinstance(payload, dict) and str(payload.get("text") or "").strip():
                final_by_run[ev.run_id] = payload

    turns: list[dict[str, Any]] = []
    for task in reversed(task_rows):
        picked = next(
            (
                (r, final_by_run[r.id])
                for r in runs_by_task.get(task.id, ())
                if r.id in final_by_run
            ),
            None,
        )
        if picked is None:
            continue
        run, payload = picked
        raw_prompt = str(payload.get("prompt") or run.prompt or "")
        turns.append(
            {
                "task_id": task.id,
                "run_id": run.id,
                "prompt": redact_tenant_text(
                    raw_prompt,
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                ),
                "reply": redact_tenant_text(
                    str(payload.get("text") or ""),
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                ),
                "created_at": task.created_at.isoformat() if task.created_at else None,
            }
        )
    return {"conversation_id": cid, "turns": turns}
