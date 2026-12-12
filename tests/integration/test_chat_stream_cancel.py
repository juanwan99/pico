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

    async def runner(*, emit, caps, run_id: str, **kwargs):
        assert caps.plan_on
        if partial:
            await emit("message.stream", {"text": "已经写出的正文"})
            await emit("message.stream", {"text": "，停止前已排队的末尾。"})

        async def on_event(kind, payload):
            await emit(kind, payload)
            if kind == "ui.prompt.begin":
                parked.set()

        await ask_user.park(run_id, "确认计划？", ["继续", "修改"], on_event)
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


async def test_unrequested_runtime_cancel_remains_interrupted(stream_env, monkeypatch):
    import pico_orchestrator.runtime as rt

    async def runner(**kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(rt, "run_agent_runtime", runner)
    iterator, _ = await open_stream(stream_env)
    chunks = []
    with pytest.raises(asyncio.CancelledError):
        await collect(iterator, chunks)
    assert not any(b"[DONE]" in chunk for chunk in chunks)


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

    async def runner(*, emit, principal, run_id, **kwargs):
        member = principal.membership_id
        runs[member] = run_id

        async def on_event(kind, payload):
            await emit(kind, payload)
            if kind == "ui.prompt.begin":
                waiting[member].set()

        await ask_user.park(run_id, "确认计划？", ["继续", "修改"], on_event)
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
