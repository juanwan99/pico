"""#1604: failed replies keep their words and tell the teacher how to continue."""

from __future__ import annotations

import json

import pytest
from app import db, openai_compat
from app.auth import issue_test_token
from app.conversations_route import router as conversations_router
from app.settings import get_settings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pico_orchestrator import provider, runtime
from pico_orchestrator.run_types import RunResult
from pico_orchestrator.user_errors import FILE_IN_RESULTS, user_message_for_error
from sqlalchemy import select

HALF = "一、教学目标：理解光合作用。二、教学过"
CODE = "output.truncated"
REASON = "最后一条回复到了单次输出上限"


@pytest.fixture
async def sidebar_client(tmp_path, monkeypatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'sidebar.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("PICO_RUN_DETACH_ON_DISCONNECT", "false")
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    get_settings.cache_clear()
    await db.init_db()

    def unexpected_model_call(*_args, **_kwargs):
        pytest.fail("unexpected model call")

    monkeypatch.setattr(provider, "_llm_client", unexpected_model_call)
    monkeypatch.setattr(runtime, "run_agent_runtime", unexpected_model_call)
    app = FastAPI()
    app.include_router(openai_compat.router)
    app.include_router(conversations_router)
    token = issue_test_token(
        school_id="school-a", membership_id="teacher-a", entry="sidebar.propose"
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://pico",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client
    await db._engine.dispose()
    get_settings.cache_clear()


@pytest.mark.parametrize("streamed", [True, False])
@pytest.mark.parametrize("has_file", [False, True])
@pytest.mark.parametrize("code", [CODE, "true_pi.stream_closed", "timeout"])
async def test_failed_turn_appends_teacher_message(
    sidebar_client, monkeypatch, streamed, has_file, code
):
    async def fake_run(*, emit, run_id, **_kwargs):
        if has_file:
            async with db.session_factory()() as session:
                session.add(db.ArtifactRow(
                    id="saved", run_id=run_id,
                    task_id=await session.scalar(select(db.RunRow.task_id)),
                    kind="file", title="教案.md", inline="第一部分", byte_size=12,
                ))
                await session.commit()
        if streamed:
            await emit("message.stream", {"text": HALF})
        await emit("run.status", {"status": "failed", "code": code, "reason": REASON})
        return RunResult(status="failed", code=code, error=REASON, final_text=HALF)

    monkeypatch.setattr(runtime, "run_agent_runtime", fake_run)
    response = await sidebar_client.post("/v1/chat/completions", json={
        "model": "pico-fast", "stream": True,
        "messages": [{"role": "user", "content": "写一份长教案"}],
        "metadata": {"conversation_id": "cut-conversation"},
    })
    assert response.status_code == 200, response.text
    chunks = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    message = user_message_for_error(REASON, code=code, has_deliverable=has_file)
    prefix = "" if code == "timeout" else "【错误】"
    assert text == HALF + "\n\n" + prefix + message
    assert chunks[-1]["choices"][0]["finish_reason"] == (
        "length" if code == CODE else "stop"
    )
    assert (FILE_IN_RESULTS in text) is has_file
    async with db.session_factory()() as session:
        finals = list(await session.scalars(
            select(db.EventRow).where(db.EventRow.type == "message.final")
        ))
        assert [e.payload["text"] for e in finals] == ([HALF] if code == CODE else [])
        if has_file:
            assert (await session.get(db.ArtifactRow, "saved")).inline == "第一部分"


@pytest.mark.parametrize("status,code,text,expected", [
    ("succeeded", None, HALF, HALF),
    ("succeeded", "wall.stop", HALF, HALF),
    ("succeeded", "spend.stop", HALF, HALF),
    ("failed", "pi.empty_response", "", user_message_for_error(None, code="pi.empty_response")),
])
async def test_success_pauses_and_empty_failure_do_not_get_an_extra_message(
    sidebar_client, monkeypatch, status, code, text, expected
):
    async def fake_run(*, emit, **_kwargs):
        if text:
            await emit("message.stream", {"text": text})
        return RunResult(status=status, code=code, error=None, final_text=text)

    monkeypatch.setattr(runtime, "run_agent_runtime", fake_run)
    response = await sidebar_client.post("/v1/chat/completions", json={
        "model": "pico-fast", "stream": True,
        "messages": [{"role": "user", "content": "写一份长教案"}],
    })
    chunks = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == expected


@pytest.mark.parametrize("stream", [False, True])
async def test_reload_then_continue_sends_the_half_reply_back_to_the_model(
    sidebar_client, monkeypatch, stream
):
    captured_history = []

    async def fake_run(*, emit, history, **_kwargs):
        captured_history.append(history)
        if len(captured_history) == 1:
            await emit("message.stream", {"text": HALF})
            await emit("run.status", {"status": "failed", "code": CODE, "reason": REASON})
            return RunResult(status="failed", code=CODE, error=REASON, final_text=HALF)
        return RunResult(status="succeeded", final_text="接着写完了。")

    monkeypatch.setattr(runtime, "run_agent_runtime", fake_run)
    first = await sidebar_client.post("/v1/chat/completions", json={
        "model": "pico-fast", "stream": stream,
        "messages": [{"role": "user", "content": "写一份长教案"}],
        "metadata": {"conversation_id": "cut-conversation"},
    })
    assert first.status_code == (200 if stream else 502), first.text
    recent = (await sidebar_client.get("/v1/conversations/recent")).json()
    assert recent["conversation_id"] == "cut-conversation"
    assert [turn["reply"] for turn in recent["turns"]] == [HALF]
    messages = []
    for turn in recent["turns"]:
        messages += [{"role": "user", "content": turn["prompt"]},
                     {"role": "assistant", "content": turn["reply"]}]
    followup = await sidebar_client.post("/v1/chat/completions", json={
        "model": "pico-fast", "messages": messages + [{"role": "user", "content": "继续"}],
        "metadata": {"conversation_id": recent["conversation_id"]},
    })
    assert followup.status_code == 200, followup.text
    assert captured_history[-1] == messages


@pytest.mark.parametrize("source", ["sidebar", "mobile", None])
@pytest.mark.parametrize("status,code,text", [
    ("failed", CODE, HALF),
    ("failed", CODE, " \n\t"),
    ("failed", "true_pi.stream_closed", HALF),
    ("cancelled", CODE, HALF),
])
async def test_finalize_persists_only_nonempty_truncated_conversation_body(
    sidebar_client, source, status, code, text
):
    async with db.session_factory()() as session:
        session.add(db.TaskRow(
            id="t", school_id="school-a", membership_id="teacher-a",
            source=source, conversation_id="c",
        ))
        session.add(db.RunRow(id="r", task_id="t", status="running", prompt="原始问句"))
        await session.commit()
        await db.append_event(session, "r", "run.status", {"status": status, "code": code})
    await openai_compat._finalize_run(
        "r", status=status, error=REASON, final_text=text, display_prompt="老师问句",
    )
    # A second finalization must not duplicate or overwrite a terminal reply.
    await openai_compat._finalize_run("r", status=status, error=REASON, final_text="重复写入")
    async with db.session_factory()() as session:
        finals = list(await session.scalars(
            select(db.EventRow).where(db.EventRow.type == "message.final")
        ))
        # Chat completions only create sidebar tasks; mobile turns land via the task bridge.
        expected = source == "sidebar" and status == "failed" and code == CODE
        assert [e.payload for e in finals] == (
            [{"text": HALF, "prompt": "老师问句"}] if expected and text.strip() else []
        )
