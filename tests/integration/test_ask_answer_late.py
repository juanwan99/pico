"""#1606: deliver a choice after park has left, including across a restart."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from app import run_resume, run_service
from app.db import RunRow, append_event
from app.main import app
from httpx import ASGITransport, AsyncClient
from pico_orchestrator import ask_user
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi import steer
from pico_orchestrator.true_pi.client import (
    FakeTransport,
    RpcEvent,
    SubprocessTransport,
    TruePiClientError,
)
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from pico_orchestrator.true_pi.tool_server import ToolServer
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


async def post(rid, member="member-a", **body):
    headers = {"Authorization": "Bearer pico-dev", "X-Pico-Membership-Id": member}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(
            f"/v1/runs/{rid}/ask-answer", json={"answer": "A3", **body}, headers=headers
        )


def emitter(db, rid):
    async def emit(kind, payload):
        async with db() as session:
            return await append_event(session, rid, kind, payload)

    return emit


async def disconnected_ask(server, reader):
    args = {"question": QUESTION, "options": ["A4", "A3"]}
    body = json.dumps({"tool": "ask_user", "arguments": args}).encode()
    await server._tool(reader, None, {"authorization": f"Bearer {server.token}"}, body)
    assert server.invocations == [("ask_user", args, False)]


async def timeout(db, rid, *, plan=False):
    await ask_user.park(
        rid, QUESTION, ["A4", "A3"], emitter(db, rid), timeout=0, require_answer=plan
    )
    assert ask_user.pending(rid) is None


class Pi(FakeTransport):
    """Keep the first prompt open, or hold its ack until after agent_end."""

    def __init__(self, settled=False):
        super().__init__()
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
        if command["type"] == "prompt":
            await self._event_q.put(RpcEvent({"type": "agent_start"}))
        if command["type"] in ("prompt", "steer"):
            user = {"role": "user", "content": command["message"]}
            await self._event_q.put(RpcEvent({"type": "message_start", "message": user}))
        if command["type"] == "prompt":
            if self.ready.is_set() or self.settled:
                for event in DONE:
                    await self._event_q.put(RpcEvent(event))
                if self.settled:
                    await self.release.wait()
            else:
                self.ready.set()

    def messages(self, kind):
        return [c["message"] for c in self.sent if c["type"] == kind]

    async def finish(self):
        if self.settled:
            self.release.set()
        else:
            for event in DONE:
                await self._event_q.put(RpcEvent(event))


async def drive(db, rid, pi, prompt, conversation=None):
    async def cancelled():
        return False

    return await run_true_pi_agent(
        run_id=rid,
        prompt=prompt,
        principal=_principal(),
        conversation_id=conversation,
        emit=emitter(db, rid),
        is_cancelled=cancelled,
        transport=pi,
        caps=RunCaps(min_artifacts=0, max_seconds=5),
    )


@asynccontextmanager
async def running(db, rid, *, conversation="conv-1", settled=False, interrupt=False):
    pi = Pi(settled)
    task = asyncio.create_task(drive(db, rid, pi, "排版", conversation))
    try:
        await asyncio.wait_for(pi.ready.wait(), 3)
        yield pi
    finally:
        if interrupt:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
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


@pytest.mark.parametrize(
    "cut",
    [
        "timeout", "shutdown", "crash", "plan", "cancel", "queued", "seen",
        "disconnect", "injected", "unanswered", "repeated",
    ],
)
async def test_restart_resumes_with_last_question_from_events(db, monkeypatch, cut):
    _, rid = await _add_run(db, spec=_spec())
    emit = emitter(db, rid)
    if cut == "repeated":
        await timeout(db, rid)
    await ask_user.park(rid, "旧问题", ["甲", "乙"], emit, timeout=0)
    if cut in ("disconnect", "unanswered"):
        # The proxy closes first. The old API has not received SIGTERM yet.
        reader = asyncio.StreamReader()
        server = ToolServer(principal=_principal(), gateway=None, run_id=rid)

        async def disconnect(kind, payload):
            await emit(kind, payload)
            if kind == "ui.prompt.begin":
                reader.feed_eof()

        server.emit = disconnect
        await disconnected_ask(server, reader)
    elif cut in ("crash", "plan", "shutdown", "cancel"):
        # A kill leaves only the begin. Shutdown cancels the parked tool.
        async def before_cut(kind, payload):
            if kind == "ui.prompt.begin":
                await emit(kind, payload)
                ask_user.cancel(rid)
            elif cut in ("shutdown", "cancel"):
                await emit(kind, payload)

        with monkeypatch.context() as m, pytest.raises(asyncio.CancelledError):
            m.setattr(run_resume, "_shutting_down", cut == "shutdown")
            await ask_user.park(rid, QUESTION, ["A4", "A3"], before_cut, require_answer=cut == "plan")
    else:
        await timeout(db, rid)
        if cut == "injected":
            async with running(db, rid, interrupt=True) as first:
                wait = first.wait_response

                async def cut_before_receipt(kind, **kwargs):
                    ack = await wait(kind, **kwargs)
                    if kind == "steer":
                        async with asyncio.timeout(2):
                            while not await _events(db, rid, "run.steer"):
                                await asyncio.sleep(0.01)
                        raise asyncio.CancelledError
                    return ack

                monkeypatch.setattr(first, "wait_response", cut_before_receipt)
                with pytest.raises(asyncio.CancelledError):
                    await post(rid)
                assert (await _events(db, rid, "ui.prompt.end"))[-1]["pending"]
        if cut in ("queued", "seen"):
            async with running(db, rid, settled=cut == "queued", interrupt=cut == "queued"):
                assert (await post(rid)).status_code == 200
            assert len(await _events(db, rid, "run.steer")) == int(cut == "seen")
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
            caps=RunCaps(min_artifacts=0, max_seconds=5, outputs_since=kw["caps"].outputs_since),
            artifact_store=kw["artifact_store"],
            conversation_id=kw["conversation_id"],
        )

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", resume)
    monkeypatch.setattr(run_resume, "_wait_runner", _no_wait)
    assert await run_resume.resume_orphaned_runs() == 1
    try:
        await asyncio.wait_for(pi.ready.wait(), 3)
        if cut != "unanswered":
            response = await post(rid)
            if cut in ("queued", "seen", "plan", "cancel", "injected"):
                assert response.status_code == 409
                assert response.json()["detail"] == "这问已经答过了"
            else:
                assert response.status_code == 200 and response.json()["late"]
    finally:
        await pi.finish()
        await asyncio.gather(*list(run_service._inflight_run_tasks))
    if cut in ("queued", "seen", "injected"):
        assert not pi.messages("steer")
        received = (await _events(db, rid, "ui.prompt.end"))[-1]
        assert received["late"] and received["answer"] == "A3"
        assert "\n".join(pi.messages("prompt")).count(SAID) == int(cut == "queued")
        assert len(await _events(db, rid, "run.steer")) == 1
    elif cut == "unanswered":
        assert not pi.messages("steer")
    elif cut in ("plan", "cancel"):
        assert not pi.messages("steer")
        assert not (await _events(db, rid, "ui.prompt.end"))[-1].get("pending")
    else:
        assert pi.messages("steer") == [SAID]
        assert (await _events(db, rid, "ui.prompt.end"))[-2]["pending"]
    async with db() as session:
        run = await session.get(RunRow, rid)
        assert run.status == "succeeded"
    final = (await _events(db, rid, "message.delta"))[-1]["text"]
    assert "过程中问过你「旧问题」" in final
    assert final.count(f"过程中问过你「{QUESTION}」") == int(cut in ("unanswered", "repeated"))
    if cut == "repeated":
        assert final.index(QUESTION) < final.index("旧问题")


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


@pytest.mark.parametrize("errors", [0, 1, 2])
async def test_answer_during_delivery_check_checks_the_adjusted_result(db, monkeypatch, errors):
    _, rid = await _add_run(db, spec=None)
    await timeout(db, rid)
    turn = [{"type": "agent_start"}, {"type": "turn_start"}, *DONE]
    injected = {"type": "message_start", "message": {"role": "user", "content": SAID}}
    pi = FakeTransport(scripted=turn, scripted_after_prompt=[[*turn[:2], injected, *DONE], turn])
    checked = []

    async def check(*args, **kwargs):
        checked.append([c["message"] for c in pi.sent if c["type"] == "prompt"][-1])
        if len(checked) == 1:
            assert (await post(rid)).status_code == 200
        elif len(checked) <= 1 + errors:
            return ["排版.docx 缺少内容"]
        return []

    monkeypatch.setattr("pico_orchestrator.true_pi.runtime._self_check_now", check)
    result = await drive(db, rid, pi, "生成 排版.docx")
    assert result.status == ("failed" if errors == 2 else "succeeded"), result.error
    assert checked[1] == SAID
    assert len(checked) == 2 + min(errors, 1)
    assert len(await _events(db, rid, "run.resume")) == min(errors, 1)
    [receipt] = await _events(db, rid, "run.steer")
    assert receipt["late"] is True


async def test_old_tab_cannot_answer_new_question(db):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid):
        await timeout(db, rid)
        async with db() as session:
            events = await run_service.list_events(session, rid)
            old = next(e.id for e in events if e.type == "ui.prompt.begin")
        assert (await post(rid, event_id=old)).status_code == 200

        async def emit(kind, payload):
            row = await emitter(db, rid)(kind, payload)
            if kind == "ui.prompt.begin":
                stale = await post(rid, event_id=old)
                assert stale.status_code == 409 and stale.json()["detail"] == "这问已经答过了"
                assert (await post(rid, event_id=row.id, answer="横版")).status_code == 200

        result = await ask_user.park(rid, "方向？", ["横版", "竖版"], emit, timeout=1)
        assert result["answer"] == "横版"


async def test_only_answer_sets_delivery_requirements(db, monkeypatch):
    _, rid = await _add_run(db, spec=None)
    question = "要导出 通知.docx 还是 通知.pdf？"

    async def check(*args, **kwargs):
        assert kwargs["required_outputs"] == ["通知.pdf"]
        return []

    monkeypatch.setattr("pico_orchestrator.true_pi.runtime._self_check_now", check)
    async with running(db, rid) as pi:
        await ask_user.park(rid, question, ["通知.docx", "通知.pdf"], emitter(db, rid), timeout=0)
        assert (await post(rid, answer="通知.pdf")).status_code == 200
        assert question in pi.messages("steer")[0]
    [event] = await _events(db, rid, "run.steer")
    assert event["required_outputs"] == ["通知.pdf"]


async def test_lost_ack_after_injection_closes_once(db, monkeypatch):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        await timeout(db, rid)

        async def refuse(command):
            assert command["type"] == "steer"
            raise TruePiClientError("steer rejected")

        with monkeypatch.context() as m:
            m.setattr(pi, "send", refuse)
            with pytest.raises(TruePiClientError, match="steer rejected"):
                await post(rid)

        wait = pi.wait_response

        async def lose_ack(kind, **kwargs):
            ack = await wait(kind, **kwargs)
            if kind == "steer":
                async with asyncio.timeout(2):
                    while not await _events(db, rid, "run.steer"):
                        await asyncio.sleep(0.01)
                return await wait(kind, timeout=0)
            return ack

        monkeypatch.setattr(pi, "wait_response", lose_ack)
        assert (await post(rid)).status_code == 200
        assert (await post(rid)).status_code == 409
    assert pi.messages("steer") == [SAID]
    assert len(pi.messages("prompt")) == 1


@pytest.mark.parametrize("injected", [True, False])
async def test_ack_lost_before_long_tool_finishes(db, monkeypatch, injected):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        await timeout(db, rid)
        wait = pi.wait_response

        async def lose_ack(kind, **kwargs):
            ack = await wait(kind, **kwargs)
            if kind == "steer":
                return await wait(kind, timeout=0)
            return ack

        # Hold message_start until after the retry from another tab.
        with monkeypatch.context() as m:
            m.setattr(pi, "send", FakeTransport.send.__get__(pi))
            m.setattr(pi, "wait_response", lose_ack)
            assert (await post(rid)).status_code == 200
            assert (await post(rid)).status_code == 409
        if injected:
            user = {"type": "message_start", "message": {"role": "user", "content": SAID}}
            await pi._event_q.put(RpcEvent(user))
    assert pi.messages("steer") == [SAID]
    assert pi.messages("prompt")[1:] == ([] if injected else [SAID])
    [receipt] = await _events(db, rid, "run.steer")
    assert receipt["text"] == SAID


@pytest.mark.parametrize("stop,code", [("length", "output.truncated"), ("error", "model.usage_limit")])
async def test_failed_adjustment_does_not_repair_stale_facts(db, monkeypatch, stop, code):
    _, rid = await _add_run(db, spec=None)
    await timeout(db, rid)
    turn = [{"type": "agent_start"}, {"type": "turn_start"}, *DONE]
    msg = {"role": "assistant", "stopReason": stop, "content": "部分", "errorMessage": "quota"}
    adjustment = [
        *turn[:2],
        {"type": "message_start", "message": {"role": "user", "content": SAID}},
        {"type": "message_end", "message": msg},
        {"type": "turn_end", "message": msg},
        {"type": "agent_end", "willRetry": False, "messages": [msg]},
        {"type": "agent_settled"},
    ]
    pi = FakeTransport(scripted=turn, scripted_after_prompt=[adjustment, turn])

    async def check(*args, **kwargs):
        assert (await post(rid)).status_code == 200
        return ["调整前缺文件"]

    monkeypatch.setattr("pico_orchestrator.true_pi.runtime._self_check_now", check)
    result = await drive(db, rid, pi, "生成 排版.docx")
    assert not await _events(db, rid, "run.resume")
    assert result.status == "failed" and result.code == code
    assert len([c for c in pi.sent if c["type"] == "prompt"]) == 2


async def test_timeout_during_event_id_lookup(db, monkeypatch):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        lookup = asyncio.Event()
        begin = asyncio.get_running_loop().create_future()
        read = run_service.list_events

        async def emit(kind, payload):
            row = await emitter(db, rid)(kind, payload)
            if kind == "ui.prompt.begin":
                begin.set_result(row.id)
                await lookup.wait()

        async def crossing(*args, **kwargs):
            events = await read(*args, **kwargs)
            if not lookup.is_set():
                lookup.set()
                while ask_user.pending(rid):
                    await asyncio.sleep(0)
            return events

        monkeypatch.setattr(run_service, "list_events", crossing)
        async with asyncio.timeout(3):
            task = asyncio.create_task(ask_user.park(rid, QUESTION, ["A4", "A3"], emit, timeout=0))
            response = await post(rid, event_id=await begin)
            assert (await task)["pending"]
            assert response.status_code == 200 and response.json()["late"]
            assert (await post(rid, event_id=await begin)).status_code == 409
        assert pi.messages("steer") == [SAID]


async def test_explicit_steer_rejection_allows_retry(db, monkeypatch):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        await timeout(db, rid)
        with monkeypatch.context() as m:
            m.setattr(pi, "send", FakeTransport.send.__get__(pi))
            wait = pi.wait_response

            async def reject(kind, **kwargs):
                ack = await wait(kind, **kwargs)
                return {**ack, "success": False} if kind == "steer" else ack

            m.setattr(pi, "wait_response", reject)
            with pytest.raises(TruePiClientError, match="steer rejected"):
                await post(rid)
        assert (await post(rid)).status_code == 200
    assert len(await _events(db, rid, "run.steer")) == 1
    assert len(pi.messages("prompt")) == 1


@pytest.mark.parametrize("timer_first", [True, False])
async def test_answer_and_timeout_ready_together(db, monkeypatch, timer_first):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        loop = asyncio.get_running_loop()
        begin = loop.create_future()
        lookup = asyncio.Event()
        ready = asyncio.Event()
        read = run_service.list_events
        call_at = loop.call_at

        def schedule(when, callback, *args, **kwargs):
            if asyncio.current_task() is not task:
                return call_at(when, callback, *args, **kwargs)
            # Finish the query and fire the park timer in the same loop turn.
            if not timer_first:
                ready.set()
            handle = loop.call_soon(callback, *args, **kwargs)
            if timer_first:
                ready.set()
            return handle

        async def emit(kind, payload):
            row = await emitter(db, rid)(kind, payload)
            if kind == "ui.prompt.begin":
                begin.set_result(row.id)
                await lookup.wait()
                monkeypatch.setattr(loop, "call_at", schedule)

        async def crossing(*args, **kwargs):
            events = await read(*args, **kwargs)
            lookup.set()
            await ready.wait()
            return events

        monkeypatch.setattr(run_service, "list_events", crossing)
        async with asyncio.timeout(3):
            task = asyncio.create_task(ask_user.park(rid, QUESTION, ["A4", "A3"], emit))
            response = await post(rid, event_id=await begin)
            result = await task
        assert response.status_code == 200, response.text
        assert result == {"ok": True, "answer": "A3", "question": QUESTION}
        [end] = await _events(db, rid, "ui.prompt.end")
        assert end["answer"] == "A3"
        assert not pi.messages("steer")


@pytest.mark.parametrize("cut", ["waiting", "writing_end"])
async def test_tool_disconnect_keeps_question_answerable_without_restart(db, monkeypatch, cut):
    _, rid = await _add_run(db, spec=None)
    async with running(db, rid) as pi:
        reader = asyncio.StreamReader()

        if cut == "writing_end":
            from functools import partial

            monkeypatch.setattr(ask_user, "park", partial(ask_user.park, timeout=0))

        async def emit(kind, payload):
            if cut == "writing_end" and kind == "ui.prompt.end":
                reader.feed_eof()
            await emitter(db, rid)(kind, payload)
            if cut == "waiting" and kind == "ui.prompt.begin":
                reader.feed_eof()

        server = ToolServer(principal=_principal(), gateway=None, run_id=rid, emit=emit)
        await disconnected_ask(server, reader)
        assert ask_user.pending(rid) is None
        [end] = await _events(db, rid, "ui.prompt.end")
        assert end["pending"] and not end["waiting"]
        assert server.unanswered_asks == [QUESTION]
        response = await post(rid)
        assert response.status_code == 200 and response.json()["late"]
        assert pi.messages("steer") == [SAID]


@pytest.mark.parametrize("other_waiter", [False, True])
async def test_pi_exits_before_steer_injection(db, tmp_path, other_waiter):
    _, rid = await _add_run(db, spec=None)
    await timeout(db, rid)
    peer = SubprocessTransport(session_dir=tmp_path, tool_url="", tool_token="", run_id=rid)

    class ExitingPi(Pi):
        async def send(self, command):
            if command["type"] == "steer":
                self.sent.append(command)
                await self._event_q.put(None)
                await peer._resp_q.put({"type": "response", "command": "", "_eof": True})
            else:
                await super().send(command)

        async def wait_response(self, kind, **kwargs):
            if kind == "steer":
                if other_waiter:
                    # The limit reminder also waits for a steer ack on this transport.
                    with pytest.raises(TruePiClientError, match="process ended"):
                        await peer.wait_response("steer", req_id="limit")
                return await peer.wait_response(kind, req_id=kwargs["req_id"], timeout=1)
            return await super().wait_response(kind, **kwargs)

    pi = ExitingPi()
    task = asyncio.create_task(drive(db, rid, pi, "排版"))
    await asyncio.wait_for(pi.ready.wait(), 3)
    try:
        with pytest.raises(TruePiClientError, match="process ended before response steer"):
            await post(rid)
    finally:
        result = await asyncio.wait_for(task, 5)
    assert result.code == "true_pi.stream_closed"
    assert not await _events(db, rid, "run.steer")
    [end] = await _events(db, rid, "ui.prompt.end")
    assert end["pending"]
