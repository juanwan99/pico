"""#1605 deliberately replaces #846's tool-ask timeout failure, not plan approval."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from pico_orchestrator import ask_user
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi import runtime
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent, SubprocessTransport
from pico_orchestrator.true_pi.events import EventMapState
from pico_orchestrator.true_pi.tool_server import ToolServer
from pico_orchestrator.workbench_progress import sidebar_progress_delta
from test_openai_compat_rail_trial import rail_client as api_client_fixture
from test_true_pi_spend_cap import _post_tool

api_client = api_client_fixture

QUESTION = "用 A4 还是 A3 排版？"
NOTE = (
    "老师 3 分钟内没有回答。按最稳妥、事后最容易改的做法继续，不要再问同一个问题；"
    "交付说明里写明这一处是你自己定的、按什么定的。"
    "老师稍后如果回答，会作为一条插话送到你这里，到时按老师的答案调整。"
)


def notice(question):
    return f"过程中问过你「{question}」，没等到你选，这一处是 AI 自己定的；要改直接说。"


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """Real park + callback HTTP + runtime; replace only the upstream Pi process."""
    servers, transports = {}, {}
    park = ask_user.park

    async def short_park(*args, **kwargs):
        return await park(*args, **{**kwargs, "timeout": 0.03})

    monkeypatch.setattr(ask_user, "park", short_park)
    monkeypatch.setenv("PICO_TRUE_PI_SESSION_ROOT", str(tmp_path))
    monkeypatch.setattr(runtime, "box_mode_for", lambda *a, **kw: False)
    monkeypatch.setattr(
        runtime,
        "resolve_provider",
        lambda: SimpleNamespace(
            name="personal", base_url="https://unused.example/v1", api_key="fake", model="fake"
        ),
    )

    def server(**kwargs):
        obj = ToolServer(**kwargs)
        servers[obj.run_id] = obj
        return obj

    monkeypatch.setattr(runtime, "ToolServer", server)

    class Pi(FakeTransport):
        def __init__(self, **kwargs):
            super().__init__(assistant_text="排版已完成。")
            self.run_id = kwargs["run_id"]
            self.replies = []
            self.worker = None
            transports[self.run_id] = self

        def prepare_agent_home(self):
            return tmp_path

        async def send(self, command):
            await super().send(command)
            if command["type"] == "steer":
                await self._event_q.put(
                    RpcEvent(
                        {
                            "type": "message_start",
                            "message": {
                                "role": "user",
                                "content": command["message"],
                            },
                        }
                    )
                )
            if command["type"] == "prompt":
                self.worker = asyncio.create_task(self.work())

        async def work(self):
            async def event(raw):
                await self._event_q.put(RpcEvent(raw))

            await event({"type": "agent_start"})
            srv = servers[self.run_id]
            for i, question in enumerate(self.questions):
                args = {"question": question, "options": self.options}
                await event(
                    {
                        "type": "tool_execution_start",
                        "toolName": "ask_user",
                        "toolCallId": str(i),
                        "args": args,
                    }
                )
                # Use the shared loopback POST so client initialization cannot consume
                # the fake Pi turn's wall budget before the question reaches the server.
                status, body = await asyncio.wait_for(
                    _post_tool(srv.port, srv.token, "", tool="ask_user", args=args), timeout=5
                )
                self.replies.append((status, body))
                await event(
                    {
                        "type": "tool_execution_end",
                        "toolName": "ask_user",
                        "toolCallId": str(i),
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        body.get("result", body),
                                        ensure_ascii=False,
                                    ),
                                }
                            ],
                            "details": body.get("result", body),
                        },
                        "isError": status != 200,
                    }
                )
            if self.stop_after_ask:
                self.stopped = True
            if self.stream:
                await event({"type": "text_delta", "delta": self.assistant_text})
            await event(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": self.assistant_text,
                    },
                }
            )
            await event({"type": "agent_end", "willRetry": False})

    async def run(
        run_id="timeout",
        questions=None,
        *,
        answer=False,
        stop=False,
        options=None,
        stream=False,
    ):
        events = []

        async def emit(kind, payload):
            events.append((kind, payload))
            if kind == "ui.prompt.begin" and answer:
                assert ask_user.answer(run_id, "A3")

        async def cancelled():
            return run_id in transports and transports[run_id].stopped

        # Configure each process when runtime constructs it, independently for concurrent runs.
        def configured(**kwargs):
            pi = Pi(**kwargs)
            pi.questions = questions or [QUESTION]
            pi.options = ["A4", "A3"] if options is None else options
            pi.stop_after_ask, pi.stopped = stop, False
            pi.stream = stream
            return pi

        # runtime may construct concurrent processes; select settings by run id.
        configs[run_id] = configured
        result = await runtime._run_true_pi_once(
            prompt="排版",
            principal=SimpleNamespace(
                school_id="school-a", membership_id=run_id, scopes=["ai:run"]
            ),
            emit=emit,
            is_cancelled=cancelled,
            run_id=run_id,
            caps=RunCaps(min_artifacts=0, max_seconds=5),
        )
        pi = transports[run_id]
        if pi.worker is not None:
            await pi.worker
        return result, events, servers[run_id], pi

    configs = {}
    monkeypatch.setattr(runtime, "SubprocessTransport", lambda **kw: configs[kw["run_id"]](**kw))
    return run


@pytest.mark.parametrize("stream", [False, True])
async def test_timeout_continues_through_pi_and_appends_host_notice(harness, stream):
    result, events, server, pi = await harness(stream=stream)
    assert not [p for k, p in events if k == "run.stop_evidence"]
    assert result.status == "succeeded"
    assert pi.replies[0][0] == 200, pi.replies[0][1]
    assert pi.replies[0][1]["result"] == {
        "answered": False,
        "pending": True,
        "question": QUESTION,
        "note": NOTE,
    }
    assert server.unanswered_asks == [QUESTION]
    assert result.final_text == "排版已完成。\n\n" + notice(QUESTION)
    assert wire_text(events) == result.final_text
    assert ask_user.pending(pi.run_id) is None
    assert [p["text"] for k, p in events if k == "message.delta"] == [result.final_text]
    [end] = [p for k, p in events if k == "ui.prompt.end"]
    assert end["text"] == "先按自己的判断往下做了，仍可回答"
    assert end["pending"] is True
    row = next(p for k, p in events if k == "tool.result")
    assert sidebar_progress_delta("tool.result", row) == "没等到回答，先往下做了"
    assert not any(p.get("code") == "ask.timeout" for _, p in events)


async def test_answered_run_has_no_notice(harness):
    result, _, server, pi = await harness(answer=True)
    assert result.status == "succeeded"
    assert pi.replies[0][1]["result"]["answer"] == "A3"
    assert server.unanswered_asks == []
    assert result.final_text == "排版已完成。"


async def test_two_unanswered_questions_are_both_disclosed(harness):
    questions = [QUESTION, "横版还是竖版？"]
    result, _, server, _ = await harness(questions=questions)
    assert result.status == "succeeded"
    assert server.unanswered_asks == questions
    assert result.final_text.endswith("\n".join(map(notice, questions)))


async def test_repeated_question_uses_existing_same_step_rule(harness):
    result, events, _, _ = await harness(questions=[QUESTION] * 4)
    assert result.status == "failed"
    assert result.code == runtime.SAME_STEP_CODE
    assert any(k == "run.same_step_warn" for k, _ in events)


async def test_stop_after_timeout_is_cancelled_without_notice(harness):
    result, _, _, _ = await harness(stop=True)
    assert result.status == "cancelled"
    assert "AI 自己定的" not in result.final_text


async def test_invalid_options_are_errors_not_unanswered(harness):
    result, _, server, pi = await harness(options=["A4"])
    assert pi.replies[0][1]["result"] == {
        "ok": False,
        "error": "need at least two options",
    }
    assert server.unanswered_asks == []
    assert "AI 自己定的" not in result.final_text


async def test_parallel_runs_keep_their_own_unanswered_questions(harness):
    timed, answered = await asyncio.gather(harness("no-answer"), harness("answered", answer=True))
    assert timed[0].status == answered[0].status == "succeeded"
    assert timed[0].final_text.endswith(notice(QUESTION))
    assert answered[0].final_text == "排版已完成。"
    assert timed[2].unanswered_asks == [QUESTION]
    assert answered[2].unanswered_asks == []


@pytest.mark.parametrize("status", ["failed", "succeeded", "cancelled"])
def test_result_notices_cover_failure_pause_and_stop_and_are_redacted(status):
    questions = [f"第{i}处 school-a 的偏好？" for i in range(4)]
    state = EventMapState(final_parts=["已经做了一部分。"])
    result = runtime._result(
        status,
        state,
        unanswered_asks=questions,
        principal=SimpleNamespace(school_id="school-a", membership_id="member-a"),
    )
    if status == "cancelled":
        assert result.final_text == "已经做了一部分。"
    else:
        assert result.final_text.count("AI 自己定的") == 3
        assert "第3处" not in result.final_text
        assert "school-a" not in result.final_text
        assert "[学校标识]" in result.final_text


def test_empty_result_does_not_become_a_delivery_notice():
    result = runtime._result("failed", EventMapState(), unanswered_asks=[QUESTION])
    assert result.final_text == ""


async def test_followup_run_starts_without_the_finished_runs_unanswered_questions(harness):
    first, _, _, _ = await harness("followup")
    second, _, server, _ = await harness("followup", answer=True)
    assert first.final_text.endswith(notice(QUESTION))
    assert second.final_text == "排版已完成。"
    assert server.unanswered_asks == []


@pytest.mark.parametrize("finish", ["failed", "wall", "spend"])
@pytest.mark.parametrize("streamed", [False, True])
async def test_early_finish_helpers_include_unanswered_notice(finish, streamed):
    prefix = "已完成部分排版。"
    events = [("message.stream", {"text": prefix})] if streamed else []

    async def emit(kind, payload):
        events.append((kind, payload))

    state = EventMapState(final_parts=[prefix], text_streamed=streamed)
    common = {"state": state, "principal": None, "tag": {}, "unanswered_asks": [QUESTION]}
    if finish == "failed":
        result = await runtime._failed(emit, code="tool.write_failed", reason="写入失败", **common)
        assert result.status == "failed"
    elif finish == "wall":
        result = await runtime._wall_stop(emit, caps=RunCaps(max_seconds=1), **common)
        assert result.status == "succeeded"
    else:
        result = await runtime._spend_stop(emit, total_tokens=10, cap=10, **common)
        assert result.status == "succeeded"
    assert result.final_text.endswith(notice(QUESTION))
    if finish != "failed":
        assert wire_text(events) == (prefix if streamed else "") + result.final_text
    elif streamed:
        assert wire_text(events) == result.final_text
    else:
        # No prior delta: openai_compat sends the complete final_text at done.
        assert wire_text(events) == ""


def wire_text(events):
    """The content openai_compat forwards before done; ledger_only is hidden."""
    return "".join(
        payload["text"]
        for kind, payload in events
        if kind == "message.stream" or kind == "message.delta" and not payload.get("ledger_only")
    )


async def test_streamed_delivery_emits_notice_once_redacted_and_capped(harness):
    questions = [f"第{i}处 school-a / stream-run 的偏好？" for i in range(4)]
    result, events, _, _ = await harness("stream-run", questions, stream=True)
    assert result.status == "succeeded"
    visible = wire_text(events)
    assert visible == result.final_text
    assert visible.startswith("排版已完成。\n\n")
    assert visible.count("排版已完成。") == 1
    assert visible.count("AI 自己定的") == 3
    assert "school-a" not in visible and "stream-run" not in visible
    assert "[学校标识]" in visible and "[成员标识]" in visible
    assert "第3处" not in visible
    ledger = [p for k, p in events if k == "message.delta"]
    assert ledger == [{"text": result.final_text, "runtime": "pi-true", "ledger_only": True}]


@pytest.mark.parametrize("answer,stop", [(True, False), (False, True)])
async def test_streamed_answer_or_stop_has_no_host_notice(harness, answer, stop):
    result, events, _, _ = await harness(answer=answer, stop=stop, stream=True)
    assert result.status == ("cancelled" if stop else "succeeded")
    assert "AI 自己定的" not in wire_text(events)


async def test_streamed_empty_failure_does_not_emit_a_notice():
    events = []

    async def emit(kind, payload):
        events.append((kind, payload))

    result = await runtime._failed(
        emit,
        code="pi.empty_response",
        reason="空正文",
        state=EventMapState(text_streamed=True),
        unanswered_asks=[QUESTION],
    )
    assert result.final_text == ""
    assert wire_text(events) == ""


@pytest.mark.parametrize("finish", ["succeeded", "failed", "wall", "spend"])
async def test_notice_reaches_openai_sse_content(api_client, harness, monkeypatch, finish):
    from pico_orchestrator import runtime as agent_runtime

    question = "school-a / rail-test 的排版偏好？"

    async def run(*, emit, **kwargs):
        if finish == "succeeded":
            result, events, _, _ = await harness("rail-test", [question], stream=True)
            for kind, payload in events:
                await emit(kind, payload)
            return result
        prefix = "部分正文。"
        await emit("message.stream", {"text": prefix})
        common = {
            "state": EventMapState(final_parts=[prefix], text_streamed=True),
            "principal": kwargs["principal"],
            "tag": {},
            "unanswered_asks": [question],
        }
        if finish == "failed":
            return await runtime._failed(
                emit, code="tool.write_failed", reason="写入失败", **common
            )
        if finish == "wall":
            return await runtime._wall_stop(emit, caps=RunCaps(max_seconds=1), **common)
        return await runtime._spend_stop(emit, total_tokens=10, cap=10, **common)

    monkeypatch.setattr(agent_runtime, "run_agent_runtime", run)
    response = await api_client.post(
        "/v1/chat/completions",
        json={
            "model": "pico-fast",
            "stream": True,
            "messages": [{"role": "user", "content": "排版"}],
        },
    )
    assert response.status_code == 200, response.text
    packets = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    content = "".join(p["choices"][0]["delta"].get("content", "") for p in packets)
    assert content.count("AI 自己定的") == 1
    assert "school-a" not in content and "rail-test" not in content
    assert notice("[学校标识] / [成员标识] 的排版偏好？") in content
    assert content.count("排版已完成。" if finish == "succeeded" else "部分正文。") == 1


async def test_real_plan_park_still_times_out_without_execute(harness):
    events = []

    class PlanPi(FakeTransport):
        plan_ask_timed_out = False
        plan_flag = True

        async def send(self, command):
            await super().send(command)
            if command["type"] == "prompt":
                await SubprocessTransport._reply_extension_ui(
                    self,
                    {
                        "method": "select",
                        "id": 1,
                        "options": ["Execute the plan", "Stay in plan mode"],
                    },
                )
                await self._event_q.put(RpcEvent({"type": "agent_end", "willRetry": False}))

    pi = PlanPi()
    pi.plan_hitl, pi.run_id = True, "plan"

    async def emit(kind, payload):
        events.append((kind, payload))

    async def cancelled():
        return False

    result = await runtime.run_true_pi_agent(
        prompt="先看计划",
        principal=SimpleNamespace(school_id="school-a", membership_id="member-a"),
        emit=emit,
        is_cancelled=cancelled,
        caps=RunCaps(plan_on=True, max_seconds=5),
        transport=pi,
        run_id="plan",
    )
    assert result.status == "failed"
    assert result.code == "ask.timeout"
    assert result.error == "超时未选，没有继续。请再发一次。"
    assert not any(c["type"] == "extension_ui_response" for c in pi.sent)
    assert [p["text"] for k, p in events if k == "ui.prompt.end"] == ["超时未选"]


async def test_late_answer_before_gateway_writes_timeout_reply(harness, monkeypatch):
    wait = ToolServer._await_cancellable

    async def answer_between_timeout_and_reply(server, *args):
        outcome = await wait(server, *args)
        async with ask_user.late_sink(server.run_id) as send:
            await send(SimpleNamespace(id="begin", payload={"text": QUESTION}), "A3")
        return outcome

    monkeypatch.setattr(ToolServer, "_await_cancellable", answer_between_timeout_and_reply)
    result, events, server, _ = await harness()
    assert any(k == "ui.prompt.end" and p.get("late") for k, p in events)
    assert server.unanswered_asks == []
    assert "AI 自己定的" not in result.final_text
