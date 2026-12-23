"""Bind a school-side task (phone or sidebar) and its explicitly selected uploads."""

import logging
from typing import Annotated

from fastapi import HTTPException
from pico_orchestrator import ask_user
from pydantic import BeforeValidator
from sqlalchemy import not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import run_service
from app.auth import Principal
from app.db import (
    UPLOAD_TASK_PREFIX,
    ArtifactRow,
    RunRow,
    TaskRow,
    append_event,
    lock_sqlite_writer,
    new_id,
    session_factory,
)
from app.edu_files import _MAX_UPLOAD_INJECT, KIND_EXCERPT, RESERVED_CONVO

logger = logging.getLogger(__name__)


def _uploads(principal: Principal):
    return (
        select(TaskRow, ArtifactRow.id)
        .join(ArtifactRow, ArtifactRow.task_id == TaskRow.id)
        .where(
            TaskRow.school_id == principal.school_id,
            TaskRow.membership_id == principal.membership_id,
            TaskRow.title.startswith(UPLOAD_TASK_PREFIX),
            ArtifactRow.run_id.is_(None),
            ArtifactRow.origin.in_(("upload", "")),
            ArtifactRow.kind.notin_((KIND_EXCERPT, "kb_text")),
        )
    )


def _invalid_upload(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"code": "upload.invalid", "message": message})


def _validate_source(value: object) -> str:
    if value != "mobile":
        raise HTTPException(
            status_code=400,
            detail={"code": "task.invalid_source", "message": "source 只支持 mobile"},
        )
    return "mobile"


TaskSource = Annotated[str | None, BeforeValidator(_validate_source)]


async def kept_task(session: AsyncSession, principal: Principal, task_id: str) -> tuple[TaskRow, RunRow] | None:
    """The task already created under the caller's own number, with its latest run (#2015)."""
    task = await session.get(TaskRow, task_id)
    if task is None:
        return None
    if (task.school_id, task.membership_id) != (principal.school_id, principal.membership_id):
        raise HTTPException(status_code=409, detail={"code": "task.id_taken", "message": "这个任务编号已被占用"})
    return task, (await run_service.latest_runs_for_tasks(session, [task_id]))[task_id]


async def create_task(
    session: AsyncSession,
    principal: Principal,
    title: str,
    prompt: str,
    skill_id: str | None,
    source: str | None,
    upload_ids: list[str],
    conversation_id: str | None = None,
    task_id: str | None = None,
) -> tuple[TaskRow, RunRow]:
    if upload_ids and source is None:
        raise _invalid_upload("附件只能添加到学校交来的任务")
    if len(set(upload_ids)) != len(upload_ids):
        raise _invalid_upload("不能重复添加同一个附件")
    if len(upload_ids) > _MAX_UPLOAD_INJECT:
        raise _invalid_upload(f"最多可以添加 {_MAX_UPLOAD_INJECT} 个附件")

    raw_cid = ""
    if conversation_id is not None:
        raw_cid = conversation_id.strip()
        if not raw_cid:
            raise HTTPException(
                status_code=400,
                detail={"code": "task.invalid_conversation", "message": "无效的对话编号"},
            )
    if raw_cid and (len(raw_cid) > 128 or raw_cid in RESERVED_CONVO):
        raise HTTPException(
            status_code=404,
            detail={"code": "task.conversation_not_found", "message": "找不到该对话"},
        )
    if upload_ids or raw_cid or task_id:
        await lock_sqlite_writer(session)
    if task_id and (kept := await kept_task(session, principal, task_id)):
        return kept
    if raw_cid:
        sources = set(
            (
                await session.execute(
                    select(TaskRow.source)
                    .where(
                        TaskRow.school_id == principal.school_id,
                        TaskRow.membership_id == principal.membership_id,
                        TaskRow.conversation_id == raw_cid,
                        not_(TaskRow.title.startswith(UPLOAD_TASK_PREFIX, autoescape=True)),
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        valid_owner = source in sources if source is not None else sources == {None}
        if not valid_owner:
            raise HTTPException(
                status_code=404,
                detail={"code": "task.conversation_not_found", "message": "找不到该对话"},
            )
        resolved_cid: str | None = raw_cid
    else:
        resolved_cid = new_id() if source == "mobile" else None

    if upload_ids:
        if raw_cid:
            existing = await mobile_upload_rows(session, principal, raw_cid)
            if len(existing) + len(upload_ids) > _MAX_UPLOAD_INJECT:
                raise _invalid_upload(f"同一对话最多可以添加 {_MAX_UPLOAD_INJECT} 个附件")
        rows = await session.execute(_uploads(principal).where(ArtifactRow.id.in_(upload_ids)))
        uploads = {aid: upload for upload, aid in rows}
        for aid in upload_ids:
            if aid not in uploads:
                raise _invalid_upload(f"附件 {aid} 不可用，请重新上传")
        for upload in uploads.values():
            bound = upload.conversation_id or ""
            if not bound or bound.startswith("pending_"):
                upload.conversation_id = resolved_cid
            else:
                await _copy_upload(session, upload, resolved_cid)

    superseded: list[tuple[str, bool, bool]] = []
    if raw_cid:
        cancelled = await run_service.cancel_active_runs_for_conversation(
            session,
            school_id=principal.school_id,
            membership_id=principal.membership_id,
            conversation_id=raw_cid,
            commit=False,
        )
        superseded = [(str(r.run.id), r.request_recorded, r.status_changed) for r in cancelled]

    task, run = await run_service.create_task(
        session, principal, title, prompt, skill_id,
        conversation_id=resolved_cid, source=source, task_id=task_id,
    )
    for old_id, req_rec, status_chg in superseded:
        ask_user.cancel(old_id)
        try:
            async with session_factory()() as ev_session:
                if req_rec:
                    await append_event(
                        ev_session, old_id, "run.cancel_requested", {"source": "superseded"}
                    )
                if status_chg:
                    await append_event(
                        ev_session, old_id, "run.status", {"status": "cancelled", "reason": "superseded"}
                    )
        except Exception:
            logger.exception("superseded cancel event failed run=%s", old_id)
    await run_service.start_run_background(run.id, principal)
    return task, run


async def _copy_upload(session: AsyncSession, upload: TaskRow, conversation_id: str) -> None:
    """The file is already in another conversation (the sidebar's): both keep it."""
    copied = TaskRow(
        id=new_id(),
        school_id=upload.school_id,
        membership_id=upload.membership_id,
        title=upload.title,
        conversation_id=conversation_id,
    )
    session.add(copied)
    await session.flush()
    rows = await session.scalars(
        select(ArtifactRow).where(ArtifactRow.task_id == upload.id, ArtifactRow.kind != "kb_text")
    )
    for row in rows:
        session.add(
            ArtifactRow(
                id=new_id(),
                task_id=copied.id,
                kind=row.kind,
                title=row.title,
                inline=row.inline,
                content_encoding=row.content_encoding,
                content_sha256=row.content_sha256,
                byte_size=row.byte_size,
                origin=row.origin,
            )
        )


async def mobile_upload_rows(session: AsyncSession, principal: Principal, conversation_id: str):
    rows = await session.execute(
        _uploads(principal)
        .where(TaskRow.conversation_id == conversation_id)
        .order_by(ArtifactRow.created_at, ArtifactRow.id)
    )
    return [{"id": aid} for _, aid in rows]
