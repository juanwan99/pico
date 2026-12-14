"""#1627: stopping a parked plan must finish the OpenAI stream normally."""

import asyncio
import json

import pytest
from app.auth import decode_token, issue_test_token
from app.db import RunRow, init_db, session_factory
from app.main import cancel_run
from app.openai_compat import ChatCompletionRequest, ChatMessage, chat_completions
from app.settings import get_settings
from fastapi import HTTPException
from pico_orchestrator import ask_user
from pico_orchestrator.run_types import RunResult
from sqlalchemy import select


@pytest.fixture
async def stream_env(tmp_path, monkeypatch):
    from app import db

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'stop.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_PI_AGENT_RUNTIME", "true")
    monkeypatch.setenv("PICO_RUNNER_URL", "")
    get_settings.cache_clear()
    db._engine = None
    db._Session = None
    await init_db()
    yield get_settings()
    await db._engine.dispose()
    get_settings.cache_clear()


async def open_stream(settings, member="teacher-a"):
    token = issue_test_token(school_id="school-a", membership_id=member, settings=settings)
    response = await chat_completions(
        ChatCompletionRequest(
            model="pico-agent", stream=True,
            messages=[ChatMessage(role="user", content="先计划这件活")],
            metadata={"pico_plan": True},
        ),
        authorization=f"Bearer {token}", x_conversation_id=f"conversation-{member}",
        x_workspace_id=None, x_pico_membership_id=None, settings=settings,
    )
    return response.body_iterator, decode_token(token, settings)


async def collect(iterator, chunks):
    async for chunk in iterator:
        chunks.append(chunk)


def content(chunks):
    return "".join(
        json.loads(chunk.decode()[6:])["choices"][0]["delta"].get("content", "")
        for chunk in chunks if chunk.startswith(b"data: {")
    )


@pytest.mark.parametrize("detach", [False, True])
@pytest.mark.parametrize("partial", [False, True])
async def test_stop_parked_plan_finishes_stream(stream_env, monkeypatch, detach, partial):
    import pico_orchestrator.runtime as rt

    settings = stream_env.model_copy(update={"pico_run_detach_on_disconnect": detach})
    parked = asyncio.Event()
    run_id = None

    async def runner(*, emit, caps, run_id: str, is_cancelled, **kwargs):
        assert caps.plan_on
        if partial:
            await emit("message.stream", {"text": "已经写出的正文"})
            await emit("message.stream", {"text": "，停止前已排队的末尾。"})

        async def on_event(kind, payload):
            await emit(kind, payload)
            if kind == "ui.prompt.begin":
                parked.set()

        # Mirror true_pi tool_server: ask_user.park runs in a child task and
        # the runtime returns RunResult(status="cancelled") when stopped.
        park_task = asyncio.create_task(
            ask_user.park(run_id, "确认计划？", ["继续", "修改"], on_event)
        )
        try:
            await park_task
        except asyncio.CancelledError:
            if await is_cancelled():
                return RunResult(status="cancelled", final_text="")
            raise
        return RunResult(status="succeeded", final_text="完成")

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    iterator, principal = await open_stream(settings)
    chunks = []
    reader = asyncio.create_task(collect(iterator, chunks))
    await asyncio.wait_for(parked.wait(), 5)
    async with session_factory()() as session:
        run_id = (await session.scalars(select(RunRow.id))).one()
        stopped = await cancel_run(run_id, principal=principal, session=session)
        assert stopped["run"]["status"] == "cancelled"
    await asyncio.wait_for(reader, 5)

    assert chunks[-1] == b"data: [DONE]\n\n"
    assert json.loads(chunks[-2].decode()[6:])["choices"][0]["finish_reason"] == "stop"
    text = content(chunks)
    if partial:
        assert text == "已经写出的正文，停止前已排队的末尾。"
    assert not any(word in text for word in ("错误", "维护", "重启", "没有生成", "重新运行"))
    assert ask_user.pending(run_id) is None
    # Reopen the ledger after completion, as the refreshed top strip does.
    async with session_factory()() as session:
        run = await session.get(RunRow, run_id)
        assert run.status == "cancelled" and run.cancel_requested == 1
        assert run.error is None


async def test_cancelled_result_without_text_is_not_empty_reply_error(stream_env, monkeypatch):
    import pico_orchestrator.runtime as rt

    async def runner(**kwargs):
        return RunResult(status="cancelled", final_text="")

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    iterator, _ = await open_stream(stream_env)
    chunks = []
    await collect(iterator, chunks)
    assert chunks[-1] == b"data: [DONE]\n\n"
    assert "没有生成" not in content(chunks)


@pytest.mark.parametrize("detach", [False, True])
async def test_unrequested_runtime_cancel_remains_interrupted(stream_env, monkeypatch, detach):
    import pico_orchestrator.runtime as rt

    async def runner(**kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    settings = stream_env.model_copy(update={"pico_run_detach_on_disconnect": detach})
    iterator, _ = await open_stream(settings)
    chunks = []
    with pytest.raises(asyncio.CancelledError):
        await collect(iterator, chunks)
    assert not any(b"[DONE]" in chunk for chunk in chunks)
    assert not any(b'"finish_reason": "stop"' in chunk for chunk in chunks)


async def test_runtime_cancelled_error_after_stop_is_not_swallowed(stream_env, monkeypatch):
    import pico_orchestrator.runtime as rt

    started = asyncio.Event()
    leak = asyncio.Event()

    async def runner(**kwargs):
        started.set()
        await leak.wait()
        raise asyncio.CancelledError

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    iterator, principal = await open_stream(stream_env)
    chunks = []
    reader = asyncio.create_task(collect(iterator, chunks))
    await asyncio.wait_for(started.wait(), 5)
    async with session_factory()() as session:
        run_id = (await session.scalars(select(RunRow.id))).one()
        await cancel_run(run_id, principal=principal, session=session)
    leak.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(reader, 5)
    assert not any(b"[DONE]" in chunk for chunk in chunks)
    assert not any(b'"finish_reason": "stop"' in chunk for chunk in chunks)


@pytest.mark.parametrize("detach", [False, True])
async def test_shutdown_drain_cancel_remains_interrupted_when_connected(
    stream_env, monkeypatch, detach
):
    import pico_orchestrator.runtime as rt
    from app import run_resume, run_service

    started = asyncio.Event()

    async def runner(*, emit, **kwargs):
        await emit("message.stream", {"text": "半截正文"})
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    settings = stream_env.model_copy(update={"pico_run_detach_on_disconnect": detach})
    iterator, _ = await open_stream(settings)
    chunks = []
    reader = asyncio.create_task(collect(iterator, chunks))
    await asyncio.wait_for(started.wait(), 5)
    monkeypatch.setattr(run_resume, "shutting_down", lambda: True)
    await run_service.drain_inflight_runs(timeout_s=0.0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(reader, 5)
    assert content(chunks) == "半截正文"
    assert not any(b"[DONE]" in chunk for chunk in chunks)
    assert not any(b'"finish_reason": "stop"' in chunk for chunk in chunks)


@pytest.mark.parametrize("mode", ["close", "cancel"])
async def test_disconnect_parked_plan_cancels_background(stream_env, monkeypatch, mode):
    import pico_orchestrator.runtime as rt
    from app import run_service

    background = []
    track = run_service._track_inflight

    def track_background(task, **kwargs):
        background.append(task)
        track(task, **kwargs)

    monkeypatch.setattr(run_service, "_track_inflight", track_background)
    parked = asyncio.Event()
    cleaned = asyncio.Event()

    async def runner(*, emit, run_id, **kwargs):
        async def on_event(kind, payload):
            await emit(kind, payload)
            if kind == "ui.prompt.begin":
                parked.set()

        try:
            await emit("message.stream", {"text": "已经写出的正文"})
            await ask_user.park(run_id, "确认计划？", ["继续", "修改"], on_event)
        finally:
            async with session_factory()() as session:
                run = await session.get(RunRow, run_id)
                assert run.status == "cancelled" and run.cancel_requested
            cleaned.set()

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    settings = stream_env.model_copy(update={"pico_run_detach_on_disconnect": False})
    iterator, _ = await open_stream(settings)
    assert b'"role": "assistant"' in await anext(iterator)
    assert "已经写出的正文" in (await anext(iterator)).decode()
    await asyncio.wait_for(parked.wait(), 5)
    if mode == "close":
        await asyncio.wait_for(iterator.aclose(), 5)
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(iterator.athrow(asyncio.CancelledError()), 5)
    assert cleaned.is_set()
    assert len(background) == 1 and background[0].cancelled()


async def test_stop_commits_before_waking_plan(stream_env, monkeypatch):
    from app.db import TaskRow, new_id

    _, principal = await open_stream(stream_env)
    async with session_factory()() as session:
        task = TaskRow(
            id=new_id(), school_id=principal.school_id,
            membership_id=principal.membership_id, title="plan",
        )
        run = RunRow(id=new_id(), task_id=task.id, status="running")
        session.add_all([task, run])
        await session.commit()
        order = []
        commit = session.commit

        async def record_commit():
            await commit()
            order.append("commit")

        monkeypatch.setattr(session, "commit", record_commit)
        monkeypatch.setattr(ask_user, "cancel", lambda rid: order.append("wake"))
        await cancel_run(run.id, principal=principal, session=session)
        assert order[0] == "commit", order
        assert "wake" in order


@pytest.mark.parametrize(
    ("owner", "status", "expected_status"),
    [("teacher-b", "running", 404), ("teacher-a", "succeeded", 409)],
)
async def test_rejected_stop_does_not_wake_plan(
    stream_env, monkeypatch, owner, status, expected_status,
):
    from app.db import TaskRow, new_id

    _, principal = await open_stream(stream_env)
    wake_calls = []
    monkeypatch.setattr(ask_user, "cancel", wake_calls.append)
    async with session_factory()() as session:
        task = TaskRow(
            id=new_id(), school_id=principal.school_id, membership_id=owner, title="plan",
        )
        run = RunRow(id=new_id(), task_id=task.id, status=status)
        session.add_all([task, run])
        await session.commit()
        with pytest.raises(HTTPException) as rejected:
            await cancel_run(run.id, principal=principal, session=session)
        assert rejected.value.status_code == expected_status
        assert wake_calls == []
        await session.refresh(run)
        assert run.status == status and not run.cancel_requested


async def test_stop_does_not_finish_another_teachers_stream(stream_env, monkeypatch):
    import pico_orchestrator.runtime as rt

    waiting = {member: asyncio.Event() for member in ("teacher-a", "teacher-b")}
    runs = {}

    async def runner(*, emit, principal, run_id, is_cancelled, **kwargs):
        member = principal.membership_id
        runs[member] = run_id

        async def on_event(kind, payload):
            await emit(kind, payload)
            if kind == "ui.prompt.begin":
                waiting[member].set()

        park_task = asyncio.create_task(
            ask_user.park(run_id, "确认计划？", ["继续", "修改"], on_event)
        )
        try:
            await park_task
        except asyncio.CancelledError:
            if await is_cancelled():
                return RunResult(status="cancelled", final_text="")
            raise
        return RunResult(status="succeeded", final_text="完成")

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    first, principal = await open_stream(stream_env)
    second, _ = await open_stream(stream_env, "teacher-b")
    first_chunks, second_chunks = [], []
    readers = [asyncio.create_task(collect(first, first_chunks)),
               asyncio.create_task(collect(second, second_chunks))]
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in waiting.values())), 5)
        async with session_factory()() as session:
            await cancel_run(runs["teacher-a"], principal=principal, session=session)
        await asyncio.wait_for(readers[0], 5)
        assert not readers[1].done()
        assert ask_user.pending(runs["teacher-b"]) is not None
        assert ask_user.answer(runs["teacher-b"], "继续")
        await asyncio.wait_for(readers[1], 5)
        assert content(second_chunks) == "完成"
        assert first_chunks[-1] == second_chunks[-1] == b"data: [DONE]\n\n"
    finally:
        for run_id in runs.values():
            ask_user.cancel(run_id)
        await asyncio.gather(*readers, return_exceptions=True)


async def test_legacy_api_restart_and_cancelled_events_refresh_copy(stream_env):
    from app.db import EventRow, TaskRow, new_id
    from app.main import run_events
    from pico_orchestrator.user_errors import FILE_IN_RESULTS, user_message_for_error

    _, principal = await open_stream(stream_env)
    async with session_factory()() as session:
        task = TaskRow(
            id=new_id(),
            school_id=principal.school_id,
            membership_id=principal.membership_id,
            title="legacy-restart",
        )
        run = RunRow(
            id=new_id(),
            task_id=task.id,
            status="failed",
            error="run owner was lost during API restart",
        )
        old_restart = (
            "服务维护或重启导致本次任务中断。"
            "请点「重新运行」继续；刷新后侧栏与主区状态应一致。"
        )
        session.add_all(
            [
                task,
                run,
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=1,
                    type="run.status",
                    payload_json=json.dumps(
                        {
                            "status": "failed",
                            "reason": "api_restart_reconciliation",
                            "error": "run owner was lost during API restart",
                            "code": "api.restart",
                            "user_message": old_restart,
                            "retryable": True,
                            "owner": "infra",
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=2,
                    type="run.status",
                    payload_json=json.dumps(
                        {
                            "status": "failed",
                            "reason": "api_restart_reconciliation",
                            "error": "run owner was lost during API restart",
                            "code": "api.restart",
                            "user_message": old_restart + FILE_IN_RESULTS,
                            "retryable": True,
                            "owner": "infra",
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=3,
                    type="run.status",
                    payload_json=json.dumps(
                        {
                            "status": "cancelled",
                            "code": "cancelled",
                            "user_message": "云端任务已停止。需要结果时可点「重新运行」。",
                            "retryable": False,
                            "owner": "teacher_cancel",
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=4,
                    type="run.resume",
                    payload_json=json.dumps(
                        {
                            "reason": "api.restart",
                            "attempt": 1,
                            "user_message": "服务刚才重启，任务正在从断处接着跑。",
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=5,
                    type="run.status",
                    payload_json=json.dumps(
                        {
                            "status": "failed",
                            "reason": "run owner was lost during API restart",
                            "user_message": old_restart,
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=6,
                    type="run.error",
                    payload_json=json.dumps(
                        {
                            "code": "true_pi.assistant_error",
                            "reason": "terminated",
                            "user_message": old_restart,
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=7,
                    type="tool.result",
                    payload_json=json.dumps(
                        {
                            "tool": "run_command",
                            "ok": False,
                            "message": "云端任务已停止。需要结果时可点「重新运行」。",
                            "user_message": "云端任务已停止。需要结果时可点「重新运行」。",
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=8,
                    type="tool.result",
                    payload_json=json.dumps(
                        {
                            "tool": "ask_user",
                            "ok": False,
                            "code": "cancelled",
                            "message": "云端任务已停止。需要结果时可点「重新运行」。",
                            "user_message": "云端任务已停止。需要结果时可点「重新运行」。",
                        },
                        ensure_ascii=False,
                    ),
                ),
                EventRow(
                    id=new_id(),
                    run_id=run.id,
                    seq=9,
                    type="tool.result",
                    payload_json=json.dumps(
                        {
                            "tool": "web_search",
                            "ok": False,
                            "code": "run.cancelled",
                            "message": "raw tool msg",
                            "user_message": "云端任务已停止。需要结果时可点「重新运行」。",
                        },
                        ensure_ascii=False,
                    ),
                ),
            ]
        )
        await session.commit()

        data = await run_events(run.id, after_seq=0, principal=principal, session=session)
        events = data["events"]
        assert [e["seq"] for e in events] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
        assert events[0]["created_at"] is not None
        assert events[0]["payload"]["code"] == "api.restart"
        assert events[0]["payload"]["retryable"] is True
        assert events[0]["payload"]["owner"] == "infra"
        assert events[0]["payload"]["user_message"] == user_message_for_error(
            "run owner was lost during API restart", code="api.restart"
        )
        assert "应一致" not in events[0]["payload"]["user_message"]

        assert events[1]["payload"]["user_message"] == user_message_for_error(
            "run owner was lost during API restart", code="api.restart", has_deliverable=True
        )
        assert FILE_IN_RESULTS in events[1]["payload"]["user_message"]
        assert "应一致" not in events[1]["payload"]["user_message"]

        assert events[2]["payload"]["code"] == "cancelled"
        assert "重新运行" not in events[2]["payload"]["user_message"]
        assert "云端任务已停止" in events[2]["payload"]["user_message"]

        assert events[3]["payload"]["user_message"] == "服务刚才重启，任务正在从断处接着跑。"

        assert events[4]["payload"]["user_message"] == user_message_for_error(
            "run owner was lost during API restart", code=None
        )
        assert "应一致" not in events[4]["payload"]["user_message"]

        assert events[5]["payload"]["user_message"] == user_message_for_error(
            "terminated", code="true_pi.assistant_error"
        )
        assert "应一致" not in events[5]["payload"]["user_message"]

        expected_cancelled = user_message_for_error(None, code="cancelled")
        assert events[6]["payload"]["user_message"] == expected_cancelled
        assert events[6]["payload"]["message"] == expected_cancelled
        assert events[7]["payload"]["user_message"] == expected_cancelled
        assert events[7]["payload"]["message"] == expected_cancelled
        assert events[8]["payload"]["user_message"] == expected_cancelled
        assert events[8]["payload"]["message"] == "raw tool msg"


def test_cancelled_status_omits_missing_rerun_button():
    from pico_orchestrator.user_errors import cancelled_status, user_message_for_error

    payload = cancelled_status()
    assert payload["status"] == "cancelled"
    assert payload["code"] == "cancelled"
    assert "云端任务已停止" in payload["user_message"]
    assert "重新运行" not in payload["user_message"]
    assert "应一致" not in payload["user_message"]
    assert "重新运行" not in user_message_for_error(None, code="cancelled")
    assert "重新运行" not in user_message_for_error("tool cancelled", code="wall.stop")
