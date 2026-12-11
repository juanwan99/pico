"""pico#1602: compaction failures by Pi 0.84.4's real shape; Pi's overflow recovery runs.

Pi reports a failed compaction only as ``compaction_end`` with no ``result`` plus
``errorMessage`` or ``aborted`` (agent-session ``_checkCompaction`` /
``_runAutoCompaction``); it never sends ``compaction_failed``. Overflow recovery
(compact, then run the dropped turn again) comes after ``agent_end`` and ends
with ``agent_settled``. Before this card a failed compaction showed 已压缩 and the
first ``agent_end`` cut the recovery off.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from pico_orchestrator import upstream
from pico_orchestrator import user_errors as ue
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi import runtime
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent
from pico_orchestrator.true_pi.events import EventMapState, map_event
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from test_fail_codes import fail_code_literals, unregistered

CODE = "context.compaction_failed"
STOP_TEXT = "上文太长，整理没成功，任务停在这里。可以把剩下的部分分开说。"
# Both stopping scripts wrote a.md first: the shared file sentence follows.
FILE_STOP = STOP_TEXT + ue.FILE_IN_RESULTS
OVERFLOW = "prompt is too long: 213000 tokens > 200000 maximum"
CUT = "Stream ended without finish_reason"
RECOVERY_FAILED = (
    "Context overflow recovery failed after one compact-and-retry attempt. "
    "Try reducing context or switching to a larger-context model."
)


class Principal:
    school_id = "school-a"
    membership_id = "member-a"
    scopes = ("ai:run",)


class _StreamEnds(FakeTransport):
    """Pi's stdout ends right after the script."""

    async def start(self) -> None:
        await super().start()
        await self._event_q.put(None)


def _said(text: str = "", stop: str = "stop", error: str = "") -> dict[str, Any]:
    msg = {"role": "assistant", "content": [{"type": "text", "text": text}] if text else []}
    return {**msg, "stopReason": stop, **({"errorMessage": error} if error else {})}


def _turn(msg: dict[str, Any], *tools: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"type": "turn_start"}, *tools, {"type": "message_end", "message": msg},
            {"type": "turn_end", "message": msg}]


def _write(title: str, cid: str = "w1") -> list[dict[str, Any]]:
    return [
        {"type": "tool_execution_start", "toolName": "workspace_write_file", "toolCallId": cid,
         "args": {"title": title, "content": "第一部分"}},
        {"type": "tool_execution_end", "toolName": "workspace_write_file", "toolCallId": cid,
         "isError": False, "result": {"content": [{"type": "text", "text": f'{{"title":"{title}"}}'}]}},
    ]


def _end(*msgs: dict[str, Any]) -> dict[str, Any]:
    return {"type": "agent_end", "willRetry": False, "messages": list(msgs)}


def _compacted(*, retry: bool, reason: str = "overflow", summary: str = "a.md 写了第一部分。"):
    return [
        {"type": "compaction_start", "reason": reason},
        {"type": "compaction_end", "reason": reason, "aborted": False, "willRetry": retry,
         "result": {"summary": summary, "firstKeptEntryId": "e1", "tokensBefore": 213000}},
    ]


def _compact_failed(reason: str, error: str) -> dict[str, Any]:
    return {"type": "compaction_end", "reason": reason, "aborted": False, "willRetry": False,
            "errorMessage": error}


def _overflowed_after_work() -> list[dict[str, Any]]:
    """A turn that wrote a.md, then the next model call overflowed; Pi compacts and retries."""
    work, cut = _said("先写 a.md。", stop="toolUse"), _said(stop="error", error=OVERFLOW)
    return [{"type": "agent_start"}, *_turn(work, *_write("a.md")), *_turn(cut), _end(work, cut),
            *_compacted(retry=True), {"type": "agent_start"}]


async def _run(scripted, *, after=(), transport_cls=FakeTransport, is_cancelled=None, on_event=None):
    """``after``: one script per follow-up prompt (same-session resume)."""
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))
        if on_event is not None:
            on_event(kind, payload)

    async def not_cancelled() -> bool:
        return False

    transport = transport_cls(scripted=scripted, scripted_after_prompt=list(after), assistant_text="")
    began = time.monotonic()
    result = await run_true_pi_agent(
        prompt="写一份长报告", principal=Principal(), emit=emit,
        is_cancelled=is_cancelled or not_cancelled, caps=RunCaps(min_artifacts=0, max_seconds=20),
        transport=transport, run_id="tp-compact",
    )
    return result, events, transport, time.monotonic() - began


class _SlowSummary(FakeTransport):
    """Pi compacts after agent_end: the summary is one more relayed model call, with
    no text or thinking until it is back; ``later`` arrives once it is."""

    later: list[dict[str, Any]]
    summary_s: float
    relay_run: str

    async def start(self) -> None:
        await super().start()

        async def summary() -> None:
            done = upstream.run_state(self.relay_run).track_llm_request(lambda: None)
            await asyncio.sleep(self.summary_s)
            done()
            for item in self.later:
                await self._event_q.put(RpcEvent(item))

        self._summary = asyncio.create_task(summary())


def _slow_summary(before, later, *, summary_s: float, relay_run: str) -> _SlowSummary:
    transport = _SlowSummary(scripted=before, assistant_text="")
    transport.later, transport.summary_s, transport.relay_run = later, summary_s, relay_run
    return transport


def _failed_status(events) -> dict[str, Any]:
    (status,) = [p for k, p in events if k == "run.status" and p.get("status") == "failed"]
    return status


def _only(events, kind: str) -> dict[str, Any]:
    (payload,) = [p for k, p in events if k == kind]
    return payload


async def test_threshold_failure_is_reported_and_the_run_goes_on() -> None:
    done = _said("报告写好了。")
    result, events, _, _ = await _run([
        {"type": "agent_start"}, *_turn(_said(stop="toolUse"), *_write("a.md")),
        {"type": "compaction_start", "reason": "threshold"},
        _compact_failed("threshold", "Auto-compaction failed: summary request 503"),
        *_turn(done), _end(done),
    ])
    assert result.status == "succeeded" and result.final_text == "报告写好了。"
    failed = _only(events, "compaction.failed")
    assert failed["text"] == "整理上文没成功，接着做"
    assert (failed["reason"], failed["fatal"]) == ("threshold", False)
    assert failed["error"].startswith("Auto-compaction failed")
    assert "compaction.end" not in [k for k, _ in events]


async def test_overflow_recovery_runs_and_the_retried_turn_answers() -> None:
    done = _said("a.md 写完了。")
    result, events, transport, _ = await _run(
        [*_overflowed_after_work(), *_turn(done), _end(done), {"type": "agent_settled"}]
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "a.md 写完了。"
    assert sum(1 for c in transport.sent if c.get("type") == "prompt") == 1
    kinds = [k for k, _ in events if k.startswith(("agent.end", "agent.settled", "compaction."))]
    assert kinds[:3] == ["agent.end", "compaction.begin", "compaction.end"]
    assert kinds[-2:] == ["agent.end", "agent.settled"]


async def test_overflow_recovery_failure_is_its_own_code_not_input_too_long() -> None:
    cut = _said(stop="error", error=OVERFLOW)
    result, events, transport, _ = await _run([
        *_overflowed_after_work(), *_turn(cut), _end(cut),
        _compact_failed("overflow", RECOVERY_FAILED), {"type": "agent_settled"},
    ])
    assert (result.status, result.code) == ("failed", CODE)
    assert RECOVERY_FAILED in result.error and OVERFLOW in result.error
    status = _failed_status(events)
    assert status["user_message"] == FILE_STOP
    assert "输入过长" not in status["user_message"]
    assert (status["retryable"], status["owner"]) == (False, "input")
    assert _only(events, "compaction.failed")["fatal"] is True
    assert any(c.get("type") == "abort" for c in transport.sent)


async def test_empty_summary_stops_at_once_and_points_at_written_files() -> None:
    result, events, transport, _ = await _run([
        {"type": "agent_start"}, *_turn(_said(stop="toolUse"), *_write("a.md")),
        *_compacted(retry=False, reason="threshold", summary="  \n"),
        *_turn(_said(stop="toolUse"), *_write("b.md", cid="w2")), _end(),
    ])
    assert (result.status, result.code) == ("failed", CODE)
    assert _failed_status(events)["user_message"] == FILE_STOP
    failed = _only(events, "compaction.failed")
    assert (failed["reason"], failed["fatal"]) == ("empty_summary", True)
    calls = [p["arguments"].get("title") for k, p in events if k == "tool.call"]
    assert calls == ["a.md"]  # Nothing after the empty summary was read.
    assert _only(events, "tool.result")["ok"] is True
    assert any(c.get("type") == "abort" for c in transport.sent)


async def test_normal_stop_still_lands_at_agent_end() -> None:
    done = _said("好了。")
    result, _, _, took = await _run([{"type": "agent_start"}, *_turn(done), _end(done)])
    assert result.status == "succeeded" and result.final_text == "好了。"
    assert took < 1.0


@pytest.mark.parametrize("settle", [True, False])
async def test_other_errors_keep_their_code_without_waiting(settle: bool) -> None:
    """429: Pi does not compact, agent_settled follows; a stream cut before it reports the 429."""
    cut = _said(stop="error", error="429 Too Many Requests")
    tail = [{"type": "agent_settled"}] if settle else []
    result, _, _, took = await _run(
        [{"type": "agent_start"}, *_turn(cut), _end(cut), *tail],
        transport_cls=FakeTransport if settle else _StreamEnds,
    )
    assert (result.status, result.code) == ("failed", "true_pi.assistant_error")
    assert took < 1.0


async def test_plan_turn_overflow_waits_out_a_summary_longer_than_the_empty_plan_grace() -> None:
    """The overflowed first plan turn: Pi summarizes for longer than the 1 s empty-plan
    grace, then runs the plan turn again and Execute follows."""
    cut, plan = _said(stop="error", error=OVERFLOW), _said("Plan:\n1. 写提纲\n2. 落盘")
    done = _said("已写入教案.md")
    transport = _slow_summary(
        [{"type": "agent_start"}, *_turn(cut), _end(cut)],
        [*_compacted(retry=True), {"type": "agent_start"}, *_turn(plan), _end(plan),
         {"type": "agent_start"}, *_turn(done, *_write("教案.md")), _end(done),
         {"type": "agent_settled"}],
        summary_s=runtime._PLAN_FIRST_END_GRACE + 0.3, relay_run="tp-plan-slow",
    )
    transport.plan_flag, transport.plan_agent_ends = True, 0

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        del kind, payload

    async def not_cancelled() -> bool:
        return False

    result = await run_true_pi_agent(
        prompt="教案并落盘", principal=Principal(), emit=emit, is_cancelled=not_cancelled,
        caps=RunCaps(min_artifacts=1, max_seconds=20), transport=transport, run_id="tp-plan-slow",
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "已写入教案.md"
    assert transport.plan_agent_ends == 2


async def test_execute_turn_overflow_waits_for_the_rerun_not_the_empty_plan_grace() -> None:
    """Execute was picked and its turn overflowed: the rerun outlasts the 1 s grace and
    its answer is the product, not the plan text."""
    plan, cut = _said("Plan:\n1. 写\n2. 存"), _said(stop="error", error=OVERFLOW)
    done = _said("已写入教案.md")
    transport = _slow_summary(
        [{"type": "agent_start"}, *_turn(plan), _end(plan),
         {"type": "agent_start"}, *_turn(cut), _end(cut), *_compacted(retry=True),
         {"type": "agent_start"}],
        [*_turn(done, *_write("教案.md")), _end(done), {"type": "agent_settled"}],
        summary_s=runtime._PLAN_FIRST_END_GRACE + 0.3, relay_run="tp-exec-rerun",
    )
    transport.plan_flag, transport.plan_agent_ends = True, 0
    transport.plan_execute_pending = True

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        del kind, payload

    async def not_cancelled() -> bool:
        return False

    result = await run_true_pi_agent(
        prompt="教案并落盘", principal=Principal(), emit=emit, is_cancelled=not_cancelled,
        caps=RunCaps(min_artifacts=1, max_seconds=20), transport=transport, run_id="tp-exec-rerun",
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "已写入教案.md"
    assert transport.plan_agent_ends == 2


async def test_stream_cut_before_the_rerun_starts_is_stream_closed_not_the_old_text() -> None:
    work, cut = _said("先写 a.md。", stop="toolUse"), _said(stop="error", error=OVERFLOW)
    result, _, _, _ = await _run(
        [{"type": "agent_start"}, *_turn(work, *_write("a.md")), *_turn(cut), _end(work, cut),
         *_compacted(retry=True)],
        transport_cls=_StreamEnds,
    )
    assert (result.status, result.code) == ("failed", "true_pi.stream_closed")


async def test_overflow_check_before_the_prompt_failing_does_not_stop_the_run() -> None:
    """Pi checks the session's last turn before a new prompt and sends the prompt anyway."""
    done = _said("接着写好了。")
    result, events, _, _ = await _run([
        {"type": "compaction_start", "reason": "overflow"},
        _compact_failed("overflow", "Context overflow recovery failed: summary request 503"),
        {"type": "agent_start"}, *_turn(done), _end(done),
    ])
    assert result.status == "succeeded", result.error
    assert result.final_text == "接着写好了。"
    failed = _only(events, "compaction.failed")
    assert (failed["text"], failed["fatal"]) == ("整理上文没成功，接着做", False)


async def test_head_model_summary_past_the_first_token_deadline_is_not_a_stall() -> None:
    """Sidebar fast lane: the first model call of the turn overflows (nothing shown
    yet) and Pi's summary call outlasts the head model's first-token deadline."""
    cut, done = _said(stop="error", error=OVERFLOW), _said("报告写好了。")
    transport = _slow_summary(
        [{"type": "agent_start"}, *_turn(cut), _end(cut)],
        [*_compacted(retry=True), {"type": "agent_start"}, *_turn(done), _end(done),
         {"type": "agent_settled"}],
        summary_s=0.6, relay_run="tp-stall-slow",
    )

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        del kind, payload

    async def not_cancelled() -> bool:
        return False

    result = await runtime._run_true_pi_once(
        prompt="接着写", principal=Principal(), emit=emit, is_cancelled=not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=20), transport=transport,
        run_id="tp-stall-slow", stall_switch_s=0.2,
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "报告写好了。"


async def test_teacher_stop_mid_compaction_is_cancelled_not_compaction_failed() -> None:
    stopped = False

    def stop_on(kind: str, payload: dict[str, Any]) -> None:
        nonlocal stopped
        stopped = stopped or kind == "compaction.failed"

    async def is_cancelled() -> bool:
        return stopped

    result, events, _, _ = await _run(
        [{"type": "agent_start"}, *_turn(_said(stop="toolUse"), *_write("a.md")),
         {"type": "compaction_start", "reason": "threshold"},
         {"type": "compaction_end", "reason": "threshold", "aborted": True, "willRetry": False},
         _end(_said(stop="aborted"))],
        is_cancelled=is_cancelled, on_event=stop_on,
    )
    assert result.status == "cancelled"
    failed = _only(events, "compaction.failed")
    assert (failed["text"], failed["fatal"]) == ("整理上文被中断", False)
    assert not [p for k, p in events if p.get("code") == CODE]


def _cut_after_work() -> list[dict[str, Any]]:
    """A turn wrote a.md, then the stream broke: Pico resumes in the same session."""
    work, cut = _said("先写 a.md。", stop="toolUse"), _said(stop="error", error=CUT)
    return [{"type": "agent_start"}, *_turn(work, *_write("a.md")), *_turn(cut), _end(work, cut),
            {"type": "agent_settled"}]


async def test_empty_summary_before_the_resumed_turn_starts_still_stops_the_run() -> None:
    """Pi checks the session's last turn before the resume prompt and may compact first:
    that comes before agent_start, while the old turn's tail is being dropped."""
    result, events, transport, _ = await _run(
        _cut_after_work(),
        after=[[*_compacted(retry=False, reason="threshold", summary=" "), {"type": "agent_start"},
                *_turn(_said(stop="toolUse"), *_write("b.md", cid="w2")), _end()]],
    )
    assert sum(1 for c in transport.sent if c.get("type") == "prompt") == 2
    assert (result.status, result.code) == ("failed", CODE)
    failed = _only(events, "compaction.failed")
    assert (failed["reason"], failed["fatal"]) == ("empty_summary", True)
    calls = [p["arguments"].get("title") for k, p in events if k == "tool.call"]
    assert calls == ["a.md"]  # The resumed turn never ran on the lost past.
    assert any(c.get("type") == "abort" for c in transport.sent)


async def test_aborted_compaction_left_before_the_resumed_turn_does_not_stop_it() -> None:
    done = _said("已补齐 a.md。")
    result, events, _, _ = await _run(
        _cut_after_work(),
        after=[[{"type": "compaction_end", "reason": "threshold", "aborted": True, "willRetry": False},
                {"type": "agent_start"}, *_turn(done), _end(done)]],
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == "已补齐 a.md。"
    assert _only(events, "compaction.failed")["fatal"] is False
    assert not [p for k, p in events if p.get("code") == CODE]


async def test_compaction_failure_is_not_handed_to_the_next_model(monkeypatch) -> None:
    """The head model's overflow summary call lost its connection before any output:
    the words match a fail-over, but the next model would face the same input."""
    from pico_orchestrator import brain_ha

    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "grok-4.6")
    monkeypatch.setattr(brain_ha, "_down_until", {})
    cut, done = _said(stop="error", error=OVERFLOW), _said("报告写好了。")
    lost = "Context overflow recovery failed: Connection error."
    scripts = [
        [{"type": "agent_start"}, *_turn(cut), _end(cut), {"type": "compaction_start", "reason": "overflow"},
         _compact_failed("overflow", lost), {"type": "agent_settled"}],
        [{"type": "agent_start"}, *_turn(done), _end(done)],
    ]
    tried: list[str] = []
    once = runtime._run_true_pi_once

    async def fake_once(**kw: Any):
        tried.append(kw["caps"].backend_model)
        upstream.note_upstream_error(kw["run_id"], 502, "bad gateway")
        return await once(**{**kw, "transport": FakeTransport(scripted=scripts.pop(0), assistant_text="")})

    monkeypatch.setattr(runtime, "_run_true_pi_once", fake_once)
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    async def not_cancelled() -> bool:
        return False

    result = await run_true_pi_agent(
        prompt="写一份长报告", principal=Principal(), emit=emit, is_cancelled=not_cancelled,
        caps=RunCaps(backend_model="gemini-3.8-flash", min_artifacts=0, max_seconds=20),
        run_id="tp-compact-ha",
    )
    assert tried == ["gemini-3.8-flash"]
    assert (result.status, result.code) == ("failed", CODE)
    assert lost in result.error
    assert _failed_status(events)["code"] == CODE


async def _mapped(*raws: dict[str, Any]) -> tuple[EventMapState, list[tuple[str, dict]]]:
    state, events = EventMapState(), []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    for raw in raws:
        await map_event(RpcEvent(raw), emit=emit, state=state)
    return state, events


async def test_failed_compaction_error_is_cut_to_200_and_never_says_compacted() -> None:
    cut = _said(stop="error", error=OVERFLOW)
    state, events = await _mapped(
        _end(cut), _compact_failed("overflow", "Context overflow recovery failed: " + "x" * 400)
    )
    (kind, payload), = [(k, p) for k, p in events if k.startswith("compaction.")]
    assert kind == "compaction.failed" and len(payload["error"]) == 200
    assert payload["fatal"] is True and state.compaction_fatal


async def test_compacted_retry_clears_the_overflow_error_until_settled() -> None:
    cut = _said(stop="error", error=OVERFLOW)
    state, _ = await _mapped({"type": "message_end", "message": cut}, _end(cut))
    assert state.provider_error == OVERFLOW and not state.settled
    state, _ = await _mapped({"type": "message_end", "message": cut}, _end(cut), *_compacted(retry=True))
    assert state.provider_error is None and not state.settled and not state.awaiting_settled


async def test_compaction_before_the_next_turn_starts_passes_the_old_tail_filter() -> None:
    """After a follow-up prompt the old turn's tail is dropped until agent_start, but Pi's
    check before that prompt is this run's: it is mapped, and the filter stays on."""
    state, events = EventMapState(awaiting_start=True), []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    cut = _said(stop="error", error=OVERFLOW)
    for raw in (_end(cut), _compact_failed("overflow", "Context overflow recovery failed: 503"),
                *_compacted(retry=False, reason="threshold", summary=""), {"type": "agent_settled"}):
        await map_event(RpcEvent(raw), emit=emit, state=state)
    assert [k for k, _ in events] == ["compaction.failed", "compaction.begin", "compaction.failed"]
    assert [p["fatal"] for k, p in events if k == "compaction.failed"] == [False, True]
    assert state.awaiting_start and not state.settled and not state.awaiting_settled
    await map_event(RpcEvent({"type": "agent_start"}), emit=emit, state=state)
    assert not state.awaiting_start


def test_code_is_registered_input_and_not_retryable() -> None:
    entry = ue.FAIL_CODES[CODE]
    assert (entry.owner, entry.retryable, entry.text) == ("input", False, STOP_TEXT)
    # Files are named only when some were written: never claim work that is not there.
    assert ue.user_message_for_error("x", code=CODE) == STOP_TEXT
    assert ue.user_message_for_error("x", code=CODE, has_deliverable=True) == FILE_STOP
    runtime = Path(ue.__file__).parent / "true_pi" / "runtime.py"
    written = fail_code_literals(runtime.read_text(encoding="utf-8"))
    assert CODE in written and not unregistered(written)
    assert unregistered(fail_code_literals(f'await _failed(emit, code="{CODE}x", reason="r")')) == {
        f"{CODE}x"
    }
