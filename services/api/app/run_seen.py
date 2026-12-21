"""Which finished runs the teacher has already seen (#1926)."""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app import run_service
from app.auth import Principal, require_scope
from app.db import RunRow, _utcnow, get_runs_seen_at_cutoff, get_session

router = APIRouter(tags=["runs"])

TERMINAL_RUN_STATUSES = ("succeeded", "failed", "cancelled")


def effective_seen_at(run: RunRow, cutoff: datetime | None) -> datetime | None:
    """Stored mark, else the end time of a run that finished before the upgrade watermark."""
    if run.seen_at is not None:
        return run.seen_at
    if run.status in TERMINAL_RUN_STATUSES and cutoff is not None:
        ts = run.ended_at or run.created_at
        if ts is not None and ts <= cutoff:
            return ts
    return None


@router.post("/v1/runs/{run_id}/seen")
async def mark_run_seen(
    run_id: str,
    principal: Principal = Depends(require_scope("ai:run")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    run = await run_service.get_run_for_principal(session, run_id, principal)
    if run is not None and run.status in TERMINAL_RUN_STATUSES:
        seen = effective_seen_at(run, await get_runs_seen_at_cutoff(session))
        if seen is not None:
            return {"run_id": run.id, "seen_at": seen.isoformat()}
        # Writing from a stale WAL read snapshot fails with SQLITE_BUSY_SNAPSHOT (#1135).
        await session.rollback()
        await session.execute(
            update(RunRow)
            .where(RunRow.id == run_id, RunRow.seen_at.is_(None))
            .where(RunRow.status.in_(TERMINAL_RUN_STATUSES))
            .values(seen_at=_utcnow())
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        run = await session.get(RunRow, run_id)
        if run is not None and run.seen_at is not None:
            return {"run_id": run.id, "seen_at": run.seen_at.isoformat()}
    if run is None:
        raise HTTPException(404, {"code": "run.not_found", "message": "未找到该任务轮次"})
    raise HTTPException(
        409, {"code": "run.not_terminal", "message": "任务尚未结束，暂不能标记已看"}
    )
