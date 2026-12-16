"""#1662: independent stop evidence on cancel/wall/spend exits only."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator import upstream
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.runtime import run_true_pi_agent


class Principal:
    school_id = "school-a"
    membership_id = "member-a"
    scopes: ClassVar[list[str]] = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


async def _always_cancelled() -> bool:
    return True


def _usage(inp: int, out: int) -> dict[str, Any]:
    return {"input": inp, "output": out, "cacheRead": 0, "cacheWrite": 0, "totalTokens": inp + out}


def _turn(inp: int, out: int) -> list[dict[str, Any]]:
    msg = {
        "role": "assistant",
        "content": [{"type": "text", "text": "…"}],
        "usage": _usage(inp, out),
    }
    return [
        {"type": "turn_start"},
        {"type": "message_end", "message": msg},
        {"type": "turn_end", "message": msg},
    ]


def _one_milli_per_token(usage: dict[str, Any], model: str) -> int | None:
    assert model
    return int(usage.get("total_tokens") or 0)


def _record(run_id: str, outcome: str, *, status: int | None = None) -> None:
    rec = upstream.start_llm_request(run_id)
    assert rec is not None
    upstream.finish_llm_request(rec, outcome, status=status)


@pytest.mark.asyncio
async def test_cancel_exit_emits_request_ledger_and_skips_run_timing() -> None:
    upstream.reset()
    run_id = "stop-cancel-1"
    _record(run_id, "ok", status=200)
    _record(run_id, "http", status=429)
    _record(run_id, "http", status=504)
    _record(run_id, "cancelled")
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="长任务",
        principal=Principal(),
        emit=emit,
        is_cancelled=_always_cancelled,
        caps=RunCaps(max_seconds=30),
        transport=FakeTransport(scripted=[], assistant_text=""),
        run_id=run_id,
    )
    assert result.status == "cancelled"
    evidence = [p for k, p in events if k == "run.stop_evidence"]
    assert len(evidence) == 1
    payload = evidence[0]
    assert payload["kind"] == "cancel" and isinstance(payload["at"], float)
    assert payload["request_count"] == 4
    assert [(r["outcome"], r["status"]) for r in payload["requests"]] == [
        ("ok", 200), ("http", 429), ("http", 504), ("cancelled", None),
    ]
    assert all(isinstance(r["at"], float) and isinstance(r["mono"], float) for r in payload["requests"])
    assert not any(k == "run.timing" for k, _ in events)


@pytest.mark.asyncio
async def test_spend_pause_emits_evidence_before_stop_status() -> None:
    upstream.reset()
    run_id = "stop-spend-1"
    _record(run_id, "ok", status=200)
    _record(run_id, "http", status=429)
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="做一份长报告",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(
            min_artifacts=0,
            max_seconds=10,
            backend_model="gemini-3.8-flash",
            max_millipoints=1_000,
            millipoints_for_usage=_one_milli_per_token,
        ),
        transport=FakeTransport(
            scripted=[{"type": "agent_start"}, *_turn(600, 100), *_turn(600, 100)],
            assistant_text="",
        ),
        run_id=run_id,
    )
    assert result.status == "succeeded"
    kinds = [k for k, _ in events]
    assert kinds.count("run.stop_evidence") == 1
    payload = dict(events)["run.stop_evidence"]
    assert payload["kind"] == "spend" and isinstance(payload["at"], float)
    assert payload["request_count"] == 2
    assert [r["status"] for r in payload["requests"]] == [200, 429]
    assert kinds.index("run.stop_evidence") < kinds.index("run.spend")
    assert kinds.index("run.stop_evidence") < max(i for i, k in enumerate(kinds) if k == "run.status")
    assert "run.timing" not in kinds


@pytest.mark.asyncio
async def test_wall_pause_emits_evidence_and_success_sequence_stays_unchanged() -> None:
    upstream.reset()
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    wall_id = "stop-wall-1"
    _record(wall_id, "cancelled")
    result = await run_true_pi_agent(
        prompt="hang",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(max_seconds=1, max_steps=2),
        transport=FakeTransport(scripted=[{"type": "agent_start"}], assistant_text=""),
        run_id=wall_id,
    )
    assert result.status == "succeeded"
    wall = [p for k, p in events if k == "run.stop_evidence"]
    assert len(wall) == 1 and wall[0]["kind"] == "wall"
    assert wall[0]["requests"][0]["outcome"] == "cancelled"
    assert not any(k == "run.timing" for k, _ in events)

    ok_events: list[tuple[str, dict[str, Any]]] = []

    async def emit_ok(kind: str, payload: dict[str, Any]) -> None:
        ok_events.append((kind, payload))

    reply = {"role": "assistant", "content": [{"type": "text", "text": "好"}]}
    transport = FakeTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "message_end", "message": reply},
            {"type": "turn_end", "message": reply, "toolResults": []},
            {"type": "agent_end", "willRetry": False, "messages": [reply]},
        ],
        assistant_text="好",
    )
    ok = await run_true_pi_agent(
        prompt="你好",
        principal=Principal(),
        emit=emit_ok,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=30, max_steps=4),
        transport=transport,
        run_id="stop-ok-1",
    )
    assert ok.status == "succeeded"
    ok_kinds = [k for k, _ in ok_events]
    assert "run.stop_evidence" not in ok_kinds
    assert "run.timing" in ok_kinds
    assert ok_kinds.index("run.timing") < max(i for i, k in enumerate(ok_kinds) if k == "run.status")


@pytest.mark.asyncio
async def test_failed_exit_has_no_stop_evidence() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="交付",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=1, max_seconds=30, max_steps=4),
        transport=FakeTransport(
            scripted=[
                {"type": "agent_start"},
                {"type": "agent_settled"},
            ],
            assistant_text="",
        ),
        run_id="stop-failed-1",
    )
    assert result.status == "failed"
    assert not any(k == "run.stop_evidence" for k, _ in events)


@pytest.mark.asyncio
async def test_toolless_wall_timeout_failure_emits_no_stop_evidence() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="转写",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=1, allowed_tools=()),
        transport=FakeTransport(
            scripted=[{"type": "agent_start"}, {"type": "turn_start"}],
            assistant_text="",
        ),
        run_id="stop-toolless-timeout-1",
    )
    assert result.status == "failed" and result.code == "timeout"
    kinds = [k for k, _ in events]
    assert "run.stop_evidence" not in kinds
    assert kinds[-2:] == ["run.error", "run.status"]
    assert events[-1][1]["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("settled", [False, True])
async def test_wall_trigger_during_prompt_precedes_late_429(monkeypatch, settled):
    import asyncio
    from importlib import import_module
    from types import SimpleNamespace

    from pico_orchestrator.true_pi import runtime

    fired = asyncio.Event()
    waiting = asyncio.Event()
    now = [100.0]
    run_id = "watcher-during-prompt"
    events = {}

    def expired(*_):
        if not waiting.is_set():
            return False
        fired.set()
        return True

    class LateAck(FakeTransport):
        async def send(self, command):
            if command["type"] == "prompt":
                waiting.set()
                await asyncio.wait_for(fired.wait(), timeout=2)
                now[0] = 101.0
                _record(run_id, "http", status=429)
            await super().send(command)

    async def emit(kind, payload):
        events[kind] = payload

    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(upstream, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(import_module("pico_orchestrator.run_caps"), "wall_expired", expired)
    await run_true_pi_agent(
        prompt="长任务", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=RunCaps(max_seconds=10), run_id=run_id,
        transport=LateAck(scripted=[{"type": "agent_start"}, {"type": "agent_settled"}] if settled else []),
    )
    stop = events["run.stop_evidence"]
    assert stop["kind"] == "wall"
    assert stop["at"] == 100 < stop["requests"][0]["at"]
