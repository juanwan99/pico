"""#1754: deploy and shutdown must wait for non-stream direct replies."""

import asyncio

import pytest
from app import db, openai_compat, run_service
from app.auth import issue_test_token
from app.openai_compat import ChatCompletionRequest, ChatMessage, chat_completions
from app.settings import get_settings
from sqlalchemy import select
from test_task_conversation_run_artifacts import _fresh_db, _GoneRequest, _json_only_call


@pytest.fixture
async def direct(tmp_path, monkeypatch):
    settings = await _fresh_db(tmp_path, monkeypatch, "direct-drain.db")
    started = asyncio.Event()
    reply = asyncio.get_running_loop().create_future()

    async def stream_chat(*_args, **_kwargs):
        started.set()
        yield await reply

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", stream_chat)
    yield settings, started, reply
    await db._engine.dispose()
    db._engine = None
    db._Session = None
    get_settings.cache_clear()


async def run_statuses():
    async with db.session_factory()() as session:
        return (await session.scalars(select(db.RunRow.status))).all()


@pytest.mark.parametrize("fail", [False, True], ids=["success", "upstream-503"])
async def test_direct_reply_tracked_until_done(direct, fail):
    settings, started, reply = direct
    assert run_service.inflight_run_count() == 0
    caller = asyncio.create_task(_json_only_call(settings, "只返回 JSON"))
    await asyncio.wait_for(started.wait(), timeout=5)
    during = run_service.inflight_run_count()
    if fail:
        reply.set_exception(RuntimeError("503 Service Unavailable"))
    else:
        reply.set_result('{"ok":true}')
    response = await caller
    if fail:
        assert response.status_code == 503
    assert await run_statuses() == ["failed" if fail else "succeeded"]
    assert run_service.inflight_run_count() == 0
    assert during == 1


async def test_shutdown_drains_direct_reply_before_reconciliation(direct):
    settings, started, reply = direct
    caller = asyncio.create_task(_json_only_call(settings, "只返回 JSON"))
    await asyncio.wait_for(started.wait(), timeout=5)
    # Only release the model once drain yields to the event loop.
    asyncio.get_running_loop().call_soon(reply.set_result, '{"ok":true}')
    drain = await run_service.drain_inflight_runs(timeout_s=5, cancel_shutdown_tasks=True)
    async with db.session_factory()() as session:
        reconciled = await run_service.reconcile_orphaned_runs(session)
    await caller
    assert drain == {"waited": 1, "remaining": 0, "timed_out": 0}
    assert reconciled["failed"] == 0
    assert await run_statuses() == ["succeeded"]


async def test_kept_reply_stays_tracked_after_disconnect(direct, monkeypatch):
    settings, _, reply = direct
    monkeypatch.setattr(openai_compat, "_CLIENT_GONE_POLL_S", 0.01)
    envelope = '{"output":"json_only_no_files","asked":"填表"}'
    token = issue_test_token(school_id="school-a", membership_id="member-kept", settings=settings)
    gone = await chat_completions(
        ChatCompletionRequest(
            model="pico-fast", stream=False, messages=[ChatMessage(role="user", content=envelope)]
        ),
        authorization=f"Bearer {token}", x_conversation_id=None, x_workspace_id=None,
        x_pico_membership_id=None, x_pico_output="json_only_no_files",
        settings=settings, request=_GoneRequest(),
    )
    assert gone.status_code == 499
    (kept,) = openai_compat._KEPT
    after_disconnect = run_service.inflight_run_count()
    reply.set_result('{"items":[]}')
    await asyncio.wait_for(kept, timeout=5)
    assert await run_statuses() == ["succeeded"]
    assert run_service.inflight_run_count() == 0
    assert after_disconnect == 1


async def test_two_members_count_as_two_direct_replies(direct):
    settings, started, reply = direct
    envelope = '{"output":"json_only_no_files","asked":"填表"}'
    callers = []
    for member in ("member-a", "member-b"):
        started.clear()
        callers.append(asyncio.create_task(_json_only_call(settings, envelope, member=member)))
        await asyncio.wait_for(started.wait(), timeout=5)
    during = run_service.inflight_run_count()
    reply.set_result('{"items":[]}')
    await asyncio.gather(*callers)
    assert await run_statuses() == ["succeeded", "succeeded"]
    assert run_service.inflight_run_count() == 0
    assert during == 2
