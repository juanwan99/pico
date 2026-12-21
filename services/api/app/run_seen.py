"""Mark terminal runs as seen so unread sidebar indicators persist across restarts."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app import run_service
from app.auth import Principal, require_scope
from app.db import RunRow, get_session

router = APIRouter(tags=["runs"])

TERMINAL_RUN_STATUSES = ("succeeded", "failed", "cancelled")


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=404, detail={"code": "run.not_found", "message": "未找到该任务轮次"}
    )


def _not_terminal(status: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "run.not_terminal",
            "message": "任务尚未结束，暂不能标记已看",
            "status": status,
        },
    )


@router.post("/v1/runs/{run_id}/seen")
async def mark_run_seen(
    run_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    run = await run_service.get_run_for_principal(session, run_id, principal)
    if run is None:
        raise _not_found()
    if run.status not in TERMINAL_RUN_STATUSES:
        raise _not_terminal(run.status)
    if run.seen_at is not None:
        return {"run_id": run.id, "seen_at": run.seen_at.isoformat()}

    # Close the read snapshot before writing so SQLite WAL waits instead of
    # raising SQLITE_BUSY_SNAPSHOT when another run commits in between (#1135).
    await session.rollback()
    now = _utcnow()
    await session.execute(
        update(RunRow)
        .where(
            RunRow.id == run_id,
            RunRow.status.in_(TERMINAL_RUN_STATUSES),
            RunRow.seen_at.is_(None),
        )
        .values(seen_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    refreshed = await session.get(RunRow, run_id)
    if refreshed is None:
        raise _not_found()
    if refreshed.seen_at is None:
        raise _not_terminal(refreshed.status)
    return {"run_id": refreshed.id, "seen_at": refreshed.seen_at.isoformat()}
