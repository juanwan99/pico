"""pico#1602: compaction failures by Pi 0.84.4's real shape; Pi's overflow recovery runs.

Pi reports a failed compaction only as ``compaction_end`` with no ``result`` plus
``errorMessage`` or ``aborted`` (agent-session ``_checkCompaction`` /
``_runAutoCompaction``); it never sends ``compaction_failed``. Overflow recovery
(compact, then run the dropped turn again) comes after ``agent_end`` and ends
with ``agent_settled``. Before this card a failed compaction showed 已压缩 and the
first ``agent_end`` cut the recovery off.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from pico_orchestrator import user_errors as ue
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent
from pico_orchestrator.true_pi.events import EventMapState, map_event
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from test_fail_codes import fail_code_literals, unregistered

CODE = "context.compaction_failed"
STOP_TEXT = "上文太长，整理没成功，任务停在这里。可以把剩下的部分分开说。"
# Both stopping scripts wrote a.md first: the shared file sentence follows.
FILE_STOP = STOP_TEXT + ue.FILE_IN_RESULTS
OVERFLOW = "prompt is too long: 213000 tokens > 200000 maximum"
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


async def _run(scripted, *, transport_cls=FakeTransport, is_cancelled=None, on_event=None):
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))
        if on_event is not None:
            on_event(kind, payload)

    async def not_cancelled() -> bool:
        return False

    transport = transport_cls(scripted=scripted, assistant_text="")
    began = time.monotonic()
    result = await run_true_pi_agent(
        prompt="写一份长报告", principal=Principal(), emit=emit,
        is_cancelled=is_cancelled or not_cancelled, caps=RunCaps(min_artifacts=0, max_seconds=20),
        transport=transport, run_id="tp-compact",
    )
    return result, events, transport, time.monotonic() - began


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


async def _mapped(*raws: dict[str, Any]) -> tuple[EventMapState, list[tuple[str, dict]]]:
    state, events = EventMapState(), []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    for raw in raws:
        await map_event(RpcEvent(raw), emit=emit, state=state)
    return state, events


async def test_failed_compaction_error_is_cut_to_200_and_never_says_compacted() -> None:
    state, events = await _mapped(_compact_failed("overflow", "Context overflow recovery failed: " + "x" * 400))
    (kind, payload), = events
    assert kind == "compaction.failed" and len(payload["error"]) == 200
    assert payload["fatal"] is True and state.compaction_fatal


async def test_compacted_retry_clears_the_overflow_error_until_settled() -> None:
    cut = _said(stop="error", error=OVERFLOW)
    state, _ = await _mapped({"type": "message_end", "message": cut}, _end(cut))
    assert state.provider_error == OVERFLOW and not state.settled
    state, _ = await _mapped({"type": "message_end", "message": cut}, _end(cut), *_compacted(retry=True))
    assert state.provider_error is None and not state.settled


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
