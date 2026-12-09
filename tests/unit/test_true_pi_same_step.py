"""pico#1322: Pi re-sending the same calls and getting the same results stops the run.

Ruler lp (10-18): R20 sent one bash command 37 times with one IndexError each
time, R08 one base64 decode 50 times; ruler nb R08 took turns between two
unchanged checks 46 rounds. All ran on until the wall clock. The third identical
round in a row (one to four calls, each the same tool, args and result) now
stops Pi as an honest failure.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.runtime import (
    SAME_STEP_CODE,
    SAME_STEP_STEER,
    SameStep,
    run_true_pi_agent,
)

STOP_TEXT = "Pico 卡在同一步、反复得到同样的结果，已停下。"


class Principal:
    def __init__(self) -> None:
        self.school_id = "school-a"
        self.membership_id = "member-a"
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


def _call(n: int, cmd: str, out: str, tool: str = "bash") -> list[dict[str, Any]]:
    cid = f"c{n}"
    return [
        {"type": "tool_execution_start", "toolName": tool, "toolCallId": cid, "args": {"command": cmd}},
        {
            "type": "tool_execution_end",
            "toolName": tool,
            "toolCallId": cid,
            "isError": True,
            "result": {
                "content": [{"type": "text", "text": out}],
                # Pi names a fresh temp file per call; the model never reads it.
                "details": {"fullOutputPath": f"/tmp/pi-bash-{n}.log"},
            },
        },
    ]


def _ends(calls: list[tuple[str, str, str]]) -> list[bool]:
    watch = SameStep()
    hits = []
    for n, (tool, cmd, out) in enumerate(calls):
        for ev in _call(n, cmd, out, tool):
            hit = watch.see(ev["type"], ev)
            if ev["type"] == "tool_execution_end":
                hits.append(hit)
    return hits


BAD = ("bash", "python make.py", "IndexError: tuple index out of range")


def test_third_identical_call_in_a_row_stops() -> None:
    assert _ends([BAD, BAD, BAD]) == [False, False, True]


def test_changed_args_never_stop() -> None:
    calls = [("bash", f"python make.py --try {i}", BAD[2]) for i in range(6)]
    assert not any(_ends(calls))


def test_changed_results_never_stop() -> None:
    calls = [("bash", BAD[1], f"IndexError at line {i}") for i in range(6)]
    assert not any(_ends(calls))


def test_a_different_call_in_between_starts_the_count_over() -> None:
    other = ("read", "make.py", "def main(): ...")
    assert _ends([BAD, BAD, other, BAD, BAD, other, BAD, BAD]) == [False] * 8
    assert _ends([BAD, BAD, other, BAD, BAD, BAD]) == [False] * 5 + [True]


CHECK = ("bash", "python check_rows.py", "期中成绩 46 4")
CHART = ("bash", "python check_chart.py", "BarChart 三科平均分对比")


def test_two_checks_taking_turns_stop_at_the_third_round() -> None:
    assert _ends([CHECK, CHART] * 3) == [False] * 5 + [True]


def test_a_changed_call_inside_the_rounds_starts_over() -> None:
    other = ("bash", "python fix_chart.py", "已保存")
    assert not any(_ends([CHECK, CHART, CHECK, other, CHECK, CHART]))


def test_a_round_of_three_stops_at_the_third_round() -> None:
    assert _ends([CHECK, CHECK, CHART] * 3)[-1] is True
    assert not any(_ends([CHECK, CHECK, CHART] * 2))


def test_rounds_longer_than_four_calls_are_not_watched() -> None:
    five = [("bash", f"python step{i}.py", "ok") for i in range(5)]
    assert not any(_ends(five * 3))


def test_anything_said_in_between_starts_the_count_over() -> None:
    """A resume prompt or a teacher's steer is new input: the next call may differ."""
    for said in (
        {"type": "agent_start"},
        {"type": "message_start", "message": {"role": "user", "content": "换个办法"}},
    ):
        watch = SameStep()
        hits = []
        for n in range(4):
            if n == 2:
                watch.see(said["type"], said)
            for ev in _call(n, BAD[1], BAD[2]):
                hits.append(watch.see(ev["type"], ev))
        assert not any(hits)


def test_same_command_through_another_tool_is_another_step() -> None:
    assert not any(_ends([BAD, ("sandbox_bash", *BAD[1:]), BAD]))


def _write() -> list[dict[str, Any]]:
    return [
        {
            "type": "tool_execution_start",
            "toolName": "workspace_write_file",
            "toolCallId": "w1",
            "args": {"title": "a.md", "content": "part 1"},
        },
        {
            "type": "tool_execution_end",
            "toolName": "workspace_write_file",
            "toolCallId": "w1",
            "isError": False,
            "result": {"content": [{"type": "text", "text": '{"title":"a.md"}'}]},
        },
    ]


async def _run(steps: list[dict[str, Any]]) -> tuple[Any, list[tuple[str, dict[str, Any]]], FakeTransport]:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    scripted = [
        {"type": "agent_start"},
        {"type": "turn_start"},
        *steps,
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]
    transport = FakeTransport(scripted=scripted)
    result = await run_true_pi_agent(
        prompt="做成绩表和柱状图",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(max_seconds=60, max_steps=48),
        transport=transport,
        run_id="tp-same-step",
    )
    return result, events, transport


@pytest.mark.asyncio
async def test_run_stops_as_honest_failure_with_the_fixed_sentence() -> None:
    steps = [ev for n in range(5) for ev in _call(n, BAD[1], BAD[2])]
    result, events, transport = await _run(steps)
    assert result.status == "failed"
    assert result.code == SAME_STEP_CODE
    failed = [p for k, p in events if k == "run.status" and p.get("status") == "failed"]
    assert failed and failed[0]["code"] == SAME_STEP_CODE
    assert failed[0]["user_message"] == STOP_TEXT
    assert any(c.get("type") == "abort" for c in transport.sent)
    # Stopped at the third: the fourth and fifth calls were never read.
    assert sum(1 for k, _ in events if k == "tool.result") == 3


@pytest.mark.asyncio
async def test_saved_files_are_pointed_to() -> None:
    steps = [*_write(), *[ev for n in range(3) for ev in _call(n, BAD[1], BAD[2])]]
    result, events, _ = await _run(steps)
    assert result.code == SAME_STEP_CODE
    failed = [p for k, p in events if k == "run.status" and p.get("status") == "failed"]
    assert failed[0]["user_message"].startswith(STOP_TEXT.rstrip("。"))
    assert "已经生成的文件" in failed[0]["user_message"]


@pytest.mark.asyncio
async def test_retries_that_change_something_run_on() -> None:
    steps = [ev for n in range(4) for ev in _call(n, f"python make.py --try {n}", BAD[2])]
    result, _, _ = await _run(steps)
    assert result.code != SAME_STEP_CODE


# pico#1603: steer once at the 2nd identical round, the hard cutoff at the 3rd
# round (SAME_STEP_LIMIT) is unchanged.


def _warns(calls: list[tuple[str, str, str]]) -> list[str]:
    """``SameStep.pending_warn`` right after each call, cleared like the real
    caller clears it immediately after reading it."""
    watch = SameStep()
    seen: list[str] = []
    for n, (tool, cmd, out) in enumerate(calls):
        for ev in _call(n, cmd, out, tool):
            watch.see(ev["type"], ev)
        seen.append(watch.pending_warn)
        watch.pending_warn = ""
    return seen


def test_pending_warn_fires_once_at_the_second_round_then_cuts_off() -> None:
    assert _warns([BAD, BAD, BAD]) == ["", "bash", ""]


def test_pending_warn_does_not_fire_on_the_first_call_alone() -> None:
    assert _warns([BAD]) == [""]


def test_a_changed_call_resets_the_warn_latch_for_a_fresh_streak() -> None:
    other = ("read", "make.py", "def main(): ...")
    assert _warns([BAD, BAD, other, BAD, BAD, BAD]) == ["", "bash", "", "", "bash", ""]


def test_anything_said_in_between_clears_the_pending_warn_too() -> None:
    watch = SameStep()
    for n in range(2):
        for ev in _call(n, BAD[1], BAD[2]):
            watch.see(ev["type"], ev)
    assert watch.pending_warn == "bash"
    watch.see("message_start", {"type": "message_start", "message": {"role": "user", "content": "换个办法"}})
    assert watch.pending_warn == ""
    assert watch.warned is False


def _steers(transport: FakeTransport) -> list[str]:
    return [str(c.get("message")) for c in transport.sent if c.get("type") == "steer"]


@pytest.mark.asyncio
async def test_run_steers_once_at_the_second_round_before_the_cutoff() -> None:
    steps = [ev for n in range(5) for ev in _call(n, BAD[1], BAD[2])]
    result, events, transport = await _run(steps)
    # The hard cutoff at the 3rd round is unchanged by the new warn.
    assert result.code == SAME_STEP_CODE
    assert _steers(transport) == [SAME_STEP_STEER.format(tool="bash")]
    warns = [p for k, p in events if k == "run.same_step_warn"]
    assert len(warns) == 1
    assert warns[0]["tool"] == "bash"


@pytest.mark.asyncio
async def test_the_reminder_echoed_back_by_pi_does_not_start_the_count_over() -> None:
    """Pi echoes a steer as a user message_start: our own reminder is not new
    input, so the 3rd identical round still cuts off on schedule."""
    echo = {
        "type": "message_start",
        "message": {"role": "user", "content": [{"type": "text", "text": SAME_STEP_STEER.format(tool="bash")}]},
    }
    rounds = [_call(n, BAD[1], BAD[2]) for n in range(3)]
    result, _, transport = await _run([*rounds[0], *rounds[1], echo, *rounds[2]])
    assert _steers(transport) == [SAME_STEP_STEER.format(tool="bash")]
    assert result.code == SAME_STEP_CODE


@pytest.mark.asyncio
async def test_warned_then_a_changed_call_never_cuts_off() -> None:
    """A warn at the 2nd round is not a strike toward the cutoff: once the model
    changes args, the run keeps going, no matter that it was warned once."""
    other = ("bash", "python fix.py", "已修好")
    steps = [ev for n, (tool, cmd, out) in enumerate([BAD, BAD, other])
             for ev in _call(n, cmd, out, tool)]
    result, events, _ = await _run(steps)
    assert result.code != SAME_STEP_CODE
    warns = [p for k, p in events if k == "run.same_step_warn"]
    assert len(warns) == 1
    assert warns[0]["tool"] == "bash"


@pytest.mark.asyncio
async def test_warn_steer_failure_only_logs_the_cutoff_still_fires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pico_orchestrator.true_pi.client import TruePiRpcClient

    async def boom(self: Any, message: str) -> None:
        raise RuntimeError("steer channel down")

    monkeypatch.setattr(TruePiRpcClient, "steer", boom)
    steps = [ev for n in range(5) for ev in _call(n, BAD[1], BAD[2])]
    result, events, _ = await _run(steps)
    assert result.code == SAME_STEP_CODE
    assert "run.same_step_warn" not in [k for k, _ in events]
    failed = [p for k, p in events if k == "run.status" and p.get("status") == "failed"]
    assert failed and failed[0]["code"] == SAME_STEP_CODE
