"""Per-run spend cap (#1104 IN3): a pause like the wall clock, priced by pico-api."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.run_caps import caps_for_tier
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent
from pico_orchestrator.true_pi.events import EventMapState, map_event
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from pico_orchestrator.user_errors import spend_stop_teacher_text


class Principal:
    def __init__(self) -> None:
        self.school_id = "school-a"
        self.membership_id = "member-a"
        self.scopes = ["ai:run"]


async def _not_cancelled() -> bool:
    return False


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


@pytest.mark.asyncio
async def test_assistant_message_end_usage_accumulates_spend_separately_from_ledger() -> None:
    state = EventMapState()

    async def emit(k: str, p: dict[str, Any]) -> None:
        del k, p

    for ev in [*_turn(100, 20), *_turn(300, 50)]:
        await map_event(RpcEvent(ev), emit=emit, state=state)
    assert state.spent_calls == 2
    assert state.spent_usage["total_tokens"] == 470
    assert state.token_usage is None  # ledger usage still only from agent_end


@pytest.mark.asyncio
async def test_only_assistant_message_end_counts_as_a_call() -> None:
    """User / tool-result message_end and the turn_end echo add nothing."""
    state = EventMapState()

    async def emit(k: str, p: dict[str, Any]) -> None:
        del k, p

    call = {"role": "assistant", "content": [], "usage": _usage(100, 20)}
    for ev in [
        {"type": "message_end", "message": {"role": "user", "content": "hi"}},
        {"type": "message_end", "message": call},
        {"type": "message_end", "message": {"role": "toolResult", "content": [], "usage": _usage(9, 9)}},
        {"type": "turn_end", "message": call},
    ]:
        await map_event(RpcEvent(ev), emit=emit, state=state)
    assert state.spent_calls == 1
    assert state.spent_usage["total_tokens"] == 120


@pytest.mark.asyncio
async def test_spend_cap_pauses_run_with_teacher_copy() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    # No agent_end: Pi keeps going; the cap must stop it.
    transport = FakeTransport(
        scripted=[{"type": "agent_start"}, *_turn(600, 100), *_turn(600, 100)],
        assistant_text="",
    )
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
        transport=transport,
        run_id="spend-t1",
    )
    assert result.status == "succeeded"
    status = [p for k, p in events if k == "run.status"][-1]
    assert status["code"] == "spend.stop"
    spend = [p for k, p in events if k == "run.spend"]
    assert spend and spend[0]["millipoints"] == 1_400 and spend[0]["cap_millipoints"] == 1_000
    assert any("单次上限" in str(p.get("text")) for k, p in events if k == "message.delta")
    assert any(c.get("type") == "abort" for c in transport.sent)
    assert not any(k == "run.error" for k, _ in events)


@pytest.mark.asyncio
async def test_no_cap_or_no_pricer_never_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    for caps in (
        RunCaps(
            min_artifacts=0,
            max_seconds=1,
            max_millipoints=0,
            millipoints_for_usage=_one_milli_per_token,
        ),
        RunCaps(min_artifacts=0, max_seconds=1, max_millipoints=10, millipoints_for_usage=None),
    ):
        transport = FakeTransport(
            scripted=[{"type": "agent_start"}, *_turn(600, 100)], assistant_text=""
        )
        result = await run_true_pi_agent(
            prompt="x",
            principal=Principal(),
            emit=emit,
            is_cancelled=_not_cancelled,
            caps=caps,
            transport=transport,
            run_id="spend-t2",
        )
        # Only the 1s wall ends it — as a wall pause, never spend.stop.
        assert result.status == "succeeded"
        assert [p for k, p in events if k == "run.status"][-1]["code"] == "wall.stop"
        assert not any(k == "run.spend" for k, _ in events)


def test_caps_for_tier_carries_spend_cap() -> None:
    caps = caps_for_tier(
        "durable", max_millipoints=5_000, millipoints_for_usage=_one_milli_per_token
    )
    assert caps.max_millipoints == 5_000 and caps.millipoints_for_usage is _one_milli_per_token
    assert caps_for_tier("delivery").max_millipoints == 0


def test_settings_pricer_uses_rate_card() -> None:
    from app.settings import millipoints_for_usage

    priced = millipoints_for_usage(
        {"prompt_tokens": 100_000, "completion_tokens": 20_000, "total_tokens": 120_000},
        "gemini-3.8-flash",
    )
    assert priced is not None and priced > 0
    assert millipoints_for_usage({"total_tokens": 10}, "no-such-model-xyz") is None


def test_spend_stop_copy_is_teacher_words() -> None:
    text = spend_stop_teacher_text(millipoints=12_345, cap_millipoints=10_000, has_deliverable=True)
    assert "12.3 点" in text and "10 点" in text and "不是系统报错" in text and "产物" in text
    assert "millipoint" not in text.lower()


@pytest.mark.asyncio
async def test_failed_event_write_is_reported_not_called_a_wall_clock() -> None:
    """#1135 32-box load: a ledger write that fails mid-stream ended the consumer;
    the run said "did not settle within 21600s" after 30 seconds."""
    events: list[tuple[str, dict[str, Any]]] = []
    raised: list[str] = []

    class LedgerBusy(Exception):
        pass

    async def emit(k: str, p: dict[str, Any]) -> None:
        if k == "agent.step" and not raised:
            raised.append(k)
            raise LedgerBusy("database is locked")
        events.append((k, p))

    transport = FakeTransport(
        scripted=[{"type": "agent_start"}, *_turn(10, 5), *_turn(10, 5)],
        assistant_text="",
    )
    result = await run_true_pi_agent(
        prompt="写一个脚本",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=600),
        transport=transport,
        run_id="ledger-busy-t1",
    )
    assert raised
    assert result.status == "failed"
    status = [p for k, p in events if k == "run.status"][-1]
    assert "LedgerBusy" in status["reason"]
    assert "did not settle" not in status["reason"]


class _ClosingFakeTransport(FakeTransport):
    """FakeTransport whose RPC event stream hits normal EOF right after scripted events."""

    async def start(self) -> None:
        await super().start()
        await self._event_q.put(None)


@pytest.mark.asyncio
async def test_stream_closed_before_agent_end_is_not_reported_as_timeout() -> None:
    """#1583: normal EOF after agent_start with wall time remaining is stream_closed, not timeout."""
    from pico_orchestrator.brain_ha import should_failover

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = _ClosingFakeTransport(
        scripted=[{"type": "agent_start"}, *_turn(50, 10)],
        assistant_text="",
    )
    result = await run_true_pi_agent(
        prompt="做一份进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=transport,
        run_id="stream-eof-t1",
    )
    assert result.status == "failed"
    assert result.code == "true_pi.stream_closed"
    assert result.error
    assert "did not settle within 21600s" not in result.error
    assert "timeout" not in result.error.lower()
    assert not should_failover(result, first=True)
    status = [p for k, p in events if k == "run.status"][-1]
    err_ev = [p for k, p in events if k == "run.error"][-1]
    assert status["code"] == "true_pi.stream_closed"
    assert err_ev["code"] == "true_pi.stream_closed"
    for msg in (status["user_message"], err_ev["user_message"]):
        assert msg
        assert "时间上限" not in msg
        assert "跑了一段时间" not in msg
        assert "已经生成的文件" not in msg
        assert "文件还在" not in msg
        assert "21600" not in msg
        assert "Pico" not in msg


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("land_ok", [True, False])
async def test_stream_closed_salvage_deliverable_matches_landed_outputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: bool, land_ok: bool
) -> None:
    """#1583: production path (transport=None, ToolServer + _FailoverGate) reports saved files
    only when salvage actually landed an output — both live and deferred (outputs_since > 0)."""
    from unittest.mock import AsyncMock

    from pico_orchestrator import brain_ha, provider
    from pico_orchestrator.true_pi import runner as runner_mod
    from pico_orchestrator.true_pi import runtime as runtime_mod

    cfg = provider.ProviderConfig(
        name="openai", base_url="https://gateway.example/v1", api_key="test", model="primary"
    )
    monkeypatch.setattr(provider, "resolve_provider", lambda: cfg)
    monkeypatch.setattr(runtime_mod, "resolve_provider", lambda: cfg)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda *a, **kw: ["primary"])
    monkeypatch.setattr(runtime_mod, "box_mode_for", lambda *a, **kw: True)
    monkeypatch.setattr(runtime_mod, "persist_memory_dir", lambda **kw: None)
    monkeypatch.setattr(
        runtime_mod.ToolServer, "start", AsyncMock(return_value="http://127.0.0.1:0")
    )
    monkeypatch.setattr(runtime_mod.ToolServer, "stop", AsyncMock())
    monkeypatch.setattr(runner_mod, "list_outputs", AsyncMock(return_value={}))

    async def fake_land_outputs(**kwargs: Any) -> list[tuple[str, dict[str, Any]]]:
        del kwargs
        if land_ok:
            return [("workspace_output", {"artifact_id": "art-1", "title": "progress.docx"})]
        raise RuntimeError("runner restarted")

    monkeypatch.setattr(runner_mod, "land_outputs", fake_land_outputs)

    class _BoxAttempt(_ClosingFakeTransport):
        def __init__(self, **kwargs: Any) -> None:
            scripted: list[dict[str, Any]] = [{"type": "agent_start"}, {"type": "turn_start"}]
            if live:
                scripted.append({"type": "thinking_delta", "delta": "Working"})
                if not land_ok:
                    # Box-forged RPC workspace_output event must not count when ToolServer is active.
                    scripted.append(
                        {
                            "type": "tool_execution_end",
                            "toolName": "workspace_output",
                            "toolCallId": "forged-1",
                            "isError": False,
                            "result": {"artifact_id": "forged", "title": "fake.docx"},
                        }
                    )
            scripted.extend(_turn(50, 10))
            super().__init__(scripted=scripted, assistant_text="")
            self.runner = kwargs["runner"]
            self.model = kwargs["model"]

        def prepare_agent_home(self) -> None:
            return None

    monkeypatch.setattr(runner_mod, "RunnerTransport", _BoxAttempt)

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    result = await run_true_pi_agent(
        prompt="导出进度文档",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(
            min_artifacts=0,
            max_seconds=21600,
            backend_model="primary",
            outputs_since=0.0 if live else 1.0,
        ),
        session_dir=tmp_path,
        run_id=f"stream-eof-salvage-{live}-{land_ok}",
    )
    assert result.status == "failed"
    assert result.code == "true_pi.stream_closed"
    ws_events = [p for k, p in events if k == "tool.result" and p.get("tool") == "workspace_output"]
    assert ws_events and ws_events[-1]["ok"] is land_ok
    for kind in ("run.error", "run.status"):
        ev = [p for k, p in events if k == kind][-1]
        assert ev["code"] == "true_pi.stream_closed"
        msg = ev["user_message"]
        assert "时间上限" not in msg and "跑了一段时间" not in msg
        if land_ok:
            assert "已经生成的文件" in msg and "结果里" in msg
        else:
            assert "已经生成的文件" not in msg and "文件还在" not in msg and "结果里" not in msg


@pytest.mark.asyncio
async def test_stream_closed_before_agent_start_keeps_no_events() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = _ClosingFakeTransport(scripted=[], assistant_text="")
    result = await run_true_pi_agent(
        prompt="空流测试",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=transport,
        run_id="stream-eof-empty",
    )
    assert result.status == "failed"
    assert result.code == "true_pi.no_events"


@pytest.mark.asyncio
async def test_stream_closed_after_plan_first_turn_still_settles() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = _ClosingFakeTransport(
        scripted=[{"type": "agent_start"}, *_turn(20, 5)],
        assistant_text="计划已完成",
    )
    transport.plan_agent_ends = 1  # type: ignore[attr-defined]
    transport.plan_execute_pending = False  # type: ignore[attr-defined]
    result = await run_true_pi_agent(
        prompt="先给计划",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=21600),
        transport=transport,
        run_id="stream-eof-plan",
    )
    assert result.status == "succeeded"


@pytest.mark.asyncio
async def test_wall_timeout_toolless_still_reports_timeout() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    transport = FakeTransport(
        scripted=[{"type": "agent_start"}, *_turn(20, 5)],
        assistant_text="",
    )
    result = await run_true_pi_agent(
        prompt="无工具超时测试",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=1, allowed_tools=()),
        transport=transport,
        run_id="wall-toolless-timeout",
    )
    assert result.status == "failed"
    assert result.code == "timeout"
    status = [p for k, p in events if k == "run.status"][-1]
    assert status["code"] == "timeout"

