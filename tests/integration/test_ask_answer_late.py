"""#1606: deliver a choice after park has left, including across a restart."""

import asyncio
from contextlib import asynccontextmanager

import pytest
from app import run_resume, run_service
from app.db import RunRow, append_event
from app.main import app
from httpx import ASGITransport, AsyncClient
from pico_orchestrator import ask_user
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi import steer
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from test_restart_resume import _add_run, _events, _no_wait, _principal, _spec
from test_restart_resume import db as resume_db

db = resume_db
QUESTION = "用 A4 还是 A3 排版？"
SAID = (
    f"老师回答了你前面的问题「{QUESTION}」：A3。"
    "按老师的答案调整，已经按自己判断做了的部分改成老师要的。"
)
DONE = [
    {"type": "message_end", "message": {"role": "assistant", "content": "按 A3 排好了。"}},
    {"type": "agent_end", "willRetry": False},
]


async def post(rid, member="member-a"):
    headers = {"Authorization": "Bearer pico-dev", "X-Pico-Membership-Id": member}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            f"/v1/runs/{rid}/ask-answer", json={"answer": "A3"}, headers=headers
        )


def emitter(db, rid):
    async def emit(kind, payload):
        async with db() as session:
            await append_event(session, rid, kind, payload)

    return emit


async def timeout(db, rid, *, plan=False):
    await ask_user.park(
        rid, QUESTION, ["A4", "A3"], emitter(db, rid), timeout=0, require_answer=plan
    )
    assert ask_user.pending(rid) is None


class Pi(FakeTransport):
    """Keep the first prompt open, or hold its ack until after agent_end."""

    def __init__(self, settled=False):
        super().__init__(scripted_after_prompt=[[{"type": "agent_start"}, *DONE]])
        self.settled = settled
        self.ready = asyncio.Event()
        self.release = asyncio.Event()

    async def events(self):
        if self.settled:
            asyncio.current_task().add_done_callback(lambda _: self.ready.set())
        async for event in super().events():
            yield event

    async def send(self, command):
        await super().send(command)
        if command["type"] == "prompt" and not self.ready.is_set():
            await self._event_q.put(RpcEvent({"type": "agent_start"}))
            if self.settled:
                for event in DONE:
                    await self._event_q.put(RpcEvent(event))
                await self.release.wait()
            else:
                self.ready.set()
        if command["type"] == "steer":
            await self._event_q.put(
                RpcEvent(
                    {
                        "type": "message_start",
                        "message": {"role": "user", "content": command["message"]},
                    }
                )
            )

    def messages(self, kind):
        return [c["message"] for c in self.sent if c["type"] == kind]

    async def finish(self):
        if self.settled:
            self.release.set()
        else:
            for event in DONE:
                await self._event_q.put(RpcEvent(event))


@asynccontextmanager
async def running(db, rid, *, conversation="conv-1", settled=False):
    pi = Pi(settled)

    async def cancelled():
        return False

    task = asyncio.create_task(
        run_true_pi_agent(
            run_id=rid,
            prompt="排版",
            principal=_principal(),
            conversation_id=conversation,
            emit=emitter(db, rid),
            is_cancelled=cancelled,
            transport=pi,
            caps=RunCaps(min_artifacts=0, max_seconds=5),
        )
    )
    try:
        await asyncio.wait_for(pi.ready.wait(), 3)
        yield pi
    finally:
        await pi.finish()
        result = await asyncio.wait_for(task, 5)
        assert result.status == "succeeded", result.error


@pytest.mark.parametrize("conversation", ["conv-1", None])
async def test_late_answer_once_across_tabs(db, conversation):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid, conversation=conversation) as pi:
        await timeout(db, rid)
        if conversation is None:
            assert not any(t.client.transport is pi for t in steer._LIVE.values())
            assert not await steer.steer(None, "普通插话")
        assert (await post(rid, "member-b")).status_code == 404
        assert (await post(rid, "school-b:member-a")).status_code == 404
        replies = await asyncio.gather(post(rid), post(rid))
        ok, duplicate = sorted(replies, key=lambda r: r.status_code)
        assert ok.status_code == 200 and ok.json()["late"] is True
        assert duplicate.status_code == 409 and duplicate.json()["detail"] == "这问已经答过了"
        assert pi.messages("steer") == [SAID]
    assert len(pi.messages("prompt")) == 1
    assert [p["text"] for p in await _events(db, rid, "run.steer")] == [SAID]
    _, received = await _events(db, rid, "ui.prompt.end")
    assert received["late"] is True and received["answer"] == "A3"
    assert received["text"] == "已收到回答，正在按你的选择调整"


async def test_after_agent_end_next_prompt(db):
    _, rid = await _add_run(db, spec=None)
    await timeout(db, rid)
    async with running(db, rid, settled=True) as pi:
        assert (await post(rid)).status_code == 200
    assert pi.messages("steer") == []
    assert pi.messages("prompt")[1:] == [SAID]
    [event] = await _events(db, rid, "run.steer")
    assert event["late"] is True and event["text"] == SAID


async def test_restart_resumes_with_last_question_from_events(db, monkeypatch):
    _, rid = await _add_run(db, spec=_spec())
    emit = emitter(db, rid)
    await ask_user.park(rid, "旧问题", ["甲", "乙"], emit, timeout=0)
    await timeout(db, rid)
    await emit("ui.prompt.begin", {"text": "在等你选"})
    await run_resume.keep_for_resume(rid)
    pi = Pi()

    async def resume(**kw):
        assert kw["run_id"] == rid and kw["prompt"].startswith(run_resume.RESTART_PROMPT)
        return await run_true_pi_agent(
            run_id=rid,
            prompt=kw["prompt"],
            principal=kw["principal"],
            emit=kw["emit"],
            is_cancelled=kw["is_cancelled"],
            transport=pi,
            caps=RunCaps(min_artifacts=0, max_seconds=5),
            conversation_id=kw["conversation_id"],
        )

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", resume)
    monkeypatch.setattr(run_resume, "_wait_runner", _no_wait)
    assert await run_resume.resume_orphaned_runs() == 1
    try:
        await asyncio.wait_for(pi.ready.wait(), 3)
        assert (await post(rid)).status_code == 200
    finally:
        await pi.finish()
        await asyncio.gather(*list(run_service._inflight_run_tasks))
    assert pi.messages("steer") == [SAID]
    async with db() as session:
        assert (await session.get(RunRow, rid)).status == "succeeded"


@pytest.mark.parametrize("status", ["succeeded", "cancelled", "failed"])
async def test_terminal(db, status):
    _, rid = await _add_run(db, spec=None)
    await timeout(db, rid)
    async with db() as session:
        (await session.get(RunRow, rid)).status = status
        await session.commit()
    response = await post(rid)
    assert response.status_code == 409
    assert response.json()["detail"] == "任务已结束，请在对话里直接说"


async def test_no_question_then_regular_answer_and_plan_timeout(db):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        empty = await post(rid)
        assert empty.status_code == 409 and empty.json()["detail"] == "no pending question"

        async def emit(kind, payload):
            await emitter(db, rid)(kind, payload)
            if kind == "ui.prompt.begin":
                response = await post(rid)
                assert response.status_code == 200
                assert response.json() == {"ok": True, "run_id": rid}

        result = await ask_user.park(rid, QUESTION, ["A4", "A3"], emit)
        assert result["answer"] == "A3"
        for plan in (False, True):
            if plan:
                await timeout(db, rid, plan=True)
            closed = await post(rid)
            assert closed.status_code == 409 and closed.json()["detail"] == "这问已经答过了"
        assert pi.messages("steer") == []


async def test_answer_during_delivery_check_checks_the_adjusted_result(db, monkeypatch):
    _, rid = await _add_run(db, spec=None)
    await timeout(db, rid)
    turn = [{"type": "agent_start"}, *DONE]
    pi = FakeTransport(scripted=turn, scripted_after_prompt=[turn])
    checked = []

    async def check(*args, **kwargs):
        checked.append([c["message"] for c in pi.sent if c["type"] == "prompt"][-1])
        if len(checked) == 1:
            assert (await post(rid)).status_code == 200
        return []

    async def cancelled():
        return False

    monkeypatch.setattr("pico_orchestrator.true_pi.runtime._self_check_now", check)
    result = await run_true_pi_agent(
        run_id=rid,
        prompt="生成 排版.docx",
        principal=_principal(),
        emit=emitter(db, rid),
        is_cancelled=cancelled,
        transport=pi,
        caps=RunCaps(min_artifacts=0, max_seconds=5),
    )
    assert result.status == "succeeded", result.error
    assert checked[1:] == [SAID]
