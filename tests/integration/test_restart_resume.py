"""#1133: workspace runs cut off by a pico-api restart resume in the same Pi session."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app import run_resume
from app.auth import Principal
from app.db import EventRow, RunRow, TaskRow, init_db, new_id, session_factory
from app.run_service import reconcile_orphaned_runs
from app.settings import get_settings
from pico_orchestrator.run_types import RunCaps, RunResult
from sqlalchemy import select


def _principal() -> Principal:
    return Principal(
        school_id="school-a",
        membership_id="member-a",
        scopes=["pico:chat"],
        iss="edu",
        aud="pico",
        exp=int(time.time()) + 3600,
        raw={"points_allowance": 100},
    )


@pytest.fixture
async def db(tmp_path, monkeypatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'resume.db'}")
    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner.test:18790")
    monkeypatch.delenv("PICO_RUNNER_MEMBERSHIPS", raising=False)
    monkeypatch.delenv("PICO_RUN_RESTART_RESUME_MAX", raising=False)
    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    yield session_factory()
    get_settings.cache_clear()


def _spec(**over: Any) -> dict[str, Any]:
    caps = RunCaps(max_seconds=21_600, min_artifacts=1, ui_model="pico-deep", images=[{"x": 1}])
    spec = run_resume.build_spec(caps=caps, principal=_principal(), conversation_id="conv-1", task_id="t")
    assert spec is not None
    spec.update(over)
    return spec


async def _add_run(factory, *, spec: dict[str, Any] | None, cancel: int = 0) -> tuple[str, str]:
    async with factory() as session:
        task = TaskRow(id=new_id(), school_id="school-a", membership_id="member-a", title="long")
        blob = {"skill_snapshot": {"id": "s"}}
        if spec is not None:
            spec = {**spec, "task_id": task.id}
            blob[run_resume.SPEC_KEY] = spec
        run = RunRow(
            id=new_id(),
            task_id=task.id,
            status="running",
            prompt="做 20 页 PPT",
            cancel_requested=cancel,
            token_usage_json=json.dumps(blob),
        )
        session.add_all((task, run))
        await session.commit()
        return task.id, run.id


async def _events(factory, run_id: str, kind: str) -> list[dict[str, Any]]:
    async with factory() as session:
        rows = (
            await session.execute(select(EventRow).where(EventRow.run_id == run_id, EventRow.type == kind))
        ).scalars()
        return [r.payload for r in rows]


def test_spec_needs_workspace_and_conversation(monkeypatch) -> None:
    caps = RunCaps(images=[{"b64": "x"}])
    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner.test:18790")
    monkeypatch.delenv("PICO_RUNNER_MEMBERSHIPS", raising=False)
    spec = run_resume.build_spec(caps=caps, principal=_principal(), conversation_id="c", task_id="t")
    assert spec is not None
    assert "images" not in spec["caps"] and "millipoints_for_usage" not in spec["caps"]
    assert "tool_millipoints_for_run" not in spec["caps"]
    assert spec["principal"]["raw"] == {"points_allowance": 100}
    json.dumps(spec)
    assert run_resume.build_spec(caps=caps, principal=_principal(), conversation_id=None, task_id="t") is None
    monkeypatch.delenv("PICO_RUNNER_URL")
    assert run_resume.build_spec(caps=caps, principal=_principal(), conversation_id="c", task_id="t") is None


@pytest.mark.asyncio
async def test_reconcile_leaves_resumable_runs_running(db) -> None:
    _, keep = await _add_run(db, spec=_spec())
    _, stopped = await _add_run(db, spec=_spec(), cancel=1)
    _, old = await _add_run(db, spec=_spec(started=time.time() - 30_000))
    _, plain = await _add_run(db, spec=None)
    async with db() as session:
        counts = await reconcile_orphaned_runs(session)
    assert counts == {"cancelled": 1, "failed": 2, "resumable": 1}
    async with db() as session:
        assert (await session.get(RunRow, keep)).status == "running"
        assert (await session.get(RunRow, stopped)).status == "cancelled"
        assert (await session.get(RunRow, old)).status == "failed"
        assert (await session.get(RunRow, plain)).status == "failed"


@pytest.mark.asyncio
async def test_restart_resume_off_is_the_old_failure(db, monkeypatch) -> None:
    monkeypatch.setenv("PICO_RUN_RESTART_RESUME_MAX", "0")
    get_settings.cache_clear()
    await _add_run(db, spec=_spec())
    async with db() as session:
        counts = await reconcile_orphaned_runs(session)
    assert counts["failed"] == 1 and counts["resumable"] == 0
    assert await run_resume.resume_orphaned_runs() == 0


@pytest.mark.asyncio
async def test_resume_budget_runs_out(db) -> None:
    _, run_id = await _add_run(db, spec=_spec())
    async with db() as session:
        for _ in range(2):
            from app.db import append_event

            await append_event(session, run_id, "run.resume", {"reason": "api.restart"}, commit=False)
        await append_event(session, run_id, "run.resume", {"reason": "upstream"}, commit=False)
        await session.commit()
    async with db() as session:
        counts = await reconcile_orphaned_runs(session)
    assert counts["failed"] == 1


@pytest.mark.asyncio
async def test_startup_resumes_in_the_same_session(db, monkeypatch) -> None:
    task_id, run_id = await _add_run(db, spec=_spec())
    calls: list[dict[str, Any]] = []

    async def fake_runtime(**kw: Any) -> RunResult:
        calls.append(kw)
        await kw["emit"]("message.stream", {"text": "x"})
        await kw["emit"]("tool.result", {"tool": "workspace_output", "ok": True})
        return RunResult(
            status="succeeded",
            final_text="做好了，20 页。",
            token_usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        )

    async def no_wait() -> None:
        return None

    import pico_orchestrator.runtime as rt

    monkeypatch.setattr(rt, "run_agent_runtime", fake_runtime)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    assert await run_resume.resume_orphaned_runs() == 1
    resumes = await _events(db, run_id, "run.resume")
    assert resumes == [
        {"reason": "api.restart", "attempt": 1, "max": 2, "user_message": run_resume.TEACHER_NOTE}
    ]
    import asyncio

    from app.run_service import _inflight_run_tasks

    await asyncio.gather(*list(_inflight_run_tasks))
    assert len(calls) == 1
    kw = calls[0]
    assert kw["run_id"] == run_id and kw["conversation_id"] == "conv-1"
    assert kw["prompt"].startswith(run_resume.RESTART_PROMPT) and "原任务：做 20 页 PPT" in kw["prompt"]
    assert kw["persist_pi_session"] is True and kw["history"] is None
    caps = kw["caps"]
    assert caps.ui_model == "pico-deep" and caps.min_artifacts == 1 and caps.images is None
    assert caps.outputs_since > 0 and caps.millipoints_for_usage is not None
    assert caps.tool_millipoints_for_run is not None
    assert 0 < caps.max_seconds <= 21_600
    assert kw["principal"].membership_id == "member-a"
    async with db() as session:
        run = await session.get(RunRow, run_id)
        assert run.status == "succeeded"
        blob = json.loads(run.token_usage_json)
        assert run_resume.SPEC_KEY not in blob and blob["skill_snapshot"] == {"id": "s"}
    assert not await _events(db, run_id, "message.stream")
    assert await _events(db, run_id, "tool.result")
    assert task_id


@pytest.mark.asyncio
async def test_shutdown_keeps_resumable_run_running(db, monkeypatch) -> None:
    _, run_id = await _add_run(db, spec=_spec())
    assert await run_resume.keep_for_resume(run_id) is True
    assert await _events(db, run_id, "run.interrupted") == [{"reason": "api.restart", "calls": 0}]
    _, plain = await _add_run(db, spec=None)
    assert await run_resume.keep_for_resume(plain) is False
    async with db() as session:
        assert (await session.get(RunRow, run_id)).status == "running"


@pytest.mark.asyncio
async def test_resumed_run_bills_calls_from_before_and_after_restart(db, monkeypatch) -> None:
    """New API answered 2 calls before the deploy and 1 after: the bill says 3 (#1825)."""
    import pico_orchestrator.runtime as rt
    from app.db import UsageEventRow
    from app.run_service import _inflight_run_tasks
    from pico_orchestrator import upstream

    async def one_call(**kw: Any) -> RunResult:
        upstream.note_answered(kw["run_id"])
        return RunResult(status="succeeded", final_text="做好了。", token_usage={
            "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12,
        })

    async def no_wait() -> None:
        return None

    monkeypatch.setattr(rt, "run_agent_runtime", one_call)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    _, run_id = await _add_run(db, spec=_spec())
    upstream.note_answered(run_id)
    upstream.note_answered(run_id)
    assert await run_resume.keep_for_resume(run_id) is True
    assert await _events(db, run_id, "run.interrupted") == [{"reason": "api.restart", "calls": 2}]
    del upstream._RUNS[run_id]  # the next process has no counter for this run
    assert await run_resume.resume_orphaned_runs() == 1
    await asyncio.gather(*list(_inflight_run_tasks))
    async with db() as session:
        row = (await session.scalars(
            select(UsageEventRow).where(UsageEventRow.run_id == run_id)
        )).one()
    assert json.loads(row.extra_json)["calls"] == 3


@pytest.mark.asyncio
async def test_exhausted_shutdown_keeps_calls_for_reconcile_bill(db) -> None:
    """Shutdown with no restart resume left still records this process's relay calls (#1825)."""
    from app.db import UsageEventRow, append_event
    from pico_orchestrator import upstream

    _, run_id = await _add_run(db, spec=_spec())
    upstream.note_answered(run_id)
    upstream.note_answered(run_id)
    async with db() as session:
        await append_event(session, run_id, "agent.step", {
            "step": 1, "phase": "turn_end",
            "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
        }, commit=False)
        for attempt in (1, 2):
            await append_event(session, run_id, "run.resume", {
                "reason": "api.restart", "attempt": attempt,
            }, commit=False)
        await session.commit()
    run_resume.mark_shutting_down()
    assert await run_resume.should_defer_to_reconcile(run_id) is True
    assert await _events(db, run_id, "run.interrupted") == [{"reason": "api.restart", "calls": 2}]
    del upstream._RUNS[run_id]  # the next process has no counter for this run
    async with db() as session:
        counts = await reconcile_orphaned_runs(session)
    assert counts == {"cancelled": 0, "failed": 1, "resumable": 0}
    async with db() as session:
        row = (await session.scalars(
            select(UsageEventRow).where(UsageEventRow.run_id == run_id)
        )).one()
    assert json.loads(row.extra_json)["calls"] == 2


@pytest.mark.asyncio
async def test_runner_rolled_back_is_not_resumable(db, monkeypatch) -> None:
    await _add_run(db, spec=_spec())
    monkeypatch.delenv("PICO_RUNNER_URL")
    async with db() as session:
        counts = await reconcile_orphaned_runs(session)
    assert counts["failed"] == 1 and counts["resumable"] == 0


@pytest.mark.asyncio
async def test_bad_spec_fails_the_run_instead_of_hanging(db, monkeypatch) -> None:
    spec = _spec()
    spec["principal"] = {**spec["principal"], "unknown_field": 1}
    _, run_id = await _add_run(db, spec=spec)

    async def no_wait() -> None:
        return None

    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    await run_resume.resume_run(run_id)
    async with db() as session:
        assert (await session.get(RunRow, run_id)).status == "failed"


@pytest.mark.asyncio
async def test_wall_clock_is_shared_across_resumes(db, monkeypatch) -> None:
    spec = _spec(started=time.time() - 21_000)
    _, run_id = await _add_run(db, spec=spec)
    seen: list[int] = []

    async def fake_runtime(**kw: Any) -> RunResult:
        seen.append(kw["caps"].max_seconds)
        return RunResult(status="succeeded", final_text="ok")

    async def no_wait() -> None:
        return None

    import pico_orchestrator.runtime as rt

    monkeypatch.setattr(rt, "run_agent_runtime", fake_runtime)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    await run_resume.resume_run(run_id)
    assert seen and 0 < seen[0] <= 600


async def test_three_shutdowns_resume_twice_then_fail_without_billing(db, monkeypatch):
    from app.db import UsageEventRow
    from app.run_service import _inflight_run_tasks, _track_inflight, drain_inflight_runs

    _, run_id = await _add_run(db, spec=_spec())
    entered = asyncio.Event()

    async def runtime(**_kw):
        entered.set()
        await asyncio.Future()

    async def no_wait():
        return None

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    task = asyncio.create_task(run_resume.resume_run(run_id))
    try:
        _track_inflight(task, cancel_on_shutdown=True)
        for restart in range(3):
            await asyncio.wait_for(entered.wait(), timeout=2)
            run_resume.mark_shutting_down()
            await asyncio.wait_for(
                drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True), timeout=2
            )
            async with db() as session:
                run = await session.get(RunRow, run_id)
                assert run.status == "running"
                assert run.cancel_requested == 0
                counts = await reconcile_orphaned_runs(session)
            if restart < 2:
                assert counts == {"cancelled": 0, "failed": 0, "resumable": 1}
                entered.clear()
                monkeypatch.setattr(run_resume, "_shutting_down", False)
                assert await run_resume.resume_orphaned_runs() == 1
            else:
                assert counts == {"cancelled": 0, "failed": 1, "resumable": 0}
                assert await run_resume.resume_orphaned_runs() == 0
        assert [e["attempt"] for e in await _events(db, run_id, "run.resume")] == [1, 2]
        async with db() as session:
            run = await session.get(RunRow, run_id)
            assert run.status == "failed"
            assert run.error == "run owner was lost during API restart"
            assert not (await session.scalars(select(UsageEventRow))).all()
        assert (await _events(db, run_id, "run.status"))[-1]["code"] == "api.restart"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for pending in list(_inflight_run_tasks):
            pending.cancel()
        await asyncio.gather(*list(_inflight_run_tasks), return_exceptions=True)


@pytest.mark.parametrize("attempts", [0, 1, 2])
@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("outcome", ["cancel", "failed"])
@pytest.mark.parametrize("user_stop", [False, True])
async def test_resume_shutdown_outcomes(db, monkeypatch, attempts, shutdown, outcome, user_stop):
    from app.db import UsageEventRow, append_event

    _, run_id = await _add_run(db, spec=_spec(), cancel=int(user_stop))
    async with db() as session:
        for attempt in range(attempts):
            await append_event(session, run_id, "run.resume", {
                "reason": "api.restart", "attempt": attempt + 1,
            })

    async def runtime(**_kw):
        if shutdown:
            run_resume.mark_shutting_down()
        if outcome == "cancel":
            raise asyncio.CancelledError
        return RunResult(status="failed", final_text="", error="502 proxy.upstream_unreachable")

    async def no_wait():
        return None

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run_resume.resume_run(run_id)
    else:
        await run_resume.resume_run(run_id)
    deferred = shutdown and not user_stop
    expected = "running" if deferred else (
        "cancelled" if user_stop or outcome == "cancel" else "failed"
    )
    async with db() as session:
        run = await session.get(RunRow, run_id)
        assert run.status == expected
        if expected == "failed":
            assert run.error == "502 proxy.upstream_unreachable"
        if deferred:
            assert not (await session.scalars(select(UsageEventRow))).all()
            await reconcile_orphaned_runs(session)
            assert run.status == ("failed" if attempts == 2 else "running")
            if attempts == 2:
                assert run.error == "run owner was lost during API restart"
    if deferred and attempts == 2:
        assert (await _events(db, run_id, "run.status"))[-1]["code"] == "api.restart"


@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
async def test_shutdown_deferral_preserves_terminal_runs(db, status):
    _, run_id = await _add_run(db, spec=_spec())
    async with db() as session:
        run = await session.get(RunRow, run_id)
        run.status = status
        await session.commit()
    run_resume.mark_shutting_down()
    assert not await run_resume.should_defer_to_reconcile(run_id)
    assert not await run_resume.should_defer_to_reconcile("missing-run")
    async with db() as session:
        await reconcile_orphaned_runs(session)
        assert (await session.get(RunRow, run_id)).status == status


async def test_shutdown_does_not_defer_run_without_workspace_spec(db):
    _, run_id = await _add_run(db, spec=None)
    run_resume.mark_shutting_down()
    assert not await run_resume.should_defer_to_reconcile(run_id)
    assert not await _events(db, run_id, "run.interrupted")


@pytest.mark.parametrize("outcome", ["cancel", "failed", "exception", "user-stop", "upstream"])
@pytest.mark.parametrize("exhausted", [False, True])
@pytest.mark.parametrize("detach", [False, True])
async def test_workspace_shutdown_defers_to_reconcile(db, monkeypatch, outcome, exhausted, detach):
    from app.auth import issue_test_token
    from app.db import UsageEventRow, append_event
    from app.openai_compat import ChatCompletionRequest, ChatMessage, chat_completions
    from app.run_service import _inflight_run_tasks, drain_inflight_runs

    monkeypatch.setenv("PICO_RUN_DETACH_ON_DISCONNECT", str(detach).lower())
    get_settings.cache_clear()
    settings = get_settings()
    entered = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def runtime(**kw):
        seen.append(kw["run_id"])
        if exhausted:
            async with db() as session:
                for attempt in (1, 2):
                    await append_event(session, kw["run_id"], "run.resume", {
                        "reason": "api.restart", "attempt": attempt,
                    })
        if outcome == "user-stop":
            async with db() as session:
                run = await session.get(RunRow, kw["run_id"])
                run.cancel_requested = 1
                await session.commit()
        entered.set()
        await release.wait()
        if outcome == "exception":
            raise RuntimeError("502 proxy.upstream_unreachable")
        return RunResult(status="failed", final_text="", error="502 proxy.upstream_unreachable")

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    token = issue_test_token(school_id="school-a", membership_id="member-a", settings=settings)
    response = await chat_completions(
        ChatCompletionRequest(model="pico-deep", stream=True,
                              messages=[ChatMessage(role="user", content="继续整理材料")]),
        authorization=f"Bearer {token}", x_conversation_id="shutdown-conversation",
        x_workspace_id=None, x_pico_membership_id=None, x_pico_display_name=None,
        x_pico_output=None, x_pico_plan=None, settings=settings,
    )

    chunks: list[str] = []

    async def consume():
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        # Exercise the detached SSE path as well as the foreground runtime_task path.
        if detach:
            consumer.cancel()
            await consumer
        if outcome != "upstream":
            run_resume.mark_shutting_down()
        if outcome in {"cancel", "user-stop"}:
            await asyncio.wait_for(
                drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True), timeout=2
            )
        else:
            release.set()
            await asyncio.wait_for(asyncio.gather(*list(_inflight_run_tasks)), timeout=2)
        if not detach and outcome in {"cancel", "user-stop"}:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(consumer, timeout=2)
            assert not any("[DONE]" in c for c in chunks)
        else:
            await asyncio.wait_for(consumer, timeout=2)
        async with db() as session:
            run = await session.get(RunRow, seen[0])
            if outcome in {"upstream", "user-stop"}:
                assert run.status == ("cancelled" if outcome == "user-stop" else "failed")
                if outcome == "upstream":
                    assert run.error == "502 proxy.upstream_unreachable"
            else:
                assert run.status == "running"
                assert not run.cancel_requested
                assert not (await session.scalars(select(UsageEventRow))).all()
                await reconcile_orphaned_runs(session)
                assert run.status == ("failed" if exhausted else "running")
                if exhausted:
                    assert run.error == "run owner was lost during API restart"
        if exhausted and outcome not in {"upstream", "user-stop"}:
            assert (await _events(db, seen[0], "run.status"))[-1]["code"] == "api.restart"
    finally:
        release.set()
        # Finish a failed test's runtime before closing its SSE consumer.
        await asyncio.gather(*list(_inflight_run_tasks), return_exceptions=True)
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.parametrize("owner", ["workspace", "resume"])
@pytest.mark.parametrize("status", ["succeeded", "failed"])
async def test_shutdown_waits_for_terminal_run_usage(db, monkeypatch, owner, status):
    from app.auth import issue_test_token
    from app.db import UsageEventRow
    from app.openai_compat import ChatCompletionRequest, ChatMessage, chat_completions
    from app.run_service import _inflight_run_tasks, _track_inflight, drain_inflight_runs
    from app.usage_ledger import emit_llm_usage_after_run

    metering = asyncio.Event()
    release = asyncio.Event()

    async def delayed_meter(*args, **kwargs):
        metering.set()
        await release.wait()
        await emit_llm_usage_after_run(*args, **kwargs)

    async def runtime(**_kw):
        return RunResult(status=status, final_text="处理完毕。",
                         error="502 upstream error" if status == "failed" else None,
                         token_usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})

    async def no_wait():
        return None

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    monkeypatch.setattr("app.usage_ledger.emit_llm_usage_after_run", delayed_meter)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    consumer = None
    if owner == "resume":
        _, run_id = await _add_run(db, spec=_spec())
        task = asyncio.create_task(run_resume.resume_run(run_id))
        _track_inflight(task, cancel_on_shutdown=True)
    else:
        settings = get_settings()
        token = issue_test_token(school_id="school-a", membership_id="member-a", settings=settings)
        response = await chat_completions(
            ChatCompletionRequest(model="pico-deep", stream=True,
                                  messages=[ChatMessage(role="user", content="继续整理材料")]),
            authorization=f"Bearer {token}", x_conversation_id="terminal-usage",
            x_workspace_id=None, x_pico_membership_id=None, x_pico_display_name=None,
            x_pico_output=None, x_pico_plan=None, settings=settings,
        )

        async def consume():
            async for _chunk in response.body_iterator:
                pass

        consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(metering.wait(), timeout=2)
        async with db() as session:
            run = (await session.scalars(select(RunRow))).one()
            run_id = run.id
            assert run.status == status  # Terminal commit already succeeded; usage is still pending.
        run_resume.mark_shutting_down()
        asyncio.get_running_loop().call_soon(release.set)
        await asyncio.wait_for(
            drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True), timeout=2
        )
        if consumer is not None:
            await asyncio.wait_for(consumer, timeout=2)
        async with db() as session:
            assert (await session.get(RunRow, run_id)).status == status
            rows = (await session.scalars(select(UsageEventRow))).all()
            assert len(rows) == 1
            assert rows[0].run_id == run_id and rows[0].total_tokens == 12
    finally:
        release.set()
        await asyncio.gather(*list(_inflight_run_tasks), return_exceptions=True)
        if consumer is not None:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.parametrize("stage", ["ledger", "turn", "resume-spec"])
@pytest.mark.parametrize("detach", [False, True])
async def test_shutdown_during_preparation_hands_off_without_starting_runtime(
    db, monkeypatch, stage, detach
):
    from app import openai_compat, run_service
    from app.auth import issue_test_token
    from app.db import UsageEventRow
    from sqlalchemy.ext.asyncio import AsyncSession

    monkeypatch.setenv("PICO_RUN_DETACH_ON_DISCONNECT", str(detach).lower())
    get_settings.cache_clear()
    settings = get_settings()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def runtime(**kw):
        calls.append(kw["run_id"])
        return RunResult(status="failed", final_text="", error="502 proxy.upstream_unreachable")

    if stage == "ledger":
        original = AsyncSession.commit

        async def commit(session):
            if any(isinstance(row, RunRow) for row in session.new):
                entered.set()
                await release.wait()
            await original(session)

        monkeypatch.setattr(AsyncSession, "commit", commit)
    else:
        owner, name = (
            (openai_compat, "_caps_with_turn") if stage == "turn" else (run_resume, "save_spec")
        )
        original = getattr(owner, name)

        async def prepare(*args):
            entered.set()
            await release.wait()
            return await original(*args)

        monkeypatch.setattr(owner, name, prepare)

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    token = issue_test_token(school_id="school-a", membership_id="member-a", settings=settings)
    response = await openai_compat.chat_completions(
        openai_compat.ChatCompletionRequest(
            model="pico-deep", stream=True,
            messages=[openai_compat.ChatMessage(role="user", content="继续整理材料")],
        ),
        authorization=f"Bearer {token}", x_conversation_id="prepare-shutdown",
        x_workspace_id=None, x_pico_membership_id=None, x_pico_display_name=None,
        x_pico_output=None, x_pico_plan=None, settings=settings,
    )

    chunks: list[str] = []

    async def consume():
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        run_resume.mark_shutting_down()
        run_service.cancel_shutdown_runs()
        release.set()
        # A connected SSE closes with its cancelled owner instead of emitting [DONE].
        results = await asyncio.wait_for(
            asyncio.gather(consumer, return_exceptions=True), timeout=3
        )
        assert isinstance(results[0], asyncio.CancelledError)
        assert not any("[DONE]" in c for c in chunks)
        await run_service.drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True)
        assert calls == []  # The listener is closing; execution must wait for the next process.
        async with db() as session:
            run = (await session.scalars(select(RunRow))).one()
            run_id = run.id
            assert run.status == "running" and not run.cancel_requested
            assert run_resume.spec_of(run) is not None
            assert not (await session.scalars(select(UsageEventRow))).all()
            assert await reconcile_orphaned_runs(session) == {
                "cancelled": 0, "failed": 0, "resumable": 1,
            }
        assert await _events(db, run_id, "run.interrupted") == [{"reason": "api.restart", "calls": 0}]

        async def resume(resumed_id):
            calls.append(resumed_id)

        monkeypatch.setattr(run_resume, "_shutting_down", False)
        monkeypatch.setattr(run_resume, "resume_run", resume)
        assert await run_resume.resume_orphaned_runs() == 1
        await run_service.drain_inflight_runs()
        assert calls == [run_id]
        assert [event["attempt"] for event in await _events(db, run_id, "run.resume")] == [1]
    finally:
        release.set()
        await asyncio.gather(*list(run_service._inflight_run_tasks), return_exceptions=True)
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


@pytest.mark.parametrize("sidebar", [False, True])
async def test_non_workspace_stream_reaches_success_metering(db, monkeypatch, sidebar):
    """A tracking observer must not turn preparation into a failed, blocked meter."""
    from app import openai_compat, run_service, usage_ledger
    from app.auth import issue_test_token
    from app.db import UsageEventRow

    monkeypatch.delenv("PICO_RUNNER_URL")
    metering = asyncio.Event()
    release = asyncio.Event()
    tracked = []
    real_track = run_service._track_inflight
    real_meter = usage_ledger.emit_llm_usage_after_run

    def track(task):
        tracked.append(task)
        real_track(task)

    async def meter(*args, **kwargs):
        metering.set()
        await release.wait()
        await real_meter(*args, **kwargs)

    async def runtime(**_kw):
        return RunResult(status="succeeded", final_text="处理完毕。", token_usage={
            "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12,
        })

    monkeypatch.setattr(run_service, "_track_inflight", track)
    monkeypatch.setattr(usage_ledger, "emit_llm_usage_after_run", meter)
    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    messages = [openai_compat.ChatMessage(role="user", content="继续说明")]
    if sidebar:
        messages.insert(0, openai_compat.ChatMessage(
            role="system", content=openai_compat.EDU_SIDEBAR_MARK,
        ))
    token = issue_test_token(school_id="school-a", membership_id="member-a")
    response = await openai_compat.chat_completions(
        openai_compat.ChatCompletionRequest(model="pico-fast", stream=True, messages=messages),
        authorization=f"Bearer {token}", x_conversation_id="non-workspace",
        x_workspace_id=None, x_pico_membership_id=None, x_pico_display_name=None,
        x_pico_output=None, x_pico_plan=None, settings=get_settings(),
    )

    async def consume():
        return b"".join([chunk async for chunk in response.body_iterator])

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(metering.wait(), timeout=2)
        async with db() as session:
            run = (await session.scalars(select(RunRow))).one()
            assert run.status == "succeeded", run.error
        assert len(tracked) == len(set(tracked))
    finally:
        # The failure path meters too; always release it so a red test cannot hang teardown.
        release.set()
        wire = await asyncio.wait_for(consumer, timeout=3)
    assert wire.endswith(b"data: [DONE]\n\n")
    async with db() as session:
        usage = (await session.scalars(select(UsageEventRow))).one()
        assert usage.total_tokens == 12


@pytest.mark.asyncio
async def test_restart_resume_merges_pre_and_post_tool_spend_without_double_count(db, monkeypatch) -> None:
    """#1581: restart resume re-injects tool pricer and merges pre/post search rows once."""
    import pico_orchestrator.runtime as rt
    from app.run_service import _inflight_run_tasks
    from app.settings import millipoints_for_usage, tool_millipoints_for_run
    from app.usage_ledger import record_usage_event
    from pico_orchestrator.true_pi.client import FakeTransport
    from pico_orchestrator.true_pi.runtime import run_true_pi_agent

    caps_in = RunCaps(max_seconds=21_600, min_artifacts=0, backend_model="gemini-3.8-flash", max_millipoints=50_000,
                      millipoints_for_usage=millipoints_for_usage, tool_millipoints_for_run=tool_millipoints_for_run)
    spec = run_resume.build_spec(caps=caps_in, principal=_principal(), conversation_id="conv-tool-spend", task_id="t")
    assert spec is not None and json.dumps(spec)
    assert not ({"tool_millipoints_for_run", "millipoints_for_usage"} & set(spec["caps"]))
    task_id, run_id = await _add_run(db, spec=spec)

    async def add_search() -> None:
        await record_usage_event(school_id="school-a", membership_id="member-a", kind="search", model="web_search",
                                 tokens_unknown=True, task_id=task_id, run_id=run_id, source="web_search",
                                 extra={"tool": "web_search", "query_count": 1, "ok": True})

    await add_search()
    await add_search()  # 2 * 14,500 = 29,000 before restart
    observed: dict[str, Any] = {}

    async def fake_runtime(**kw: Any) -> RunResult:
        caps, principal = kw["caps"], kw["principal"]
        assert caps.tool_millipoints_for_run is tool_millipoints_for_run
        observed["before"] = await caps.tool_millipoints_for_run(principal, run_id)
        await add_search()  # +14,500 = 43,500; llm row below must be skipped
        await record_usage_event(school_id="school-a", membership_id="member-a", kind="llm", model="gemini-3.8-flash",
                                 prompt_tokens=20_000, completion_tokens=0, total_tokens=20_000, tokens_unknown=False,
                                 task_id=task_id, run_id=run_id, source="prior-llm")
        observed["after_1"] = await caps.tool_millipoints_for_run(principal, run_id)
        observed["after_2"] = await caps.tool_millipoints_for_run(principal, run_id)
        usage = {"input": 20_000, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 20_000}
        msg = {"role": "assistant", "content": [{"type": "text", "text": "继续"}], "usage": usage}
        tr = FakeTransport(scripted=[{"type": "agent_start"}, {"type": "turn_start"},
                                     {"type": "message_end", "message": msg}, {"type": "turn_end", "message": msg}],
                           assistant_text="")
        return await run_true_pi_agent(prompt=kw["prompt"], principal=principal, emit=kw["emit"],
                                       is_cancelled=kw["is_cancelled"], caps=caps, transport=tr, run_id=run_id)

    async def no_wait() -> None: return None
    monkeypatch.setattr(rt, "run_agent_runtime", fake_runtime)
    monkeypatch.setattr(run_resume, "_wait_runner", no_wait)
    assert await run_resume.resume_orphaned_runs() == 1
    await asyncio.gather(*list(_inflight_run_tasks))
    assert observed == {"before": 29_000, "after_1": 43_500, "after_2": 43_500}
    assert (await _events(db, run_id, "run.spend"))[-1]["millipoints"] == 53_500
    assert (await _events(db, run_id, "run.status"))[-1]["code"] == "spend.stop"


# --- _execute_run owners: mobile task bridge / re-run / automation (#1594) ---

_DONE = RunResult(
    status="succeeded",
    final_text="做好了，20 页。",
    token_usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
)
# Restart bookkeeping, the cut tool call, and the retry source link differ by design.
_SKIP_TYPES = {"run.resume", "run.interrupted", "tool.result", "run.retry_created"}


async def _no_wait() -> None:
    return None


async def _start_owner(factory, origin: str, *, conversation_id: str | None = "conv-m") -> str:
    """Start a run the way /v1/tasks (mobile), 重新运行 (retry) or automation (plain) does."""
    from app import run_service

    source = "mobile" if origin == "mobile" else None
    async with factory() as session:
        _task, run = await run_service.create_task(
            session, _principal(), "长任务", "做 20 页 PPT",
            conversation_id=conversation_id, source=source,
        )
        if origin == "retry":
            run.status = "failed"
            await session.commit()
            run = await run_service.retry_failed_run(session, run)
        run_id = run.id
    await run_service.start_run_background(run_id, _principal())
    return run_id


async def _ending(factory, run_id: str) -> tuple[Any, ...]:
    """What the teacher / desktop importer sees once the run is over."""
    from app.db import UsageEventRow

    async with factory() as session:
        run = await session.get(RunRow, run_id)
        events = (
            await session.execute(
                select(EventRow).where(EventRow.run_id == run_id).order_by(EventRow.seq)
            )
        ).scalars().all()
        usage = (
            await session.scalars(select(UsageEventRow).where(UsageEventRow.run_id == run_id))
        ).all()
        blob = json.loads(run.token_usage_json or "{}")
    tail = [
        (e.type, e.payload)
        for e in events
        if e.type not in _SKIP_TYPES and not e.type.startswith("skill.")
    ]
    return (
        run.status,
        run.error,
        tail,
        [(u.source, u.total_tokens) for u in usage],
        run_resume.SPEC_KEY in blob,
    )


async def _shutdown_mid_tool(db, monkeypatch, origin: str, calls: list, **start: Any) -> str:
    from app.run_service import drain_inflight_runs

    entered = asyncio.Event()

    async def runtime(**kw: Any) -> RunResult:
        calls.append(kw)
        if len(calls) == 1:
            await kw["emit"]("tool.result", {"tool": "workspace_output", "ok": True})
            entered.set()
            await asyncio.Future()  # Cut by the deploy in the middle of a tool call.
        return _DONE

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    monkeypatch.setattr(run_resume, "_wait_runner", _no_wait)
    run_id = await _start_owner(db, origin, **start)
    await asyncio.wait_for(entered.wait(), timeout=2)
    run_resume.mark_shutting_down()
    # Registered cancel_on_shutdown: drain cancels at once instead of waiting 45 s.
    await asyncio.wait_for(
        drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True), timeout=2
    )
    monkeypatch.setattr(run_resume, "_shutting_down", False)
    return run_id


@pytest.mark.parametrize("origin", ["mobile", "retry"])
async def test_execute_run_resumes_after_deploy_like_an_uncut_run(db, monkeypatch, origin):
    from app.db import UsageEventRow
    from app.run_service import _inflight_run_tasks

    async def straight(**_kw: Any) -> RunResult:
        return _DONE

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", straight)
    uncut = await _start_owner(db, origin)
    await asyncio.gather(*list(_inflight_run_tasks))
    expected = await _ending(db, uncut)
    assert expected[0] == "succeeded" and expected[3] == [("run_service", 12)]

    calls: list[dict[str, Any]] = []
    run_id = await _shutdown_mid_tool(db, monkeypatch, origin, calls)
    async with db() as session:
        run = await session.get(RunRow, run_id)
        assert run.status == "running" and not run.cancel_requested
        assert run_resume.spec_of(run)["via"] == run_resume.VIA_RUN_SERVICE
        assert not (await session.scalars(
            select(UsageEventRow).where(UsageEventRow.run_id == run_id)
        )).all()
        assert await reconcile_orphaned_runs(session, RunRow.id == run_id) == {
            "cancelled": 0, "failed": 0, "resumable": 1,
        }
    assert await _events(db, run_id, "run.interrupted") == [{"reason": "api.restart", "calls": 0}]

    assert await run_resume.resume_orphaned_runs() == 1
    await asyncio.gather(*list(_inflight_run_tasks))
    assert len(calls) == 2
    first, again = calls
    assert again["run_id"] == run_id and again["conversation_id"] == "conv-m"
    assert again["prompt"].startswith(run_resume.RESTART_PROMPT)
    assert "原任务：做 20 页 PPT" in again["prompt"]
    assert again["caps"].tool_millipoints_for_run is not None
    assert 0 < again["caps"].max_seconds <= first["caps"].max_seconds
    assert await _events(db, run_id, "run.resume") == [
        {"reason": "api.restart", "attempt": 1, "max": 2, "user_message": run_resume.TEACHER_NOTE}
    ]
    assert await _ending(db, run_id) == expected
    if origin == "mobile":
        async with db() as session:
            assert (await session.get(TaskRow, (await session.get(RunRow, run_id)).task_id)).source == "mobile"


@pytest.mark.parametrize("why", ["exhausted", "user-stop"])
async def test_execute_run_restart_without_resume_left(db, monkeypatch, why):
    from app.db import append_event

    calls: list[dict[str, Any]] = []
    run_id = await _shutdown_mid_tool(db, monkeypatch, "mobile", calls)
    async with db() as session:
        if why == "exhausted":
            for attempt in (1, 2):
                await append_event(session, run_id, "run.resume", {
                    "reason": "api.restart", "attempt": attempt,
                }, commit=False)
        else:
            run = await session.get(RunRow, run_id)
            run.cancel_requested = 1
        await session.commit()
    async with db() as session:
        counts = await reconcile_orphaned_runs(session, RunRow.id == run_id)
    assert await run_resume.resume_orphaned_runs() == 0
    assert len(calls) == 1
    if why == "exhausted":
        assert counts == {"cancelled": 0, "failed": 1, "resumable": 0}
        assert (await _events(db, run_id, "run.status"))[-1]["code"] == "api.restart"
    else:
        assert counts == {"cancelled": 1, "failed": 0, "resumable": 0}


async def test_execute_run_without_conversation_still_fails_as_restart(db, monkeypatch):
    """Automation without a conversation has no Pi session to carry on."""
    from app.run_service import drain_inflight_runs

    entered = asyncio.Event()

    async def runtime(**_kw: Any) -> RunResult:
        entered.set()
        await asyncio.Future()
        return _DONE

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", runtime)
    run_id = await _start_owner(db, "plain", conversation_id=None)
    await asyncio.wait_for(entered.wait(), timeout=2)
    run_resume.mark_shutting_down()
    # Not a shutdown-cancel owner: it gets the soft drain, then is cut.
    result = await asyncio.wait_for(
        drain_inflight_runs(timeout_s=0.05, cancel_shutdown_tasks=True), timeout=2
    )
    assert result["timed_out"] == 1
    async with db() as session:
        run = await session.get(RunRow, run_id)
        assert run.status == "running" and run_resume.spec_of(run) is None
        counts = await reconcile_orphaned_runs(session, RunRow.id == run_id)
    assert counts == {"cancelled": 0, "failed": 1, "resumable": 0}
    assert (await _events(db, run_id, "run.status"))[-1]["code"] == "api.restart"
    assert await _events(db, run_id, "run.interrupted") == []


async def test_mobile_resume_brings_back_photos_and_workspace_files(db, monkeypatch):
    """Cut before Pi saw the turn: the resumed model still gets the photo."""
    import io

    from app.artifact_store import encode_artifact_payload
    from app.db import ArtifactRow
    from app.edu_files import UPLOAD_TASK_PREFIX
    from app.run_service import _inflight_run_tasks
    from pico_orchestrator.true_pi import runner
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    stored, encoding, size, digest = encode_artifact_payload(buf.getvalue())
    async with db() as session:
        upload = TaskRow(id=new_id(), school_id="school-a", membership_id="member-a",
                         title=f"{UPLOAD_TASK_PREFIX}p.png", conversation_id="conv-m")
        session.add(upload)
        await session.flush()
        session.add(ArtifactRow(id=new_id(), task_id=upload.id, kind="png", title="p.png",
                                inline=stored, content_encoding=encoding, content_sha256=digest,
                                byte_size=size, origin="upload"))
        await session.commit()
    seen: list[tuple[int, list]] = []
    calls: list[dict[str, Any]] = []

    async def track_files(**kw: Any) -> None:
        seen.append((len(kw["caps"].images or []), runner.take_conversation_files("member-a", "conv-m")))

    run_id = await _shutdown_mid_tool(db, monkeypatch, "mobile", calls)
    await track_files(**calls[0])
    assert seen[0][0] == 1 and [name for name, _ in seen[0][1]] == ["p.png"]
    # A new process: nothing of the first start is left in memory.
    assert not runner.has_conversation_files("member-a", "conv-m")
    async with db() as session:
        blob = run_resume.spec_of(await session.get(RunRow, run_id))
        assert "images" not in blob["caps"]

    real = _DONE

    async def resumed(**kw: Any) -> RunResult:
        calls.append(kw)
        await track_files(**kw)
        return real

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", resumed)
    assert await run_resume.resume_orphaned_runs() == 1
    await asyncio.gather(*list(_inflight_run_tasks))
    assert seen[1][0] == 1 and [name for name, _ in seen[1][1]] == ["p.png"]
    async with db() as session:
        assert (await session.get(RunRow, run_id)).status == "succeeded"


async def test_execute_run_resume_keeps_one_wall_clock(db, monkeypatch):
    from app.run_service import _inflight_run_tasks

    calls: list[dict[str, Any]] = []
    run_id = await _shutdown_mid_tool(db, monkeypatch, "retry", calls)
    async with db() as session:
        run = await session.get(RunRow, run_id)
        blob = json.loads(run.token_usage_json)
        blob[run_resume.SPEC_KEY]["started"] -= 600  # The first start was 10 minutes ago.
        run.token_usage_json = json.dumps(blob)
        await session.commit()
    assert await run_resume.resume_orphaned_runs() == 1
    await asyncio.gather(*list(_inflight_run_tasks))
    first, again = calls
    assert 0 < again["caps"].max_seconds <= first["caps"].max_seconds - 600
