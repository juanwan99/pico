"""Fail-closed: Pi/OpenAI turn errors and empty answers must not succeed blank.

Live 2026-08-29 session 1758d5df…: first turn stopReason=error
「The usage limit has been reached」 with content=[] was painted succeeded
+ empty bubble. Second turn had text but only at settle (● while waiting).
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
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent
from pico_orchestrator.true_pi.events import (
    EventMapState,
    assistant_turn_error,
    map_event,
)
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from pico_orchestrator.user_errors import user_message_for_error

_USAGE_LIMIT = "The usage limit has been reached"


class Principal:
    def __init__(self, school_id: str = "school-a", membership_id: str = "member-a") -> None:
        self.school_id = school_id
        self.membership_id = membership_id
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


def _usage_limit_assistant() -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [],
        "api": "openai-responses",
        "provider": "openai",
        "model": "gpt-5.6-sol",
        "usage": {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "totalTokens": 0,
        },
        "stopReason": "error",
        "errorMessage": _USAGE_LIMIT,
    }


def test_assistant_turn_error_reads_live_usage_limit_shape() -> None:
    err = assistant_turn_error(_usage_limit_assistant())
    assert "usage limit" in err.lower()
    assert assistant_turn_error({"role": "assistant", "content": [], "stopReason": "stop"}) == ""
    nested = assistant_turn_error({"type": "message", "message": _usage_limit_assistant()})
    assert "usage limit" in nested.lower()


def test_usage_limit_and_empty_response_are_human_chinese() -> None:
    limit = user_message_for_error(_USAGE_LIMIT, code="model.usage_limit")
    assert "稍后" in limit
    assert "usage limit" not in limit.lower()
    empty = user_message_for_error(
        "Pi agent received empty model response", code="pi.empty_response"
    )
    assert "可见回复" in empty or "再试" in empty
    assert "empty model" not in empty.lower()


@pytest.mark.asyncio
async def test_map_event_usage_limit_sets_provider_error() -> None:
    state = EventMapState()
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    await map_event(
        RpcEvent({"type": "message_end", "message": _usage_limit_assistant()}),
        emit=emit,
        state=state,
    )
    assert state.provider_error is not None
    assert "usage limit" in state.provider_error.lower()
    assert state.final_parts == []


@pytest.mark.asyncio
async def test_map_event_session_message_type_also_captures_error() -> None:
    state = EventMapState()

    async def emit(k: str, p: dict[str, Any]) -> None:
        del k, p

    await map_event(
        RpcEvent({"type": "message", "message": _usage_limit_assistant()}),
        emit=emit,
        state=state,
    )
    assert state.provider_error is not None


@pytest.mark.asyncio
async def test_usage_limit_run_fails_with_human_copy_not_blank_success() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "message_end", "message": _usage_limit_assistant()},
            {
                "type": "turn_end",
                "message": _usage_limit_assistant(),
            },
            {"type": "agent_end", "willRetry": False},
        ],
        assistant_text="",
    )
    result = await run_true_pi_agent(
        prompt="帮我做一个展示页  你知道什么是展示页吗",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=8),
        transport=transport,
    )
    assert result.status == "failed"
    assert result.final_text == ""
    assert "usage limit" in (result.error or "").lower()
    statuses = [p.get("status") for k, p in events if k == "run.status"]
    assert "succeeded" not in statuses
    assert "failed" in statuses
    human = user_message_for_error(result.error, code="model.usage_limit")
    assert "稍后" in human
    deltas = [p.get("text") for k, p in events if k == "message.delta"]
    assert deltas == []


@pytest.mark.asyncio
async def test_empty_stop_without_error_is_empty_response_not_success() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [],
                    "stopReason": "stop",
                },
            },
            {"type": "agent_end", "willRetry": False},
        ],
        assistant_text="",
    )
    result = await run_true_pi_agent(
        prompt="？",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=8),
        transport=transport,
    )
    assert result.status == "failed"
    assert "empty" in (result.error or "").lower()
    assert "succeeded" not in [p.get("status") for k, p in events if k == "run.status"]


@pytest.mark.asyncio
async def test_upstream_error_still_delivers_saved_workspace_files(monkeypatch) -> None:
    """Live LT3 2026-09-29: 20-slide pptx saved, then the stream died → 0 files."""
    from types import SimpleNamespace

    from pico_orchestrator.true_pi import runner

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    async def fake_list(_key: Any) -> dict[str, Any]:
        return {}

    landed_calls: list[Any] = []

    async def fake_land(**kw: Any) -> list[tuple[str, dict[str, Any]]]:
        landed_calls.append(kw)
        return [("workspace_output", {"artifact_id": "a1", "title": "家长说明会.pptx"})]

    monkeypatch.setattr(runner, "list_outputs", fake_list)
    monkeypatch.setattr(runner, "land_outputs", fake_land)
    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "message_end", "message": _usage_limit_assistant()},
            {"type": "turn_end", "message": _usage_limit_assistant()},
            {"type": "agent_end", "willRetry": False},
        ],
        assistant_text="",
    )
    transport.runner = SimpleNamespace(key="ws-key")
    result = await run_true_pi_agent(
        prompt="做 20 页 PPT",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=8),
        transport=transport,
    )
    assert result.status == "failed"
    assert len(landed_calls) == 1
    kinds = [k for k, _ in events]
    assert kinds.index("tool.result") < kinds.index("run.status", kinds.index("tool.result"))
    landed = [p for k, p in events if k == "tool.result" and p.get("tool") == "workspace_output"]
    assert landed and landed[0]["ok"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outputs_since", [0.0, 123.0])
async def test_restart_resume_lands_files_the_killed_box_wrote(monkeypatch, outputs_since) -> None:
    """#1133: a resumed run counts files written since the run first started."""
    from types import SimpleNamespace

    from pico_orchestrator.true_pi import runner

    listing = {"outputs/a.pptx": {"sha256": "s1", "mtime": 200.0}}

    async def fake_list(_key: Any) -> dict[str, Any]:
        return listing

    landed_calls: list[Any] = []

    async def fake_land(**kw: Any) -> list[tuple[str, dict[str, Any]]]:
        landed_calls.append(kw)
        return []

    async def emit(_k: str, _p: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(runner, "list_outputs", fake_list)
    monkeypatch.setattr(runner, "land_outputs", fake_land)
    # Fresh run: a box builtin wrote, so it lands. Resumed run: lands with no tool at all.
    wrote = [] if outputs_since else [
        {"type": "tool_execution_start", "toolName": "write", "toolCallId": "w1", "args": {}},
        {"type": "tool_execution_end", "toolName": "write", "toolCallId": "w1", "isError": False,
         "result": {"content": [{"type": "text", "text": "ok"}]}},
    ]
    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            *wrote,
            {"type": "message_end", "message": _answer_assistant("好了")},
            {"type": "turn_end", "message": _answer_assistant("好了")},
            {"type": "agent_end"},
        ],
        assistant_text="好了",
    )
    transport.runner = SimpleNamespace(key="ws-key")
    await run_true_pi_agent(
        prompt="继续",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=8, outputs_since=outputs_since),
        transport=transport,
    )
    assert len(landed_calls) == 1
    if outputs_since:
        assert landed_calls[0]["before"] is None
        assert landed_calls[0]["since"] == outputs_since
    else:
        assert landed_calls[0]["before"] == listing


def _stream_cut_assistant() -> dict[str, Any]:
    return {**_usage_limit_assistant(), "errorMessage": "Stream ended without finish_reason"}


def _answer_assistant(text: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stopReason": "stop",
    }


async def _run_scripted(scripted: list[dict[str, Any]]):
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    result = await run_true_pi_agent(
        prompt="做 20 页 PPT",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=8),
        transport=FakeTransport(scripted=scripted, assistant_text=""),
    )
    return result, events


@pytest.mark.asyncio
async def test_error_pi_retried_successfully_is_not_a_failure() -> None:
    """Live LT3/LT6/LT8 2026-09-29: Pi auto-retried a cut stream and finished;
    Pico still failed the run with the first error."""
    cut = _stream_cut_assistant()
    done = _answer_assistant("PPT 已做好。")
    result, events = await _run_scripted(
        [
            {"type": "agent_start"},
            {"type": "message_end", "message": cut},
            {"type": "turn_end", "message": cut},
            {"type": "agent_end", "willRetry": True, "messages": [cut]},
            {"type": "message_end", "message": done},
            {"type": "turn_end", "message": done},
            {"type": "agent_end", "willRetry": False, "messages": [done]},
        ]
    )
    assert result.status == "succeeded", result.error
    assert "failed" not in [p.get("status") for k, p in events if k == "run.status"]


@pytest.mark.asyncio
async def test_error_still_failing_after_retry_fails_the_run() -> None:
    cut = _stream_cut_assistant()
    result, _ = await _run_scripted(
        [
            {"type": "agent_start"},
            {"type": "message_end", "message": cut},
            {"type": "agent_end", "willRetry": True, "messages": [cut]},
            {"type": "message_end", "message": cut},
            {"type": "agent_end", "willRetry": False, "messages": [cut]},
            {"type": "agent_settled"},
        ]
    )
    assert result.status == "failed"
    assert "finish_reason" in (result.error or "")


@pytest.mark.asyncio
async def test_only_pico_hands_ran_no_landing_and_box_stops_after_reply(monkeypatch) -> None:
    """edu-core#5227: Pico's own tools never touch the workspace, so the reply does not wait for the box."""
    import asyncio
    from types import SimpleNamespace

    from pico_orchestrator.true_pi import runner

    async def fake_list(_key: Any) -> dict[str, Any]:
        return {}

    landed_calls: list[Any] = []

    async def fake_land(**kw: Any) -> list[tuple[str, dict[str, Any]]]:
        landed_calls.append(kw)
        return []

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    monkeypatch.setattr(runner, "list_outputs", fake_list)
    monkeypatch.setattr(runner, "land_outputs", fake_land)
    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "tool_execution_start", "toolName": "web_search", "toolCallId": "q1", "args": {}},
            {"type": "tool_execution_end", "toolName": "web_search", "toolCallId": "q1", "isError": False,
             "result": {"content": [{"type": "text", "text": "ok"}]}},
            {"type": "message_end", "message": _answer_assistant("高一共 12 个班")},
            {"type": "turn_end", "message": _answer_assistant("高一共 12 个班")},
            {"type": "agent_end"},
        ],
        assistant_text="高一共 12 个班",
    )
    transport.runner = SimpleNamespace(key="ws-key")
    result = await run_true_pi_agent(
        prompt="高一几个班",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=8, allowed_tools=["web_search"]),
        transport=transport,
    )
    assert result.status == "succeeded"
    assert landed_calls == []
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert transport._closed


@pytest.mark.asyncio
@pytest.mark.parametrize("settle", ["agent_end", "agent_settled"])
async def test_first_empty_turn_fails_without_resume_or_cached_text(settle) -> None:
    empty = {"role": "assistant", "content": [], "stopReason": "stop"}
    events = []

    async def emit(k, p):
        events.append((k, p))

    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "message_end", "message": empty},
            {"type": "turn_end", "message": empty},
            {"type": settle},
        ],
        assistant_text="上一轮缓存的回复",
    )
    result = await run_true_pi_agent(
        prompt="继续", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        transport=transport,
    )
    assert result.status == "failed" and result.code == "pi.empty_response"
    assert result.error and result.final_text == ""
    assert not [p for k, p in events if k in {"run.resume", "message.delta"}]


@pytest.mark.asyncio
async def test_empty_turn_waits_for_pi_retry_and_accepts_recovery() -> None:
    state = EventMapState(tool_calls=1, final_parts=["先整理材料。"])
    events = []

    async def emit(k, p):
        events.append((k, p))

    empty = {"role": "assistant", "content": [], "stopReason": "stop"}
    await map_event(RpcEvent({"type": "turn_end", "message": empty}), emit=emit, state=state)
    assert not state.provider_error and not state.settled
    await map_event(
        RpcEvent({"type": "agent_end", "willRetry": True, "messages": [empty]}),
        emit=emit, state=state,
    )
    assert not state.provider_error and not state.settled
    done = _answer_assistant("完成。")
    await map_event(RpcEvent({"type": "turn_end", "message": done}), emit=emit, state=state)
    await map_event(
        RpcEvent({"type": "agent_end", "willRetry": False, "messages": [empty, done]}),
        emit=emit, state=state,
    )
    assert state.settled and state.provider_error is None
    assert state.final_parts[-1] == "完成。"


@pytest.mark.asyncio
@pytest.mark.parametrize("settle", ["agent_end", "agent_settled"])
@pytest.mark.parametrize("tool_only", [False, True])
@pytest.mark.parametrize("explicit_error", [False, True])
async def test_later_turn_clears_only_recovered_empty_error(
    settle, tool_only, explicit_error
) -> None:
    state = EventMapState()

    async def emit(_k, _p):
        return None

    empty = _usage_limit_assistant() if explicit_error else {
        "role": "assistant", "content": [], "stopReason": "stop",
    }
    await map_event(RpcEvent({"type": "turn_end", "message": empty}), emit=emit, state=state)
    await map_event(RpcEvent({"type": settle}), emit=emit, state=state)
    assert state.provider_error
    state.settled = False  # Plan-mode holds the first end while Execute follows.
    done = _answer_assistant("完成。")
    if tool_only:
        done["content"] = [{"type": "toolCall", "id": "w1", "name": "write", "arguments": {}}]
    await map_event(RpcEvent({"type": "message_end", "message": done}), emit=emit, state=state)
    await map_event(
        RpcEvent({"type": settle, "messages": [empty, done]}), emit=emit, state=state,
    )
    assert state.settled
    assert state.provider_error == (_USAGE_LIMIT if explicit_error else None)
