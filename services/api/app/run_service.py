"""Task/Run lifecycle + background agent execution."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.artifact_store import LedgerArtifactStore, artifact_version_time
from app.auth import Principal, payer_for
from app.db import (
    ArtifactRow,
    AuditRow,
    ChangeProposalRow,
    EventRow,
    RunRow,
    TaskRow,
    append_event,
    lock_sqlite_writer,
    new_id,
    session_factory,
)
from app.settings import get_settings

logger = logging.getLogger(__name__)

def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


_HIDDEN_DELIVERABLE_KINDS = ("edu_excerpt", "kb_text")
_SKIP_DELIVERABLE_TITLES = {"回复摘要", "summary", "run summary"}


async def run_has_deliverable(session: AsyncSession, run_id: str) -> bool:
    """True when this run already has a teacher-visible file (not excerpt/summary)."""
    rid = (run_id or "").strip()
    if not rid:
        return False
    result = await session.execute(
        select(ArtifactRow.kind, ArtifactRow.title).where(ArtifactRow.run_id == rid)
    )
    for kind, title in result.all():
        if kind in _HIDDEN_DELIVERABLE_KINDS:
            continue
        if (title or "").strip() in _SKIP_DELIVERABLE_TITLES:
            continue
        return True
    return False


# In-process run owners (Phase-1 single-node). Tracked so SIGTERM can drain.
_inflight_run_tasks: set[asyncio.Task[Any]] = set()
_cancel_on_shutdown_tasks: set[asyncio.Task[Any]] = set()


def _track_inflight(task: asyncio.Task[Any], *, cancel_on_shutdown: bool = False) -> None:
    def _done(t: asyncio.Task[Any]) -> None:
        _inflight_run_tasks.discard(t)
        _cancel_on_shutdown_tasks.discard(t)

    if task not in _inflight_run_tasks:
        _inflight_run_tasks.add(task)
        task.add_done_callback(_done)
    if cancel_on_shutdown:
        from app.run_resume import shutting_down

        _cancel_on_shutdown_tasks.add(task)
        if shutting_down():
            cancel_shutdown_runs()


def inflight_run_count() -> int:
    """Runs still owned by this process. Read by /health so prod-update can wait."""
    return sum(1 for t in _inflight_run_tasks if not t.done())


def _allow_inflight_to_finish() -> None:
    """Terminal writes and metering no longer need the workspace proxy listener."""
    _cancel_on_shutdown_tasks.discard(asyncio.current_task())


def cancel_shutdown_runs(
    *, loop: asyncio.AbstractEventLoop | None = None
) -> set[asyncio.Task[Any]]:
    """Cancel workspace execution at SIGTERM, before the server closes its listener."""
    pending = {
        t
        for t in _cancel_on_shutdown_tasks
        if not t.done() and (loop is None or t.get_loop() is loop)
    }
    for task in pending:
        if not task.cancelling():
            task.cancel()
    return pending


async def drain_inflight_runs(
    *, timeout_s: float = 45.0, cancel_shutdown_tasks: bool = False
) -> dict[str, int]:
    """Wait for in-process run tasks before process exit (B1 soft drain).

    Does not invent a second worker OS: only awaits tasks already scheduled
    in this event loop, then callers should reconcile any still-open ledger rows.
    """
    loop = asyncio.get_running_loop()
    pending = {t for t in _inflight_run_tasks if not t.done() and t.get_loop() is loop}
    if not pending:
        return {"waited": 0, "remaining": 0, "timed_out": 0}
    # The signal hook may already have cancelled execution; await its checkpoint once.
    shutdown_tasks = cancel_shutdown_runs(loop=loop) if cancel_shutdown_tasks else set()
    if shutdown_tasks:
        for result in await asyncio.gather(*shutdown_tasks, return_exceptions=True):
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                logger.error("in-flight run failed during shutdown cancellation", exc_info=result)
    pending -= shutdown_tasks
    done, still = (
        await asyncio.wait(pending, timeout=max(0.0, timeout_s)) if pending else (set(), set())
    )
    # Let cancellation finish writing checkpoints before another process takes over.
    for t in still:
        t.cancel()
    if still:
        for result in await asyncio.gather(*still, return_exceptions=True):
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                logger.error("in-flight run failed during shutdown cancellation", exc_info=result)
    return {
        "waited": len(done) + len(shutdown_tasks),
        "remaining": len(still),
        "timed_out": 1 if still else 0,
    }


@dataclass(frozen=True)
class CancelResult:
    run: RunRow
    request_recorded: bool
    status_changed: bool


def _json_dict(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _merge_token_usage(
    existing: str | None,
    usage: dict[str, Any] | None,
    skill_snapshot: dict[str, Any] | None,
) -> str:
    merged = _json_dict(existing)
    merged.update(usage or {})
    for key in list(merged):
        low = str(key).lower()
        if low in {
            "cost",
            "price",
            "currency",
            "charge",
            "amount",
            "billing",
            "rate",
            "scale",
            "formula",
            "per_token",
            "multiplier",
        }:
            merged.pop(key, None)
    if skill_snapshot:
        merged["skill_snapshot"] = skill_snapshot
    return json.dumps(merged, ensure_ascii=False)


def _usage_failure_metadata(error: Any, code: str | None = None) -> dict[str, Any] | None:
    """Keep the machine code and bounded detail on the failed usage row."""
    failure: dict[str, Any] = {}
    if code:
        failure["error_code"] = str(code)
    text = str(error or "").strip()
    if text:
        failure["error"] = text[:200]
    http_status = getattr(error, "status_code", None)
    if isinstance(http_status, int):
        failure["http_status"] = http_status
    return failure or None


async def bill_stopped_run(
    run_id: str,
    token_usage: dict[str, Any] | None,
    *,
    source: str,
    bill_to: str | None = None,
) -> None:
    """Meter a run the stop button already marked cancelled.

    ``request_cancel`` writes the terminal status before the runtime notices the
    stop and returns its usage, so the finisher's claim misses and used to skip
    the meter (#1158). The spend before the stop still happened. Idempotent:
    the usage row keeps its ``llm:{run_id}`` key.
    """
    from app.run_resume import SPEC_KEY
    from app.usage_ledger import emit_llm_usage_after_run

    factory = session_factory()
    async with factory() as session:
        run = await session.get(RunRow, run_id)
        if run is None or run.status != "cancelled":
            return
        usage = {k: v for k, v in (token_usage or {}).items() if k != "skill_snapshot"}
        merged = _json_dict(run.token_usage_json)
        merged.pop(SPEC_KEY, None)
        run.token_usage_json = _merge_token_usage(json.dumps(merged), usage, None)
        await session.commit()
    await emit_llm_usage_after_run(
        run_id,
        token_usage=token_usage or None,
        source=source,
        bill_to=bill_to,
    )


def _run_skill_snapshot(run: RunRow | None) -> dict[str, Any] | None:
    if run is None:
        return None
    snapshot = _json_dict(run.token_usage_json).get("skill_snapshot")
    return snapshot if isinstance(snapshot, dict) else None


def _skill_s7_payload(
    *,
    prompt: str,
    final_text: str | None,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    return {
        "title": "S7 变更提案（skill.write_s7）",
        "summary": (final_text or "skill.write_s7 requested a controlled change proposal.")[:1000],
        "payload": {
            "skill_snapshot": snapshot,
            "prompt": prompt[:2000],
            "final_text": (final_text or "")[:4000],
        },
    }


async def create_task(
    session: AsyncSession,
    principal: Principal,
    title: str,
    prompt: str,
    skill_id: str | None = None,
    *,
    conversation_id: str | None = None,
    source: str | None = None,
    task_id: str | None = None,
) -> tuple[TaskRow, RunRow]:
    from pico_orchestrator.delivery_policy import DELIVERY_BASIS_KEY
    from pico_orchestrator.skill_policy import snapshot_for_skill

    skill_snapshot = snapshot_for_skill(skill_id)
    # Within a conversation a task description shares the chat turns' teacher input.
    basis = None
    if conversation_id and source is None:
        basis = {DELIVERY_BASIS_KEY: {"teacher_prompt": prompt, "input_files": []}}
    task = TaskRow(
        id=task_id or new_id(),
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        title=title or (prompt[:80] if prompt else "untitled"),
        conversation_id=conversation_id,
        source=source,
    )
    session.add(task)
    await session.flush()
    run = RunRow(
        id=new_id(),
        task_id=task.id,
        status="queued",
        prompt=prompt,
        model="",
        token_usage_json=_merge_token_usage(None, basis, skill_snapshot),
    )
    session.add(run)
    await session.commit()
    await session.refresh(task)
    await session.refresh(run)
    return task, run


async def get_task_for_principal(
    session: AsyncSession, task_id: str, principal: Principal
) -> TaskRow | None:
    row = await session.get(TaskRow, task_id)
    if row is None:
        return None
    if row.school_id != principal.school_id:
        return None
    # Personal workspace: same school is not enough — owner membership must match.
    if row.membership_id != principal.membership_id:
        return None
    return row


async def get_run_for_principal(
    session: AsyncSession, run_id: str, principal: Principal
) -> RunRow | None:
    run = await session.get(RunRow, run_id)
    if run is None:
        return None
    task = await session.get(TaskRow, run.task_id)
    if task is None:
        return None
    if task.school_id != principal.school_id:
        return None
    if task.membership_id != principal.membership_id:
        return None
    return run


async def list_tasks(
    session: AsyncSession,
    principal: Principal,
    *,
    conversation_id: str | None = None,
) -> list[TaskRow]:
    query = select(TaskRow).where(
        TaskRow.school_id == principal.school_id,
        TaskRow.membership_id == principal.membership_id,
    )
    if conversation_id:
        query = query.where(TaskRow.conversation_id == conversation_id)
    result = await session.execute(query.order_by(TaskRow.created_at.desc()).limit(50))
    return list(result.scalars().all())


ALLOWED_TASK_SOURCES = frozenset({"mobile", "sidebar"})


async def list_tasks_page(
    session: AsyncSession,
    principal: Principal,
    *,
    conversation_id: str | None = None,
    source: str | None = None,
    limit: int = 50,
    before: str | None = None,
) -> tuple[list[TaskRow], bool]:
    query = select(TaskRow).where(
        TaskRow.school_id == principal.school_id,
        TaskRow.membership_id == principal.membership_id,
    )
    if conversation_id:
        query = query.where(TaskRow.conversation_id == conversation_id)
    if source is not None:
        query = query.where(TaskRow.source == source)
    if before:
        cursor = await get_task_for_principal(session, before, principal)
        if cursor is None:
            raise ValueError("invalid_cursor")
        query = query.where(
            or_(
                TaskRow.created_at < cursor.created_at,
                and_(TaskRow.created_at == cursor.created_at, TaskRow.id < cursor.id),
            )
        )
    result = await session.execute(
        query.order_by(TaskRow.created_at.desc(), TaskRow.id.desc()).limit(limit + 1)
    )
    rows = list(result.scalars().all())
    has_more = len(rows) > limit
    return rows[:limit], has_more


async def list_events(
    session: AsyncSession, run_id: str, *, after_seq: int = 0
) -> list[EventRow]:
    query = select(EventRow).where(EventRow.run_id == run_id)
    if after_seq > 0:
        query = query.where(EventRow.seq > after_seq)
    result = await session.execute(query.order_by(EventRow.seq.asc()))
    return list(result.scalars().all())


async def list_runs_for_task(session: AsyncSession, task_id: str) -> list[RunRow]:
    result = await session.execute(
        select(RunRow)
        .where(RunRow.task_id == task_id)
        .order_by(RunRow.created_at.desc())
    )
    return list(result.scalars().all())


async def latest_runs_for_tasks(
    session: AsyncSession, task_ids: list[str]
) -> dict[str, RunRow]:
    """Map task_id -> newest RunRow (one query; pick max created_at per task)."""
    if not task_ids:
        return {}
    result = await session.execute(
        select(RunRow)
        .where(RunRow.task_id.in_(task_ids))
        .order_by(RunRow.created_at.desc())
    )
    out: dict[str, RunRow] = {}
    for row in result.scalars().all():
        if row.task_id not in out:
            out[row.task_id] = row
    return out


async def request_cancel(
    session: AsyncSession, run: RunRow, *, commit: bool = True
) -> CancelResult:
    if run.status == "cancelled":
        return CancelResult(run=run, request_recorded=False, status_changed=False)
    if run.status not in ("queued", "preparing", "running"):
        raise ValueError("run is already terminal")

    request_was_pending = bool(run.cancel_requested)
    result = await session.execute(
        update(RunRow)
        .where(
            RunRow.id == run.id,
            RunRow.status.in_(("queued", "preparing", "running")),
        )
        .values(
            cancel_requested=1,
            status="cancelled",
            ended_at=_utcnow(),
            error=None,
        )
        .execution_options(synchronize_session=False)
    )
    if commit:
        await session.commit()
    await session.refresh(run)
    if result.rowcount == 1:
        return CancelResult(
            run=run,
            request_recorded=not request_was_pending,
            status_changed=True,
        )
    if run.status == "cancelled":
        return CancelResult(run=run, request_recorded=False, status_changed=False)
    raise ValueError("run is already terminal")


async def cancel_active_runs_for_task(
    session: AsyncSession, task_id: str
) -> list[CancelResult]:
    """Cancel every non-terminal run on a task (chat UI stop by task)."""
    rows = (
        await session.execute(
            select(RunRow).where(
                RunRow.task_id == task_id,
                RunRow.status.in_(("queued", "preparing", "running")),
            )
        )
    ).scalars().all()
    out: list[CancelResult] = []
    for run in rows:
        out.append(await request_cancel(session, run))
    return out


async def cancel_active_runs_for_conversation(
    session: AsyncSession,
    *,
    school_id: str,
    membership_id: str,
    conversation_id: str,
    commit: bool = True,
) -> list[CancelResult]:
    """Cancel this teacher's non-terminal runs in one conversation (#1250).

    A new message in a conversation whose last turn still runs takes over:
    the old box holds the workspace, so the new turn would otherwise wait
    ~65 s on outputs and then be refused ``runner.workspace_busy``.
    """
    if not conversation_id:
        return []
    rows = (
        await session.execute(
            select(RunRow)
            .join(TaskRow, TaskRow.id == RunRow.task_id)
            .where(
                TaskRow.school_id == school_id,
                TaskRow.membership_id == membership_id,
                TaskRow.conversation_id == conversation_id,
                RunRow.status.in_(("queued", "preparing", "running")),
            )
        )
    ).scalars().all()
    out: list[CancelResult] = []
    for run in rows:
        try:
            out.append(await request_cancel(session, run, commit=commit))
        except ValueError:
            continue  # finished between select and update
    return out


async def reconcile_orphaned_runs(
    session: AsyncSession, *conditions: ColumnElement[bool]
) -> dict[str, int]:
    """Finalize non-terminal runs whose in-process owner was lost on restart.

    Thin adapter: in-process asyncio owners die with the API process. We cannot
    resume mid-tool without a durable worker; we fail closed with a human
    ``user_message`` so UI never depends on the raw English error alone.
    """
    from pico_orchestrator.user_errors import enrich_fail_payload

    from app.run_resume import resumable
    from app.usage_ledger import _spent_usage_so_far, emit_llm_usage_after_run

    active = (
        await session.execute(
            select(RunRow).where(
                RunRow.status.in_(("queued", "preparing", "running")), *conditions
            )
        )
    ).scalars().all()
    counts = {"cancelled": 0, "failed": 0, "resumable": 0}
    spent_runs = []
    stopped_runs = []
    for run in active:
        if await resumable(session, run):
            # Left running: startup hands it back to the runtime (#1133).
            counts["resumable"] += 1
            continue
        has_file = await run_has_deliverable(session, run.id)
        if run.cancel_requested:
            run.status = "cancelled"
            run.error = None
            payload = enrich_fail_payload(
                {
                    "status": "cancelled",
                    "reason": "api_restart_reconciliation",
                    "code": "cancelled",
                },
                has_deliverable=has_file,
            )
        else:
            # Sum the last snapshot from each owner segment across API restarts.
            usage = await _spent_usage_so_far(session, run.id)
            if usage:
                run.token_usage_json = _merge_token_usage(run.token_usage_json, usage, None)
                spent_runs.append(run.id)
            run.status = "failed"
            # Technical detail for logs/API; UI prefers event user_message.
            run.error = "run owner was lost during API restart"
            payload = enrich_fail_payload(
                {
                    "status": "failed",
                    "reason": "api_restart_reconciliation",
                    "error": run.error,
                    "code": "api.restart",
                },
                has_deliverable=has_file,
            )
        if run.cancel_requested:
            usage = await _spent_usage_so_far(session, run.id)
            if usage:
                stopped_runs.append((run.id, usage))
        run.ended_at = _utcnow()
        counts[run.status] += 1
        await append_event(
            session,
            run.id,
            "run.status",
            payload,
            commit=False,
        )
    await session.commit()
    for run_id, usage in stopped_runs:
        await bill_stopped_run(run_id, usage, source="run_service")
    for run_id in spent_runs:
        await emit_llm_usage_after_run(run_id, source="run_service")
    return counts


async def retry_failed_run(session: AsyncSession, source_run: RunRow) -> RunRow:
    """Create a distinct ledger Run from a terminal Run's immutable context.

    Allowed sources: failed | succeeded | cancelled (H8: 成功态「再跑一次」).
    Active runs (queued/preparing/running) are rejected below via active check.
    """
    if source_run.status not in ("failed", "succeeded", "cancelled"):
        raise ValueError("only terminal runs can be retried")

    active = await session.execute(
        select(RunRow.id).where(
            RunRow.task_id == source_run.task_id,
            RunRow.status.in_(("queued", "preparing", "running")),
        ).limit(1)
    )
    if active.scalar_one_or_none() is not None:
        raise RuntimeError("task already has an active run")

    from pico_orchestrator.delivery_policy import DELIVERY_BASIS_KEY, delivery_basis_of

    basis = delivery_basis_of(source_run)
    retry_run = RunRow(
        id=new_id(),
        task_id=source_run.task_id,
        status="queued",
        prompt=source_run.prompt,
        model="",
        token_usage_json=_merge_token_usage(
            None,
            {DELIVERY_BASIS_KEY: basis} if basis is not None else None,
            _run_skill_snapshot(source_run),
        ),
    )
    session.add(retry_run)
    await session.flush()
    await append_event(
        session,
        source_run.id,
        "run.retry_requested",
        {"retry_run_id": retry_run.id},
        commit=False,
    )
    await append_event(
        session,
        retry_run.id,
        "run.retry_created",
        {"source_run_id": source_run.id},
        commit=False,
    )
    await session.commit()
    await session.refresh(retry_run)
    return retry_run


async def start_run_background(run_id: str, principal: Principal) -> None:
    """Schedule agent loop in-process (Phase 1 single-node)."""
    task = asyncio.create_task(_execute_run(run_id, principal))
    _track_inflight(task)


async def mobile_turn_caps(caps: Any, principal: Principal, conversation_id: str) -> Any:
    """A mobile conversation's uploads: images for the model, every file for the workspace box.

    Rebuilt every time the turn starts, first run and restart resume (#1133) alike.
    """
    from pico_orchestrator.llm_file_pass import MAX_BYTES
    from pico_orchestrator.true_pi.runner import remember_conversation_files, runner_enabled
    from pico_orchestrator.vision import apply_images_to_caps

    from app.edu_files import images_from_upload_rows, workspace_files_from_rows
    from app.task_create import mobile_upload_rows

    async with session_factory()() as session:
        uploads = await mobile_upload_rows(session, principal, conversation_id)
        images = await images_from_upload_rows(session, uploads)
        caps = apply_images_to_caps(caps, images)
        if runner_enabled(principal.membership_id):
            files = await workspace_files_from_rows(
                session, uploads, max_total=len(uploads) * MAX_BYTES
            )
            remember_conversation_files(principal.membership_id, conversation_id, files)
    return caps


async def _execute_run(run_id: str, principal: Principal) -> None:
    from pico_orchestrator.run_types import provider_label
    from pico_orchestrator.user_errors import cancelled_status

    from app import run_resume

    settings = get_settings()
    factory = session_factory()

    try:
        async with factory() as session:
            run = await session.get(RunRow, run_id)
            if run is None:
                return
            if run.status == "cancelled":
                await append_event(
                    session,
                    run_id,
                    "run.status",
                    cancelled_status(),
                )
                return
            run.status = "running"
            run.started_at = _utcnow()
            run.model = provider_label()
            await session.commit()

        async with factory() as session:
            run = await session.get(RunRow, run_id)
            assert run is not None
            prompt = run.prompt
            task_id = run.task_id
            skill_snapshot = _run_skill_snapshot(run)
            task = await session.get(TaskRow, run.task_id)
            conversation_id = getattr(task, "conversation_id", None) if task else None
            is_mobile = task is not None and task.source == "mobile"

        allowed_tools = None
        skill_instruction = ""
        if skill_snapshot:
            async with factory() as session:
                await append_event(session, run_id, "skill.snapshot", skill_snapshot)
            from pico_orchestrator.skill_policy import instruction_for_snapshot

            allowed_tools = list(skill_snapshot.get("tools") or [])
            skill_instruction = instruction_for_snapshot(skill_snapshot)

        # Ledger / agent runs always use delivery-tier budgets (not short chat).
        caps = settings.delivery_run_caps(
            allowed_tools=allowed_tools,
            skill_instruction=skill_instruction,
        )
        if is_mobile and conversation_id:
            caps = await mobile_turn_caps(caps, principal, conversation_id)

        spec = run_resume.build_spec(
            caps=caps,
            principal=principal,
            conversation_id=conversation_id,
            task_id=task_id,
            via=run_resume.VIA_RUN_SERVICE,
        )
        await run_resume.save_spec(run_id, spec)
        me = asyncio.current_task()
        if spec is not None and me is not None:
            # Same as the chat stream: shutdown cancels it, the next process resumes it.
            _track_inflight(me, cancel_on_shutdown=True)
    except Exception as exc:  # noqa: BLE001 — persist failure on any crash
        await fail_run(run_id, principal, exc)
        return

    await run_to_end(
        run_id,
        principal,
        prompt=prompt,
        caps=caps,
        task_id=task_id,
        conversation_id=conversation_id,
        is_mobile=is_mobile,
    )


async def run_to_end(
    run_id: str,
    principal: Principal,
    *,
    prompt: str,
    caps: Any,
    task_id: str,
    conversation_id: str | None,
    is_mobile: bool,
) -> None:
    """Run the agent and write how the run ended.

    Shared by the first start and a restart resume (#1133), so a resumed mobile
    task / re-run ends exactly like one that was never cut: same delivery gate,
    auto-land, S7, ``message.final`` and one ``run_service`` usage row.
    """
    from pico_orchestrator.capability_loading import resolve_visible_tools
    from pico_orchestrator.runtime import run_agent_runtime

    from app.ask_mask import mask_values, take_typed
    from app.delivery_gate import mark_turn_writers, turn_writers
    from app.run_resume import should_defer_to_reconcile

    settings = get_settings()
    factory = session_factory()

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        async with factory() as session:
            await append_event(session, run_id, event_type, payload)

    async def is_cancelled() -> bool:
        async with factory() as session:
            run = await session.get(RunRow, run_id)
            return bool(run and (run.cancel_requested or run.status == "cancelled"))

    try:
        mark_turn_writers(
            turn_writers(
                resolve_visible_tools(caps.allowed_tools),
                membership_id=getattr(principal, "membership_id", None),
            )
        )
        result = await run_agent_runtime(
            use_pi_agent=settings.pico_pi_agent_runtime,
            pi_agent_canary_principals=settings.pi_agent_canary_principal_set,
            pi_agent_allow_all=settings.pi_agent_default_all,
            use_kimi_agent=settings.legacy_kimi_enabled,
            kimi_agent_canary_principals=(
                settings.kimi_agent_canary_principal_set
            ),
            kimi_agent_allow_all=settings.kimi_agent_default_all,
            legacy_agent_loop_emergency=settings.pico_legacy_agent_loop_emergency,
            prompt=prompt,
            principal=principal,
            emit=emit,
            is_cancelled=is_cancelled,
            caps=caps,
            artifact_store=LedgerArtifactStore(
                factory,
                task_id=task_id,
                run_id=run_id,
                conversation_id=conversation_id,
            ),
            conversation_id=conversation_id,
            persist_pi_session=True,
            run_id=run_id,
        )
    except asyncio.CancelledError:
        # Shutdown, not a stop: a resumable run stays running for the next process.
        await should_defer_to_reconcile(run_id)
        raise
    except Exception as exc:  # noqa: BLE001 — persist failure on any crash
        if await should_defer_to_reconcile(run_id):
            return
        await fail_run(run_id, principal, exc)
        return
    finally:
        typed = take_typed(run_id)
    if result.status == "failed" and await should_defer_to_reconcile(run_id):
        return
    result.final_text = mask_values(result.final_text, typed)
    await _finish_run(run_id, principal, result, is_mobile=is_mobile)


async def fail_run(run_id: str, principal: Principal | None, exc: BaseException) -> None:
    """A crashed run: honest ``cancelled`` when stop was asked, else ``failed`` + teacher text."""
    from pico_orchestrator.user_errors import (
        cancelled_status,
        enrich_fail_payload,
        user_message_for_error,
    )

    from app.run_resume import SPEC_KEY
    from app.usage_ledger import emit_llm_usage_after_run

    _allow_inflight_to_finish()
    async with session_factory()() as session:
        run = await session.get(RunRow, run_id)
        if run is None:
            return
        if run.status in ("succeeded", "failed", "cancelled"):
            return
        usage = _json_dict(run.token_usage_json)
        if usage.pop(SPEC_KEY, None) is not None:
            # Terminal: nothing left to resume (#1133).
            run.token_usage_json = json.dumps(usage, ensure_ascii=False)
        # Prefer honest cancel over masking a late cancel with sqlite/other crash.
        if run.cancel_requested:
            run.status = "cancelled"
            run.ended_at = _utcnow()
            run.error = None
            await session.commit()
            await append_event(
                session,
                run_id,
                "run.status",
                cancelled_status(),
            )
        else:
            run.status = "failed"
            run.error = str(exc)
            has_file = await run_has_deliverable(session, run_id)
            run.ended_at = _utcnow()
            await session.commit()
            await append_event(
                session,
                run_id,
                "run.status",
                enrich_fail_payload(
                    {"status": "failed", "reason": str(exc)},
                    has_deliverable=has_file,
                ),
            )
            await append_event(
                session,
                run_id,
                "message.final",
                {
                    "text": user_message_for_error(str(exc), has_deliverable=has_file),
                    "role": "assistant",
                    "kind": "error",
                },
            )
    await emit_llm_usage_after_run(
        run_id,
        source="run_service",
        school_id=principal.school_id if principal else None,
        membership_id=principal.membership_id if principal else None,
        bill_to=payer_for(principal) if principal else None,
        failure=_usage_failure_metadata(exc, getattr(exc, "code", None)),
    )


async def _finish_run(run_id: str, principal: Principal, result: Any, *, is_mobile: bool) -> None:
    from pico_orchestrator.user_errors import user_message_for_error

    from app.run_resume import SPEC_KEY

    _allow_inflight_to_finish()
    factory = session_factory()
    failure_metadata: dict[str, Any] | None = None
    async with factory() as session:
        run = await session.get(RunRow, run_id)
        if run is None:
            return
        terminal = run.status in ("succeeded", "failed", "cancelled")
    if terminal:
        await bill_stopped_run(
            run_id,
            result.token_usage,
            source="run_service",
            bill_to=payer_for(principal),
        )
        return

    async with factory() as session:
        # The desktop importer must see the final answer and delivery status together.
        # Start a write transaction before reading status. Otherwise a concurrent
        # event commit can turn this read snapshot into SQLITE_BUSY_SNAPSHOT.
        await lock_sqlite_writer(session)
        run = await session.get(RunRow, run_id)
        if run is None or run.status in ("succeeded", "failed"):
            return
        if run.status == "cancelled":
            await session.rollback()
            await bill_stopped_run(
                run_id,
                result.token_usage,
                source="run_service",
                bill_to=payer_for(principal),
            )
            return
        run.status = result.status
        run.error = result.error
        skill_snapshot = _run_skill_snapshot(run)
        # Pico has no billing-grade meters of its own; record provider usage
        # as-is. Missing usage stays unknown — do not stamp estimated=True.
        usage_for_store = dict(result.token_usage or {}) if result.token_usage else None
        stored = _json_dict(run.token_usage_json)
        stored.pop(SPEC_KEY, None)  # Terminal: nothing left to resume (#1133).
        run.token_usage_json = _merge_token_usage(
            json.dumps(stored, ensure_ascii=False),
            usage_for_store,
            skill_snapshot,
        )
        from pico_orchestrator.redact import redact_tenant_text

        if result.status == "failed" and not result.final_text:
            has_file = await run_has_deliverable(session, run_id)
            await append_event(
                session,
                run_id,
                "message.final",
                {
                    "text": redact_tenant_text(
                        user_message_for_error(
                            result.error, code=result.code, has_deliverable=has_file
                        ),
                        school_id=principal.school_id,
                        membership_id=principal.membership_id,
                    ),
                    "role": "assistant",
                    "kind": "error",
                },
                commit=False,
            )
        if result.final_text or (is_mobile and result.status == "succeeded"):
            # final assistant message event if not already — never leak tenant IDs.
            await append_event(
                session,
                run_id,
                "message.final",
                {
                    "text": redact_tenant_text(
                        result.final_text,
                        school_id=principal.school_id,
                        membership_id=principal.membership_id,
                    )
                },
                commit=False,
            )
        if result.artifact_markdown:
            art = ArtifactRow(
                id=new_id(),
                task_id=run.task_id,
                run_id=run.id,
                kind="table",
                title="工具产物",
                inline=result.artifact_markdown,
            )
            session.add(art)
            await append_event(
                session,
                run_id,
                "artifact.created",
                {"title": art.title, "kind": art.kind, "artifact_id": art.id},
                commit=False,
            )
        change_proposal = result.change_proposal
        if not change_proposal and skill_snapshot and skill_snapshot.get("requires_s7"):
            change_proposal = {
                "proposal": _skill_s7_payload(
                    prompt=run.prompt,
                    final_text=result.final_text,
                    snapshot=skill_snapshot,
                )
            }
        if change_proposal:
            prop = change_proposal.get("proposal") or change_proposal
            ch = ChangeProposalRow(
                id=new_id(),
                school_id=principal.school_id,
                membership_id=principal.membership_id,
                task_id=run.task_id,
                run_id=run.id,
                title=str(prop.get("title") or "变更提案"),
                summary=str(prop.get("summary") or ""),
                payload_json=json.dumps(prop.get("payload") or {}, ensure_ascii=False),
                status="proposed",
            )
            session.add(ch)
            await append_event(
                session,
                run_id,
                "change.proposed",
                {"change_id": ch.id, "title": ch.title},
                commit=False,
            )
        # Fail-closed delivery gate — same gate as _finalize_run (interactive).
        # Retry / REST / automation runs must not bypass #375 fail-closed semantics.
        from app.delivery_gate import apply_delivery_gate

        await apply_delivery_gate(
            session,
            run,
            final_text=result.final_text,
            user_prompt=run.prompt,
        )
        if run.status == "failed":
            from app.usage_ledger import _failure_extra_for_run

            failure_metadata = _usage_failure_metadata(
                getattr(run, "error", None), getattr(result, "code", None)
            ) or {}
            committed_failure = await _failure_extra_for_run(session, run_id, run)
            failure_metadata.update(
                {
                    key: value
                    for key, value in committed_failure.items()
                    if key != "status" and key not in failure_metadata
                }
            )
        run.ended_at = _utcnow()
        await session.commit()

        # #1175 PR-3: same auto-land as the interactive path (_finalize_run).
        from app.edu_auto_land import schedule_auto_land

        schedule_auto_land(run_id)

    from app.usage_ledger import emit_llm_usage_after_run

    await emit_llm_usage_after_run(
        run_id,
        token_usage=result.token_usage,
        prompt=run.prompt,
        completion=result.final_text,
        source="run_service",
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        model=run.model,
        task_id=run.task_id,
        bill_to=payer_for(principal),
        failure=failure_metadata,
    )


async def create_change(
    session: AsyncSession,
    principal: Principal,
    *,
    title: str,
    summary: str,
    payload: dict[str, Any],
    task_id: str | None = None,
    run_id: str | None = None,
) -> ChangeProposalRow:
    if task_id and await get_task_for_principal(session, task_id, principal) is None:
        raise KeyError("task not found")
    if run_id:
        run = await get_run_for_principal(session, run_id, principal)
        if run is None:
            raise KeyError("run not found")
        if task_id and run.task_id != task_id:
            raise ValueError("run does not belong to task")
        task_id = task_id or run.task_id

    row = ChangeProposalRow(
        id=new_id(),
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        task_id=task_id,
        run_id=run_id,
        title=title,
        summary=summary,
        payload_json=json.dumps(payload, ensure_ascii=False),
        status="proposed",
    )
    session.add(row)
    audit = AuditRow(
        id=new_id(),
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        action="change.proposed",
        subject_type="change_proposal",
        subject_id=row.id,
        detail_json=json.dumps({"title": title}, ensure_ascii=False),
    )
    session.add(audit)
    await session.commit()
    await session.refresh(row)
    return row


async def get_change_for_principal(
    session: AsyncSession,
    principal: Principal,
    change_id: str,
) -> ChangeProposalRow | None:
    row = await session.get(ChangeProposalRow, change_id)
    if row is None:
        return None
    if row.school_id != principal.school_id:
        return None
    if row.membership_id != principal.membership_id:
        return None
    return row


async def _transition_change(
    session: AsyncSession,
    principal: Principal,
    change_id: str,
    *,
    target_status: str,
) -> ChangeProposalRow:
    transitioned_at = _utcnow()
    values: dict[str, Any] = {"status": target_status}
    if target_status == "confirmed":
        values.update(
            confirmed_at=transitioned_at,
            confirmed_by=principal.membership_id,
        )
    result = await session.execute(
        update(ChangeProposalRow)
        .where(
            ChangeProposalRow.id == change_id,
            ChangeProposalRow.school_id == principal.school_id,
            ChangeProposalRow.membership_id == principal.membership_id,
            ChangeProposalRow.status == "proposed",
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        existing = await get_change_for_principal(session, principal, change_id)
        if existing is None:
            raise KeyError("not found")
        raise ValueError(
            f"cannot transition to {target_status} from status={existing.status}"
        )

    row = await session.get(ChangeProposalRow, change_id)
    if row is None:
        await session.rollback()
        raise KeyError("not found")
    action = "confirmed" if target_status == "confirmed" else "rejected"
    history = json.loads(row.audit_json or "[]")
    history.append(
        {
            "action": action,
            "by": principal.membership_id,
            "at": transitioned_at.isoformat(),
        }
    )
    row.audit_json = json.dumps(history, ensure_ascii=False)
    session.add(
        AuditRow(
            id=new_id(),
            school_id=principal.school_id,
            membership_id=principal.membership_id,
            action=f"change.{action}",
            subject_type="change_proposal",
            subject_id=row.id,
            detail_json=json.dumps({"title": row.title}, ensure_ascii=False),
        )
    )
    await session.commit()
    await session.refresh(row)
    return row


async def confirm_change(
    session: AsyncSession,
    principal: Principal,
    change_id: str,
) -> ChangeProposalRow:
    row = await _transition_change(
        session,
        principal,
        change_id,
        target_status="confirmed",
    )

    # Phase 3 optional push to edu Review queue — edu owns business write
    try:
        from pico_orchestrator.edu_adapter import (
            EduAdapterError,
            build_change_handoff,
            push_change_proposal,
        )

        handoff_body = build_change_handoff(
            pico_change_id=row.id,
            school_id=row.school_id,
            membership_id=row.membership_id,
            title=row.title,
            summary=row.summary,
            payload=json.loads(row.payload_json or "{}"),
            confirmed_at=row.confirmed_at or _utcnow(),
            confirmed_by=row.confirmed_by or "",
        )
        result = await push_change_proposal(handoff_body)
        if result is not None:
            history = json.loads(row.audit_json or "[]")
            history.append(
                {
                    "action": "handoff_pushed",
                    "edu_response": result,
                    "at": _utcnow().isoformat(),
                }
            )
            row.audit_json = json.dumps(history, ensure_ascii=False)
            session.add(
                AuditRow(
                    id=new_id(),
                    school_id=principal.school_id,
                    membership_id=principal.membership_id,
                    action="change.handoff_pushed",
                    subject_type="change_proposal",
                    subject_id=row.id,
                    detail_json=json.dumps(result, ensure_ascii=False),
                )
            )
            await session.commit()
            await session.refresh(row)
    except EduAdapterError as e:
        history = json.loads(row.audit_json or "[]")
        history.append(
            {
                "action": "handoff_failed",
                "code": e.code,
                "message": e.message,
                "at": _utcnow().isoformat(),
            }
        )
        row.audit_json = json.dumps(history, ensure_ascii=False)
        await session.commit()
        await session.refresh(row)
    return row


async def reject_change(
    session: AsyncSession,
    principal: Principal,
    change_id: str,
) -> ChangeProposalRow:
    return await _transition_change(
        session,
        principal,
        change_id,
        target_status="rejected",
    )


async def list_changes(
    session: AsyncSession,
    principal: Principal,
    *,
    task_id: str | None = None,
    status: str | None = None,
) -> list[ChangeProposalRow]:
    query = select(ChangeProposalRow).where(
        ChangeProposalRow.school_id == principal.school_id,
        ChangeProposalRow.membership_id == principal.membership_id,
    )
    if task_id:
        query = query.where(ChangeProposalRow.task_id == task_id)
    if status:
        query = query.where(ChangeProposalRow.status == status)
    result = await session.execute(
        query.order_by(ChangeProposalRow.created_at.desc()).limit(50)
    )
    return list(result.scalars().all())


async def list_artifacts_for_task(
    session: AsyncSession, task_id: str
) -> list[ArtifactRow]:
    result = await session.execute(
        select(ArtifactRow)
        .where(ArtifactRow.task_id == task_id)
        .order_by(artifact_version_time().desc())
    )
    return list(result.scalars().all())


async def list_artifacts_for_principal(
    session: AsyncSession,
    principal: Principal,
    *,
    limit: int = 80,
    offset: int = 0,
    folder_id: str | None = None,
) -> list[ArtifactRow]:
    """Membership-scoped recent artifacts (FilesHub「我的文件」). Not a second ledger."""
    # Sidecar rows from /v1/files ingest — teacher cabinet shows the source file only.
    trimmed_title = func.trim(func.coalesce(ArtifactRow.title, ""), " \t\n\r")
    filters = [
        TaskRow.school_id == principal.school_id,
        TaskRow.membership_id == principal.membership_id,
        ArtifactRow.kind.notin_(_HIDDEN_DELIVERABLE_KINDS),
        trimmed_title.notin_(tuple(_SKIP_DELIVERABLE_TITLES)),
    ]
    if folder_id is not None:
        filters.append(ArtifactRow.folder_id == (folder_id or ""))
    result = await session.execute(
        select(ArtifactRow)
        .join(TaskRow, ArtifactRow.task_id == TaskRow.id)
        .where(*filters)
        .order_by(ArtifactRow.created_at.desc(), ArtifactRow.id.desc())
        .offset(max(0, int(offset or 0)))
        .limit(max(1, min(int(limit or 80), 501)))
    )
    return list(result.scalars().all())


async def list_artifacts_for_conversation(
    session: AsyncSession,
    principal: Principal,
    conversation_id: str,
    *,
    limit: int = 80,
) -> list[ArtifactRow]:
    cid = str(conversation_id or "").strip()
    if not cid:
        return []
    result = await session.execute(
        select(ArtifactRow)
        .join(TaskRow, ArtifactRow.task_id == TaskRow.id)
        .where(
            TaskRow.school_id == principal.school_id,
            TaskRow.membership_id == principal.membership_id,
            TaskRow.conversation_id == cid,
        )
        .order_by(artifact_version_time().desc())
        .limit(max(1, min(int(limit or 80), 200)))
    )
    return list(result.scalars().all())


async def delete_artifacts_for_conversation(
    session: AsyncSession,
    principal: Principal,
    conversation_id: str,
) -> int:
    rows = await list_artifacts_for_conversation(
        session, principal, conversation_id, limit=200
    )
    n = 0
    for row in rows:
        await session.delete(row)
        n += 1
    if n:
        await session.commit()
    return n


async def get_artifact_for_principal(
    session: AsyncSession,
    artifact_id: str,
    principal: Principal,
) -> ArtifactRow | None:
    result = await session.execute(
        select(ArtifactRow)
        .join(TaskRow, ArtifactRow.task_id == TaskRow.id)
        .where(
            ArtifactRow.id == artifact_id,
            TaskRow.school_id == principal.school_id,
            TaskRow.membership_id == principal.membership_id,
        )
    )
    return result.scalar_one_or_none()


async def demo_cross_school_deny(
    session: AsyncSession, principal: Principal
) -> dict[str, Any]:
    """Record cross-school tool deny as Event on a short run (S6)."""
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.tools_builtin import build_default_gateway

    task, run = await create_task(
        session,
        principal,
        title="跨校拒绝演示",
        prompt="cross-school deny probe",
    )
    run.status = "running"
    run.started_at = _utcnow()
    await session.commit()

    await append_event(session, run.id, "run.status", {"status": "running", "demo": "cross_school"})
    await append_event(
        session,
        run.id,
        "tool.call",
        {
            "tool": "fake_edu_list_classes",
            "arguments": {"school_id": "school-b"},
        },
    )
    gw = build_default_gateway()
    try:
        await gw.invoke(principal, "fake_edu_list_classes", {"school_id": "school-b"})
        ok = True
        detail: dict[str, Any] = {}
    except ToolError as e:
        ok = False
        detail = {"code": e.code, "message": e.message}
        await append_event(
            session,
            run.id,
            "auth.deny",
            {
                "code": e.code,
                "message": e.message,
                "token_school_id": principal.school_id,
                "requested_school_id": "school-b",
            },
        )
        await append_event(
            session,
            run.id,
            "tool.result",
            {"tool": "fake_edu_list_classes", "ok": False, **detail},
        )

    run = await session.get(RunRow, run.id)
    assert run is not None
    run.status = "succeeded" if not ok else "failed"
    run.ended_at = _utcnow()
    await session.commit()
    await append_event(session, run.id, "run.status", {"status": run.status})

    events = await list_events(session, run.id)
    return {
        "task_id": task.id,
        "run_id": run.id,
        "denied": not ok,
        "events": [
            {"seq": e.seq, "type": e.type, "payload": e.payload} for e in events
        ],
    }
