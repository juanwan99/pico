"""Read-only school workbench daily aggregates from the existing AI ledger."""

import re
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, case, func, literal, literal_column, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import Principal, require_scope
from app.db import UPLOAD_TASK_PREFIX, ArtifactRow, EventRow, RunRow, TaskRow, get_session
from app.usage_ledger import _SHANGHAI, _day_bounds

router = APIRouter()


def _empty_counts() -> dict[str, int]:
    return {
        "tasks_created": 0,
        "runs_started": 0,
        "runs_succeeded": 0,
        "runs_paused": 0,
        "runs_failed": 0,
        "runs_cancelled": 0,
        "artifacts_created": 0,
        "active_members": 0,
    }


@router.get("/v1/usage/school-workbench-daily")
async def school_workbench_daily(
    date: str | None = None,
    days: int = Query(default=1, ge=1, le=31),
    principal: Principal = Depends(require_scope("ai:admin")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    day = datetime.now(_SHANGHAI).date().isoformat() if date is None else date
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise HTTPException(
            status_code=400,
            detail={"code": "usage.bad_day", "message": "day must be YYYY-MM-DD"},
        )
    _, end = _day_bounds(day)
    start = end - timedelta(days=days)
    school = TaskRow.school_id == principal.school_id
    # Literal, case-sensitive prefix comparison; LIKE would treat %/_ as wildcards.
    upload_task = func.substr(TaskRow.title, 1, len(UPLOAD_TASK_PREFIX)) == UPLOAD_TASK_PREFIX
    done_at = func.coalesce(RunRow.ended_at, RunRow.created_at)
    # Same predicate as db.is_teacher_material; origin and title are NOT NULL columns.
    teacher_material = or_(
        ArtifactRow.origin == "upload", and_(ArtifactRow.origin == "", upload_task),
    )
    latest_code = (
        select(func.json_extract(EventRow.payload_json, "$.code"))
        .where(EventRow.run_id == RunRow.id, EventRow.type == "run.status")
        .order_by(EventRow.seq.desc())
        .limit(1)
        .correlate(RunRow)
        .scalar_subquery()
    )
    paused = and_(
        RunRow.status == "succeeded",
        latest_code.in_(["spend.stop", "wall.stop"]),
    )
    terminal_metric = case(
        (paused, literal("runs_paused")),
        else_=literal("runs_") + RunRow.status,
    )
    activity = union_all(
        select(
            TaskRow.created_at.label("at"), TaskRow.membership_id,
            literal("tasks_created").label("metric"),
        ).where(school, ~upload_task, TaskRow.created_at >= start, TaskRow.created_at < end),
        select(RunRow.started_at, TaskRow.membership_id, literal("runs_started"))
        .join(TaskRow, TaskRow.id == RunRow.task_id)
        .where(
            school, ~upload_task, RunRow.started_at.is_not(None),
            RunRow.started_at >= start, RunRow.started_at < end,
        ),
        select(done_at, TaskRow.membership_id, terminal_metric)
        .join(TaskRow, TaskRow.id == RunRow.task_id)
        .where(
            school, ~upload_task,
            # Literal statuses let SQLite match ix_runs_terminal_done_at's partial predicate.
            RunRow.status.in_([
                literal_column("'succeeded'"), literal_column("'failed'"),
                literal_column("'cancelled'"),
            ]),
            done_at >= start, done_at < end,
        ),
        select(ArtifactRow.created_at, TaskRow.membership_id, literal("artifacts_created"))
        .join(TaskRow, TaskRow.id == ArtifactRow.task_id)
        .where(
            school, ~teacher_material, ArtifactRow.created_at >= start,
            ArtifactRow.created_at < end,
        ),
    ).subquery()
    # Drop fractional seconds before SQLite's date parser can round across midnight.
    # Shanghai has a fixed UTC+8 offset, matching usage_ledger._SHANGHAI.
    local_day = func.date(func.substr(activity.c.at, 1, 19), "+8 hours")
    query = select(
        local_day, activity.c.membership_id, activity.c.metric, func.count(),
    ).group_by(local_day, activity.c.membership_id, activity.c.metric)
    first_day = start.replace(tzinfo=UTC).astimezone(_SHANGHAI).date()
    by_day = {
        (first_day + timedelta(days=offset)).isoformat(): _empty_counts()
        for offset in range(days)
    }
    totals = _empty_counts()
    daily_members = {key: set() for key in by_day}
    members = set()
    # One SELECT keeps all counters and member sets on the same ledger snapshot.
    for activity_day, member, metric, count in await session.execute(query):
        by_day[activity_day][metric] += count
        totals[metric] += count
        daily_members[activity_day].add(member)
        members.add(member)
    totals["active_members"] = len(members)
    for activity_day, counts in by_day.items():
        counts["active_members"] = len(daily_members[activity_day])
    return {
        "school_id": principal.school_id,
        "date": day,
        "days": days,
        "timezone": "Asia/Shanghai",
        "totals": totals,
        "by_day": [{"date": key, **counts} for key, counts in by_day.items()],
    }
