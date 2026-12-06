"""Same-session resume (#1104): one upstream error mid-run must not fail the task.

Round 3 of longtask-eval (2026-09-29): LT3/LT4/LT6 died on a single
``content_filter`` / ``Stream ended without finish_reason`` after the model
had already written most of the files. Pi keeps the turn in its session, so
Pico re-prompts the same process to carry on instead of failing.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator import upstream
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import (
    PI_RETRY_MAX,
    FakeTransport,
    official_compaction_settings,
)
from pico_orchestrator.true_pi.config import resume_max
from pico_orchestrator.true_pi.runtime import run_true_pi_agent

_CUT = "Stream ended without finish_reason"


class Principal:
    def __init__(self) -> None:
        self.school_id = "school-a"
        self.membership_id = "member-a"
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


def _error_turn(msg: str = _CUT) -> dict[str, Any]:
    return {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": msg}


def _write_events() -> list[dict[str, Any]]:
    return [
        {
            "type": "tool_execution_start",
            "toolName": "workspace_write_file",
            "toolCallId": "c1",
            "args": {"title": "a.md", "content": "part 1"},
        },
        {
            "type": "tool_execution_end",
            "toolName": "workspace_write_file",
            "toolCallId": "c1",
            "isError": False,
            "result": {"content": [{"type": "text", "text": '{"title":"a.md"}'}]},
        },
    ]


def _error_after_work(msg: str = _CUT, **agent_end: Any) -> list[dict[str, Any]]:
    return [
        {"type": "agent_start"},
        {"type": "turn_start"},
        *_write_events(),
        {"type": "message_end", "message": _error_turn(msg)},
        {"type": "agent_end", "willRetry": False, "messages": [], **agent_end},
    ]


def _error_after_work_with_trailing_settle() -> list[dict[str, Any]]:
    """Pi 0.84 shape on prod: agent_end (retries exhausted) then agent_settled."""
    return [*_error_after_work(), {"type": "agent_settled"}]


def _error_before_work(msg: str) -> list[dict[str, Any]]:
    return [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": _error_turn(msg)},
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]


def _finish() -> list[dict[str, Any]]:
    done = {"role": "assistant", "content": [{"type": "text", "text": "已补齐 a.md。"}]}
    return [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": done},
        {"type": "turn_end", "message": done},
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]


async def _run(transport: FakeTransport, events: list[tuple[str, dict[str, Any]]]):
    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    return await run_true_pi_agent(
        prompt="做一份长报告",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=30),
        transport=transport,
        run_id="resume-t",
    )


def _prompts(transport: FakeTransport) -> list[str]:
    return [str(c.get("message") or "") for c in transport.sent if c.get("type") == "prompt"]


@pytest.mark.asyncio
async def test_error_after_output_resumes_same_session_and_succeeds() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work(), scripted_after_prompt=[_finish()], assistant_text=""
    )
    result = await _run(transport, events)
    assert result.status == "succeeded", result.error
    prompts = _prompts(transport)
    assert len(prompts) == 2
    assert "继续" in prompts[1] and _CUT not in prompts[1]
    assert "不要重做" in prompts[1]
    resumes = [p for k, p in events if k == "run.resume"]
    assert resumes and resumes[0]["attempt"] == 1 and resumes[0]["reason"] == _CUT
    # pico#1320: the retry note rides the run.resume payload itself (step box),
    # not a separate message.delta into the chat bubble.
    assert "正在重试" in str(resumes[0].get("text"))
    assert [k for k, _ in events if k == "run.status"][-1:] == ["run.status"]
    assert [p["status"] for k, p in events if k == "run.status"][-1] == "succeeded"
    assert not any(k == "run.error" for k, _ in events)


@pytest.mark.asyncio
async def test_relay_400_resumes_immediately_and_charges_spare() -> None:
    reason = "400 try again later"
    upstream.note_upstream_error("resume-t", 400, reason)
    relay = upstream.run_state("resume-t")
    spare_before = relay.spare
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work(reason), scripted_after_prompt=[_finish()], assistant_text=""
    )

    result = await _run(transport, events)

    assert result.status == "succeeded", result.error
    assert len(_prompts(transport)) == 2
    resume, = [p for k, p in events if k == "run.resume"]
    assert resume["reason"] == reason and "wait_seconds" not in resume
    assert "正在重试" in resume["text"]
    assert relay.spare == spare_before - 1


@pytest.mark.asyncio
async def test_error_before_any_output_does_not_resume() -> None:
    """Pre-output failures stay with brain-HA failover (another model, fresh start)."""
    upstream.note_upstream_error("resume-t", 500, "Database error")
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_before_work("500 Database error"), scripted_after_prompt=[_finish()]
    )
    result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 1
    assert not any(k == "run.resume" for k, _ in events)


@pytest.mark.asyncio
async def test_resume_budget_exhausted_fails_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "2")
    assert resume_max() == 2
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work(),
        scripted_after_prompt=[_error_after_work("content_filter"), _error_after_work("503")],
        assistant_text="",
    )
    result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 3
    attempts = [p["attempt"] for k, p in events if k == "run.resume"]
    assert attempts == [1, 2]
    fail = [p for k, p in events if k == "run.error"]
    assert fail and fail[-1]["code"] == "true_pi.assistant_error"
    assert "503" in str(fail[-1]["error"])


@pytest.mark.asyncio
async def test_resume_off_keeps_old_fail_on_first_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "0")
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(scripted=_error_after_work(), scripted_after_prompt=[_finish()])
    result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 1


@pytest.mark.asyncio
async def test_runner_limit_error_is_not_resumed() -> None:
    """The box is being killed (runner.limit): nothing to prompt."""
    upstream.note_upstream_error("resume-t", 500, "Database error")
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work("workspace over 2048MB", runnerCode="runner.limit"),
        scripted_after_prompt=[_finish()],
    )
    result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 1


@pytest.mark.asyncio
async def test_usage_limit_is_not_resumed() -> None:
    upstream.note_upstream_error(
        "resume-t", 429, "The usage limit has been reached", retry_after_s=20
    )
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work("The usage limit has been reached"),
        scripted_after_prompt=[_finish()],
    )
    result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 1
    assert not any(k == "run.resume" for k, _ in events)
    fail = [p for k, p in events if k == "run.error"]
    assert fail[-1]["code"] == "model.usage_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(upstream.DEAD_STATUS))
async def test_dead_relay_key_is_not_resumed(status: int) -> None:
    # A bare relay response can reach Pi without identifying why the key failed.
    upstream.note_upstream_error("resume-t", status, "", retry_after_s=20)
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(scripted=_error_after_work(f"{status} status code (no body)"))
    result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 1
    assert not any(k == "run.resume" for k, _ in events)


@pytest.mark.asyncio
async def test_cancellation_wakes_a_waiting_resume() -> None:
    from pico_orchestrator.true_pi.runtime import _FailoverGate

    upstream.note_upstream_error("cancel-resume", 500, "Database error")
    scripted = _error_before_work("500 Database error")
    # Pi recorded text without a streaming delta, so the failover gate is still holding events.
    scripted.insert(2, _finish()[2])
    transport = FakeTransport(scripted=scripted)
    waiting = asyncio.Event()
    cancelled = asyncio.Event()
    statuses = []

    async def emit(kind, payload):
        if kind == "run.resume":
            assert payload["wait_seconds"] == 20
            waiting.set()
        if kind == "run.status":
            statuses.append(payload["status"])

    async def is_cancelled():
        return cancelled.is_set()

    gate = _FailoverGate(emit, "")
    task = asyncio.create_task(
        run_true_pi_agent(
            prompt="做一份长报告",
            principal=Principal(),
            emit=gate.emit,
            is_cancelled=is_cancelled,
            transport=transport,
            run_id="cancel-resume",
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=1)
        cancelled.set()
        result = await asyncio.wait_for(task, timeout=1)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
    assert result.status == "cancelled"
    assert statuses == ["running", "cancelled"]
    assert len(_prompts(transport)) == 1


@pytest.mark.asyncio
async def test_personal_endpoint_outage_is_not_resumed() -> None:
    from pico_orchestrator.provider import ProviderConfig, personal_provider_scope

    upstream.note_upstream_error("resume-t", 500, "temporary failure")
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(scripted=_error_after_work("500 temporary failure"))
    provider = ProviderConfig("personal", "sk-test", "https://teacher.example/v1", "custom")
    with personal_provider_scope(provider):
        result = await _run(transport, events)
    assert result.status == "failed"
    assert len(_prompts(transport)) == 1
    assert not any(k == "run.resume" for k, _ in events)


def test_pi_settings_carry_retry_knobs() -> None:
    # pico#1271: the run proxy is the one retry layer; Pi's own is off.
    blob = official_compaction_settings(256_000)
    assert blob["retry"]["enabled"] is False
    assert blob["retry"]["maxRetries"] == PI_RETRY_MAX == 0
    assert official_compaction_settings(256_000, retry_max=2)["retry"]["enabled"] is True
    assert blob["httpIdleTimeoutMs"] == 900_000


def test_resume_max_default_and_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PICO_RUN_RESUME_MAX", raising=False)
    assert resume_max() == 3
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "99")
    assert resume_max() == 10
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "x")
    assert resume_max() == 3


@pytest.mark.asyncio
async def test_stale_settle_from_failed_turn_does_not_end_the_resumed_turn() -> None:
    """Prod run 2fb28c1a (#1104): the leftover agent_settled made the resume a blank success."""
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work_with_trailing_settle(),
        scripted_after_prompt=[_finish()],
        assistant_text="",
    )
    result = await _run(transport, events)
    assert result.status == "succeeded", result.error
    assert len(_prompts(transport)) == 2
    # The resumed turn really ran: a new agent step after run.resume.
    kinds = [k for k, _ in events]
    assert kinds.index("run.resume") < len(kinds) - 1 - kinds[::-1].index("agent.step")
    assert [p["status"] for k, p in events if k == "run.status"][-1] == "succeeded"


@pytest.mark.asyncio
async def test_resume_with_no_new_turn_is_not_a_success() -> None:
    """Box gone / prompt ignored after resume: fail honestly, never blank green."""
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work_with_trailing_settle(),
        scripted_after_prompt=[[]],
        assistant_text="",
    )

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    async def run_it():
        return await run_true_pi_agent(
            prompt="做一份长报告",
            principal=Principal(),
            emit=emit,
            is_cancelled=_not_cancelled,
            caps=RunCaps(min_artifacts=0, max_seconds=3),
            transport=transport,
            run_id="resume-t2",
        )

    task = asyncio.create_task(run_it())
    await asyncio.sleep(0.3)
    await transport.close()  # stream ends with no new turn
    result = await task
    assert result.status == "failed"
    fail = [p for k, p in events if k == "run.error"]
    assert fail and "no new turn" in str(fail[-1]["error"])


def _retry_start(msg: str, attempt: int = 1) -> dict[str, Any]:
    return {
        "type": "auto_retry_start",
        "attempt": attempt,
        "maxAttempts": PI_RETRY_MAX,
        "delayMs": 3000,
        "errorMessage": msg,
    }


_OVERLOADED = '503: {"message":"system cpu overloaded (current: 100.0%, threshold: 90%)"}'
_NO_CHANNEL = "503 No available channel for model gemini-3.8-flash under group default"


@pytest.mark.asyncio
async def test_overload_retry_is_logged_and_waited_out() -> None:
    """New API sheds load with 503 for minutes (#1135); Pi retries, the run lives."""
    events: list[tuple[str, dict[str, Any]]] = []
    finish = _finish()
    transport = FakeTransport(
        scripted=[*finish[:2], _retry_start(_OVERLOADED), _retry_start(_OVERLOADED, 2), *finish[2:]],
        assistant_text="已补齐 a.md。",
    )
    result = await _run(transport, events)
    assert result.status == "succeeded", result.error
    retries = [p for k, p in events if k == "model.retry"]
    assert [p["attempt"] for p in retries] == [1, 2]
    assert retries[0]["max_retries"] == PI_RETRY_MAX
    assert "overloaded" in retries[0]["error"]
    assert not any(k == "run.error" for k, _ in events)


@pytest.mark.asyncio
async def test_dead_channel_fails_over_without_waiting_out_retries() -> None:
    """No channel for the model: retrying cannot help, hand over to brain-HA at once."""
    from pico_orchestrator.brain_ha import should_failover

    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(scripted=[*_finish()[:2], _retry_start(_NO_CHANNEL)])
    result = await _run(transport, events)
    assert result.status == "failed"
    assert should_failover(result)
    assert any(c.get("type") == "abort" for c in transport.sent)
    fail = [p for k, p in events if k == "run.error"]
    assert fail[-1]["code"] == "model.unconfigured"


@pytest.mark.asyncio
async def test_dead_channel_after_output_keeps_retrying() -> None:
    """Mid-task there is no failover (the teacher saw output); let Pi keep trying."""
    events: list[tuple[str, dict[str, Any]]] = []
    finish = _finish()
    transport = FakeTransport(
        scripted=[*finish[:2], *_write_events(), _retry_start(_NO_CHANNEL), *finish[2:]],
        assistant_text="已补齐 a.md。",
    )
    result = await _run(transport, events)
    assert result.status == "succeeded", result.error
    assert not any(c.get("type") == "abort" for c in transport.sent)


@pytest.mark.asyncio
async def test_other_errors_before_output_keep_old_budget() -> None:
    """A 5xx that is not load shedding still fails over after Pi's old 5 tries."""
    from pico_orchestrator.brain_ha import should_failover
    from pico_orchestrator.true_pi.events import PRE_OUTPUT_RETRIES

    err = "upstream error: do request failed"
    retries = [_retry_start(err, n) for n in range(1, PRE_OUTPUT_RETRIES + 2)]
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(scripted=[*_finish()[:2], *retries])
    result = await _run(transport, events)
    assert result.status == "failed" and should_failover(result)
    assert len([k for k, _ in events if k == "model.retry"]) == PRE_OUTPUT_RETRIES + 1

    many = [_retry_start(_OVERLOADED, n) for n in range(1, PRE_OUTPUT_RETRIES + 3)]
    finish = _finish()
    transport = FakeTransport(scripted=[*finish[:2], *many, *finish[2:]], assistant_text="ok")
    assert (await _run(transport, [])).status == "succeeded"


@pytest.mark.asyncio
async def test_retry_backoff_does_not_trip_deep_lane_fuse() -> None:
    """Waiting out a 503 is not an empty loop: the fuse clock moves past the backoff."""
    import time

    events: list[tuple[str, dict[str, Any]]] = []
    wait = dict(_retry_start(_OVERLOADED), delayMs=1500)
    transport = FakeTransport(scripted=[*_finish()[:2], wait])

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    t0 = time.monotonic()
    result = await run_true_pi_agent(
        prompt="深度任务",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=30, thinking_on=True, no_progress_seconds=1),
        transport=transport,
        run_id="fuse-t",
    )
    assert result.status == "failed"
    assert [p["code"] for k, p in events if k == "run.error"] == ["pi.no_progress"]
    assert time.monotonic() - t0 >= 2.4


async def _run_toolless(transport: FakeTransport, events: list[tuple[str, dict[str, Any]]]):
    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    return await run_true_pi_agent(
        prompt='转写，只回 {"text": ...}',
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=30, allowed_tools=[]),
        transport=transport,
        run_id="toolless-t",
    )


@pytest.mark.asyncio
async def test_toolless_run_is_not_resumed() -> None:
    """#1195: allowed_tools=[] is one answer; a cut stream fails, no 36 resends."""
    upstream.note_upstream_error("toolless-t", 500, "Database error")
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=_error_after_work(), scripted_after_prompt=[_finish()], assistant_text=""
    )
    result = await _run_toolless(transport, events)
    assert result.status == "failed"
    assert _CUT in str(result.error)
    assert len(_prompts(transport)) == 1
    assert not any(k == "run.resume" for k, _ in events)


@pytest.mark.asyncio
async def test_toolless_wall_fails_as_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1195: the toolless wall is a timeout failure, not a teacher pause note."""
    import pico_orchestrator.true_pi.runtime as rt

    monkeypatch.setattr(rt, "TOOLLESS_MAX_SECONDS", 1)
    events: list[tuple[str, dict[str, Any]]] = []
    transport = FakeTransport(
        scripted=[{"type": "agent_start"}, {"type": "turn_start"}], assistant_text=""
    )
    result = await _run_toolless(transport, events)
    assert result.status == "failed"
    assert "timeout" in str(result.error)
    assert not any(p.get("code") == "wall.stop" for k, p in events if k == "run.status")


_INTERIM = "我先整理材料，再继续生成报告。"
_RECOVERED = "核对完成。"


def _empty_reply(
    shape: str = "turn_end", *, thinking: bool = False, start_step: bool = True
) -> list[dict[str, Any]]:
    msg = {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": "继续分析"}] if thinking else [],
        "stopReason": "stop",
    }
    history = {"role": "assistant", "content": [{"type": "text", "text": _INTERIM}]}
    return [
        {"type": "agent_start"},
        *([{"type": "turn_start"}] if start_step else []),
        *([{"type": "turn_end", "message": msg}] if shape != "messages" else []),
        *([{"type": "agent_settled"}] if shape == "agent_settled" else [
            {"type": "agent_end", "willRetry": False,
             "messages": [history, msg] if shape == "messages" else []},
        ]),
    ]


def _work_before_reply(*, commentary: bool = True) -> list[dict[str, Any]]:
    events = [{"type": "agent_start"}]
    for i, tool in enumerate(("write", "edit")):
        content = [{"type": "toolCall", "id": f"w{i}", "name": tool, "arguments": {}}]
        if commentary:
            content.insert(0, {"type": "text", "text": _INTERIM})
        msg = {"role": "assistant", "content": content, "stopReason": "toolUse"}
        events.extend([
            {"type": "turn_start"},
            {"type": "message_end", "message": msg},
            {"type": "tool_execution_start", "toolName": tool, "toolCallId": f"w{i}"},
            {"type": "tool_execution_end", "toolName": tool, "toolCallId": f"w{i}",
             "result": {"content": [{"type": "text", "text": "ok"}]}},
            {"type": "turn_end", "message": msg},
        ])
    return events


@pytest.fixture
def empty_reply_workspace(monkeypatch):
    from pico_orchestrator.true_pi import runner

    land = AsyncMock(return_value=[])
    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={}))
    monkeypatch.setattr(runner, "land_outputs", land)
    return land


def _assert_empty_failure(result, events, transport, attempts: int) -> None:
    assert result.status == "failed"
    assert result.code == "pi.empty_response"
    assert result.error and "empty model response" in result.error
    assert result.final_text == ""
    resumes = [p for k, p in events if k == "run.resume"]
    assert [p["attempt"] for p in resumes] == list(range(1, attempts + 1))
    assert all(p["max"] == resume_max() for p in resumes)
    assert all(p["reason"] not in {"api.restart", "self_check"} for p in resumes)
    assert len(_prompts(transport)) == attempts + 1
    assert not [p for k, p in events if k == "message.delta"]
    assert "succeeded" not in [p["status"] for k, p in events if k == "run.status"]
    error, = [p for k, p in events if k == "run.error"]
    assert error["code"] == "pi.empty_response" and error["error"]
    assert any("\u4e00" <= char <= "\u9fff" for char in error["user_message"])


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["turn_end", "messages", "agent_settled"])
@pytest.mark.parametrize("start_step", [True, False])
async def test_cap3_empty_reply_exhausts_three_resumes(
    monkeypatch, empty_reply_workspace, shape, start_step
) -> None:
    monkeypatch.delenv("PICO_RUN_RESUME_MAX", raising=False)
    assert resume_max() == 3
    empty = _empty_reply(shape, start_step=start_step)
    transport = FakeTransport(
        scripted=[*_work_before_reply(), *empty],
        scripted_after_prompt=[empty, empty, empty],
        assistant_text=_INTERIM,
        # Would demand a self-check round if stale commentary reached that path.
        bash_outputs=[json.dumps({"files": [{"name": "bad.docx", "ext": ".docx",
                                           "error": "BadZipFile"}], "names": []})],
    )
    transport.runner = SimpleNamespace(key="ws-key")
    events = []
    result = await _run(transport, events)
    _assert_empty_failure(result, events, transport, 3)
    assert upstream.run_state("resume-t").spare == upstream.RUN_SPARE - 3
    assert not [c for c in transport.sent if c["type"] == "bash"]
    empty_reply_workspace.assert_awaited_once()


@pytest.mark.asyncio
async def test_df1_empty_reply_recovers_with_new_final_text(monkeypatch) -> None:
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "3")
    finish = _finish()
    finish[2]["message"]["content"][0]["text"] = _RECOVERED
    empty = _empty_reply()
    transport = FakeTransport(
        scripted=[*_work_before_reply(), *empty],
        scripted_after_prompt=[empty, finish], assistant_text=_INTERIM,
    )
    events = []
    result = await _run(transport, events)
    assert result.status == "succeeded", result.error
    assert result.final_text == _RECOVERED
    assert [p["attempt"] for k, p in events if k == "run.resume"] == [1, 2]
    assert [p["text"] for k, p in events if k == "message.delta"] == [_RECOVERED]
    assert not [p for k, p in events if k == "run.error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("commentary", [True, False])
async def test_tool_turns_then_short_final_answer_do_not_resume(commentary) -> None:
    finish = _finish()
    finish[2]["message"]["content"][0]["text"] = "好。"
    transport = FakeTransport(
        scripted=[*_work_before_reply(commentary=commentary), *finish], assistant_text="",
    )
    events = []
    result = await _run(transport, events)
    assert result.status == "succeeded", result.error
    assert result.final_text == "好。"
    assert not [p for k, p in events if k == "run.resume"]


@pytest.mark.asyncio
async def test_thinking_only_last_turn_is_empty(monkeypatch) -> None:
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "0")
    transport = FakeTransport(
        scripted=[*_work_before_reply(), *_empty_reply(thinking=True)], assistant_text="",
    )
    events = []
    result = await _run(transport, events)
    _assert_empty_failure(result, events, transport, 0)


@pytest.mark.asyncio
async def test_empty_reply_exhaustion_salvages_saved_file(
    monkeypatch, empty_reply_workspace, tmp_path
) -> None:
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "3")
    saved = tmp_path / "draft.md"
    saved.write_text("报告初稿", encoding="utf-8")

    async def land(**kwargs):
        assert kwargs["key"] == "ws-key"
        assert saved.read_text(encoding="utf-8") == "报告初稿"
        return [("workspace_output", {"artifact_id": "draft", "title": saved.name})]

    empty_reply_workspace.side_effect = land
    empty = _empty_reply()
    transport = FakeTransport(
        scripted=[*_work_before_reply(), *empty],
        scripted_after_prompt=[empty, empty, empty], assistant_text="",
    )
    transport.runner = SimpleNamespace(key="ws-key")
    events = []
    result = await _run(transport, events)
    _assert_empty_failure(result, events, transport, 3)
    empty_reply_workspace.assert_awaited_once()
    landed, = [p for k, p in events if k == "tool.result" and p["tool"] == "workspace_output"]
    assert landed["ok"] and json.loads(landed["result"])["artifact_id"] == "draft"
    assert events.index(("tool.result", landed)) < next(
        i for i, (k, _) in enumerate(events) if k == "run.error"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["resume_off", "personal", "toolless"])
async def test_empty_reply_with_zero_resume_budget_fails(monkeypatch, mode) -> None:
    from pico_orchestrator.provider import ProviderConfig, personal_provider_scope

    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "0" if mode == "resume_off" else "3")
    work = _work_before_reply() if mode != "toolless" else [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": _INTERIM}],
        }},
    ]
    transport = FakeTransport(
        scripted=[*work, *_empty_reply()], assistant_text=_INTERIM,
    )
    events = []
    if mode == "personal":
        provider = ProviderConfig("personal", "test-key", "https://teacher.example/v1", "custom")
        with personal_provider_scope(provider):
            result = await _run(transport, events)
    elif mode == "toolless":
        result = await _run_toolless(transport, events)
    else:
        result = await _run(transport, events)
    _assert_empty_failure(result, events, transport, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0, 3])
@pytest.mark.parametrize("shape", ["turn_end", "messages"])
async def test_plan_empty_then_execute_final_answer_needs_no_resume(monkeypatch, budget, shape):
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", str(budget))
    finish = _finish()
    finish[2]["message"]["content"][0]["text"] = _RECOVERED
    transport = FakeTransport(
        scripted=[*_empty_reply(shape), *finish],
        scripted_after_prompt=[finish], assistant_text="",
    )
    transport.plan_flag = True
    transport.plan_execute_pending = True
    events = []

    async def emit(k, p):
        events.append((k, p))

    result = await run_true_pi_agent(
        prompt="按确认的计划执行", principal=Principal(), emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(plan_on=True, min_artifacts=0, max_seconds=8), transport=transport,
    )
    assert result.status == "succeeded", result.error
    assert result.final_text == _RECOVERED
    assert not [p for k, p in events if k in {"run.resume", "run.error"}]
    assert [p["text"] for k, p in events if k == "message.delta"] == [_RECOVERED]
    assert len(_prompts(transport)) == 1
