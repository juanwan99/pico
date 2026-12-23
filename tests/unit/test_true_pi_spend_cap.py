"""Per-run spend cap (#1104 IN3): a pause like the wall clock, priced by pico-api."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.settings import millipoints_for_usage, tool_millipoints_for_run
from app.usage_ledger import record_usage_event, run_tool_millipoints
from pico_orchestrator.run_caps import caps_for_tier
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent, TruePiClientError
from pico_orchestrator.true_pi.events import EventMapState, map_event
from pico_orchestrator.true_pi.runtime import LIMIT_WARN_STEER, run_true_pi_agent
from pico_orchestrator.true_pi.tool_server import ToolServer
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


class _LimitWarnTransport(FakeTransport):
    """Emits the next turn only after the 80% steer went out (or on demand)."""

    def __init__(self, turns: list[tuple[int, int]], *, finish_after: float | None = None):
        super().__init__(scripted=[{"type": "agent_start"}, *_turn(*turns[0])], assistant_text="")
        self.turns = turns
        self.finish_after = finish_after
        self.steer_seen = asyncio.Event()

    async def send(self, cmd: dict[str, Any]) -> None:
        await super().send(cmd)
        if cmd.get("type") != "steer" or self.steer_seen.is_set():
            return
        self.steer_seen.set()
        if len(self.turns) > 1:
            for ev in _turn(*self.turns[1]):
                await self._event_q.put(RpcEvent(ev))
        if self.finish_after is not None:
            await asyncio.sleep(self.finish_after)
            await self._event_q.put(RpcEvent({"type": "agent_end", "messages": []}))


@pytest.mark.asyncio
async def test_spend_cap_80_percent_warns_once_then_hard_stops_at_100() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    tr = _LimitWarnTransport([(700, 100), (150, 50)])  # 800/1000 then 1000/1000
    result = await run_true_pi_agent(
        prompt="save progress",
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
        transport=tr,
        run_id="limit-warn-spend-stop",
    )
    steers = [c.get("message") for c in tr.sent if c.get("type") == "steer"]
    assert steers == [LIMIT_WARN_STEER]
    assert result.status == "succeeded"
    _assert_stop(events, "spend.stop", 1_000)


@pytest.mark.asyncio
async def test_spend_cap_80_percent_does_not_repeat_while_run_continues() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    tr = _LimitWarnTransport([(700, 100), (30, 0)], finish_after=0.2)  # 800 then 830/1000
    result = await run_true_pi_agent(
        prompt="save progress",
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
        transport=tr,
        run_id="limit-warn-spend-once",
    )
    steers = [c.get("message") for c in tr.sent if c.get("type") == "steer"]
    assert steers == [LIMIT_WARN_STEER]
    assert result.status == "succeeded"
    assert not any(k == "run.spend" for k, _ in events)


@pytest.mark.asyncio
async def test_no_limit_warn_without_cap_or_below_80_percent() -> None:
    for cap, turn, max_seconds in [
        (0, (1000, 100), 0),  # neither cap set
        (0, (1000, 100), 10),  # only a wall cap
        (1_000, (699, 100), 10),  # just below 80%
    ]:
        tr = FakeTransport(
            scripted=[{"type": "agent_start"}, *_turn(*turn), {"type": "agent_end"}],
            assistant_text="",
        )
        result = await run_true_pi_agent(
            prompt="short task",
            principal=Principal(),
            emit=lambda *_: asyncio.sleep(0),
            is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0,
                max_seconds=max_seconds,
                backend_model="gemini-3.8-flash",
                max_millipoints=cap,
                millipoints_for_usage=_one_milli_per_token,
            ),
            transport=tr,
            run_id=f"limit-warn-none-{cap}",
        )
        assert result.status == "succeeded"
        assert not [c for c in tr.sent if c.get("type") == "steer"]


@pytest.mark.asyncio
async def test_wall_time_80_percent_warns_once_then_wall_stops() -> None:
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    tr = FakeTransport(scripted=[{"type": "agent_start"}], assistant_text="")
    result = await run_true_pi_agent(
        prompt="long task",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(min_artifacts=0, max_seconds=1, backend_model="gemini-3.8-flash"),
        transport=tr,
        run_id="limit-warn-wall",
    )
    steers = [c.get("message") for c in tr.sent if c.get("type") == "steer"]
    assert steers == [LIMIT_WARN_STEER]
    assert result.status == "succeeded"
    _assert_stop(events, "wall.stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["wall.stop", "spend.stop"])
@pytest.mark.parametrize("locked", [False, True])
async def test_limit_warning_ledger_wait_does_not_delay_abort(
    code: str, locked: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    import sqlite3

    from sqlalchemy.exc import OperationalError

    events: list[tuple[str, dict[str, Any]]] = []
    writing, release, aborted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Attempt(FakeTransport):
        async def send(self, cmd: dict[str, Any]) -> None:
            await super().send(cmd)
            if cmd["type"] == "abort":
                aborted.set()

    async def emit(k: str, p: dict[str, Any]) -> None:
        if k == "run.limit_warn":
            writing.set()
            await release.wait()  # The ledger writer is locked past the hard stop.
            if locked:
                raise OperationalError(None, None, sqlite3.OperationalError("database is locked"))
        events.append((k, p))

    spend = code == "spend.stop"
    tr = Attempt(scripted=[{"type": "agent_start"}, *(_turn(700, 100) if spend else [])])
    run = asyncio.create_task(run_true_pi_agent(
        prompt="long task", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=RunCaps(
            max_seconds=2, backend_model="primary", max_millipoints=1_000 if spend else 0,
            millipoints_for_usage=_one_milli_per_token,
        ),
        transport=tr,
    ))
    try:
        await asyncio.wait_for(writing.wait(), timeout=5)
        if spend:
            for ev in _turn(150, 50):
                await tr._event_q.put(RpcEvent(ev))
        await asyncio.wait_for(aborted.wait(), timeout=1.5)
    finally:
        release.set()
        result = await run
    assert result.status == "succeeded"
    _assert_stop(events, code)
    assert [c["message"] for c in tr.sent if c["type"] == "steer"] == [LIMIT_WARN_STEER]
    assert [k for k, _ in events].count("run.limit_warn") == (0 if locked else 1)
    if locked:
        assert "run.limit_warn" in caplog.text and "database is locked" in caplog.text


@pytest.mark.asyncio
async def test_spend_then_wall_share_one_warning_and_teacher_steer_is_separate() -> None:
    from pico_orchestrator.true_pi import steer as teacher_steer

    events: list[tuple[str, dict[str, Any]]] = []
    tr = _LimitWarnTransport([(700, 100)])
    principal = Principal()
    conv, said = "cap-conv", "改成表格"

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    async def interrupt() -> None:
        await asyncio.wait_for(tr.steer_seen.wait(), timeout=1)
        key = teacher_steer.turn_key(principal.school_id, principal.membership_id, conv)
        assert await teacher_steer.steer(key, said)
        for text in (LIMIT_WARN_STEER, said):
            msg = {"role": "user", "content": text}
            await tr._event_q.put(RpcEvent({"type": "message_start", "message": msg}))

    run = run_true_pi_agent(
        prompt="long task", principal=principal, emit=emit, is_cancelled=_not_cancelled,
        caps=RunCaps(
            max_seconds=2, backend_model="gemini-3.8-flash", max_millipoints=1_000,
            millipoints_for_usage=_one_milli_per_token,
        ),
        transport=tr, conversation_id=conv,
    )
    result, _ = await asyncio.gather(run, interrupt())
    assert result.status == "succeeded"
    _assert_stop(events, "wall.stop")
    assert [c["message"] for c in tr.sent if c["type"] == "steer"] == [LIMIT_WARN_STEER, said]
    assert [p["text"] for k, p in events if k == "run.steer"] == [said]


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


@pytest.fixture
async def ledger_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app import db as dbmod
    from app.settings import get_settings

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'spend.db'}")
    get_settings.cache_clear()
    dbmod._engine = dbmod._Session = None
    await dbmod.init_db()
    try:
        yield dbmod.session_factory()
    finally:
        if dbmod._engine is not None:
            await dbmod._engine.dispose()
        dbmod._engine = dbmod._Session = None
        get_settings.cache_clear()


async def _add_search(run_id: str, **kw: Any) -> None:
    ok = kw.pop("ok", True)
    kw.setdefault("school_id", "school-a")
    kw.setdefault("membership_id", "member-a")
    await record_usage_event(
        kind="search", model="web_search", tokens_unknown=True, run_id=run_id,
        source="web_search", extra={"tool": "web_search", "query_count": 1, "ok": ok}, **kw,
    )


def _assert_stop(events: list[tuple[str, dict[str, Any]]], code: str, milli: int | None = None):
    assert [p for k, p in events if k == "run.status"][-1]["code"] == code
    if milli is not None:
        idx = [i for i, (k, _) in enumerate(events) if k == "run.spend"][-1]
        assert events[idx][1]["millipoints"] == milli
        assert not any(k == "agent.step" and p.get("phase") == "model" for k, p in events[idx + 1:])


async def _run_cap(
    run_id: str, turns: list[tuple[int, int]], *, cap: int, max_seconds: int = 10,
    model: str = "gemini-3.8-flash", pricer: Any = None, tool_pricer: Any = None,
    principal: Any = None, sent_out: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    async def emit(k: str, p: dict[str, Any]) -> None: events.append((k, p))
    scripted = [{"type": "agent_start"}, *(ev for i, o in turns for ev in _turn(i, o))]
    tr = FakeTransport(scripted=scripted, assistant_text="")
    caps = RunCaps(
        min_artifacts=0, max_seconds=max_seconds, backend_model=model, max_millipoints=cap,
        millipoints_for_usage=pricer or millipoints_for_usage,
        tool_millipoints_for_run=tool_pricer or tool_millipoints_for_run,
    )
    res = await run_true_pi_agent(
        prompt=run_id, principal=principal or Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=caps, transport=tr, run_id=run_id,
    )
    if sent_out is not None:
        sent_out.extend(tr.sent)
    return res, events


async def _send_tool(port: int, token: str, query: str, tool: str = "web_search", args: dict[str, Any] | None = None):
    body = json.dumps({"tool": tool, "arguments": args or {"query": query}}).encode()
    hdr = (f"POST /v1/tool HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\n"
           f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("latin-1")
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(hdr + body)
    await writer.drain()
    return reader, writer


async def _post_tool(port: int, token: str, query: str, **kw: Any) -> tuple[int, dict[str, Any]]:
    reader, writer = await _send_tool(port, token, query, **kw)
    data = await reader.read(65536)
    writer.close()
    await writer.wait_closed()
    hdr, _, rest = data.partition(b"\r\n\r\n")
    return int(hdr.split()[1]), json.loads(rest.decode() or "{}")


async def _wait_until(pred: Any, steps: int = 50) -> None:
    for _ in range(steps):
        if pred():
            return
        await asyncio.sleep(0.01)


class _StubGateway:
    def __init__(self, *, block: bool = False, on_cancel: Any = None) -> None:
        self.block, self.on_cancel, self.invoked = block, on_cancel, []
        self.started, self.cancelled, self.release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def restricted_to(self, _allowed: Any) -> _StubGateway: return self

    async def invoke(self, _principal: Any, _name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.block:
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                if self.on_cancel:
                    self.on_cancel()
                raise
        self.invoked.append(str(args.get("query") or ""))
        return {"ok": True}


class _BoxBase(FakeTransport):
    def __init__(self, **kw: Any) -> None:
        super().__init__(scripted=[{"type": "agent_start"}], assistant_text="")
        self.runner, self.model, self.tool_token, self.tool_url = kw["runner"], kw["model"], kw["tool_token"], ""

    def prepare_agent_home(self) -> None: return None


def _patch_box(monkeypatch: pytest.MonkeyPatch, gateway: Any, transport_cls: type) -> None:
    from unittest.mock import AsyncMock

    from pico_orchestrator import brain_ha, provider
    from pico_orchestrator.true_pi import runner as r_mod
    from pico_orchestrator.true_pi import runtime as rt_mod

    cfg = provider.ProviderConfig(
        name="openai", base_url="https://gateway.example/v1", api_key="test", model="primary"
    )
    for target, attr, val in (
        (provider, "resolve_provider", lambda: cfg), (rt_mod, "resolve_provider", lambda: cfg),
        (brain_ha, "brain_candidates", lambda *a, **kw: ["primary"]),
        (rt_mod, "box_mode_for", lambda *a, **kw: True),
        (rt_mod, "persist_memory_dir", lambda **kw: None),
        (r_mod, "list_outputs", AsyncMock(return_value={})),
        (r_mod, "land_outputs", AsyncMock(return_value=[])),
        (rt_mod, "build_default_gateway", lambda *a, **kw: gateway),
        (r_mod, "RunnerTransport", transport_cls),
    ):
        monkeypatch.setattr(target, attr, val)


async def _run_box(tmp_path: Path, run_id: str, *, emit: Any = None, is_cancelled: Any = None,
                   **cap_kw: Any) -> Any:
    async def noop(_k: str, _p: dict[str, Any]) -> None: ...
    caps = RunCaps(min_artifacts=0, max_seconds=10, backend_model="primary", **cap_kw)
    return await run_true_pi_agent(
        prompt=run_id, principal=Principal(), emit=emit or noop,
        is_cancelled=is_cancelled or _not_cancelled, caps=caps, session_dir=tmp_path, run_id=run_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,spend_cap,warn_on", [
    ("after_steer", 0, ["primary"]),
    ("on_prompt", 0, ["backup"]),
    ("after_steer", 1_000, ["primary"]),
    ("disconnect", 1_000, ["backup"]),
    ("late_ack", 1_000, ["primary"]),
    ("lost_ack", 1_000, ["primary"]),
    ("lost_ack", 0, ["primary"]),
    ("rejected", 1_000, ["primary", "backup"]),
    ("ledger_locked", 1_000, ["primary"]),
])
async def test_limit_warning_once_across_pre_output_503_failover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str, spend_cap: int,
    warn_on: list[str],
) -> None:
    from pico_orchestrator import brain_ha

    events: list[tuple[str, dict[str, Any]]] = []
    attempts: list[_BoxBase] = []
    closing = asyncio.Event()

    async def emit(k: str, p: dict[str, Any]) -> None:
        if k == "run.limit_warn" and failure == "ledger_locked":
            raise RuntimeError("database is locked")
        events.append((k, p))

    async def prior_tools(_principal: Any, _rid: str) -> int:
        return 800

    class Attempt(_BoxBase):
        def __init__(self, **kw: Any) -> None:
            super().__init__(**kw)
            attempts.append(self)

        async def send(self, cmd: dict[str, Any]) -> None:
            trigger = "prompt" if failure == "on_prompt" else "steer"
            fail = self.model == "primary" and cmd["type"] == trigger
            if not (fail and failure == "disconnect"):
                await super().send(cmd)
            if fail:
                error = {"type": "agent_end", "errorMessage": "HTTP 503"}
                await self._event_q.put(RpcEvent(error))
                if failure == "disconnect":
                    raise ConnectionError("disconnected before sending steer")

        async def wait_response(self, command_type: str, **kw: Any) -> dict[str, Any]:
            reply = await super().wait_response(command_type, **kw)
            if self.model == "primary" and command_type == "steer":
                if failure == "rejected":
                    reply["success"] = False
                if failure == "late_ack":
                    await closing.wait()
                if failure == "lost_ack":
                    # Pi accepted the steer, but the connection dropped before its ack.
                    raise TruePiClientError("process ended before response steer")
            return reply

        async def close(self, *, kill: bool = True) -> None:
            closing.set()
            await super().close(kill=kill)

    _patch_box(monkeypatch, _StubGateway(), Attempt)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda *a, **kw: ["primary", "backup"])
    result = await run_true_pi_agent(
        prompt="long task", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=RunCaps(
            max_seconds=2, backend_model="primary", max_millipoints=spend_cap,
            tool_millipoints_for_run=prior_tools,
        ),
        session_dir=tmp_path,
    )
    assert [tr.model for tr in attempts] == ["primary", "backup"]
    assert result.status == "succeeded"
    _assert_stop(events, "wall.stop")
    assert any(c["type"] == "abort" for c in attempts[-1].sent)
    assert [
        (tr.model, c["message"]) for tr in attempts for c in tr.sent if c["type"] == "steer"
    ] == [(model, LIMIT_WARN_STEER) for model in warn_on]
    assert [k for k, _ in events].count("run.limit_warn") == (0 if failure == "ledger_locked" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("consumed", [0, 1, 2])
async def test_accepted_steers_survive_pre_output_503(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, consumed: int,
) -> None:
    from app.openai_compat import ChatSteerRequest, chat_steer
    from app.settings import Settings
    from pico_orchestrator import brain_ha

    events: list[tuple[str, dict[str, Any]]] = []
    prompts: list[str] = []
    recorded_before_backup: list[str] = []
    changes = ["改成表格", "按年级排序"]
    ready = asyncio.get_running_loop().create_future()

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    class Attempt(_BoxBase):
        async def send(self, cmd: dict[str, Any]) -> None:
            await super().send(cmd)
            if cmd["type"] != "prompt":
                return
            prompts.append(cmd["message"])
            if self.model == "primary":
                ready.set_result(self)
            else:
                recorded_before_backup.extend(p["text"] for k, p in events if k == "run.steer")
                msg = {"role": "user", "content": cmd["message"]}
                await self._event_q.put(RpcEvent({"type": "message_start", "message": msg}))
                for ev in [*_turn(10, 2), {"type": "agent_end"}]:
                    await self._event_q.put(RpcEvent(ev))

    async def interrupt() -> None:
        primary = await ready
        settings = Settings(_env_file=None, pico_env="test", pico_openai_proxy_key="pico-dev")
        for text in changes:
            response = await chat_steer(
                ChatSteerRequest(text=text), authorization="Bearer pico-dev",
                x_conversation_id="conv", x_pico_membership_id="member-a", settings=settings,
            )
            assert response.status_code == 202
        for text in changes[:consumed]:
            msg = {"role": "user", "content": text}
            await primary._event_q.put(RpcEvent({"type": "message_start", "message": msg}))
        await primary._event_q.put(RpcEvent({"type": "agent_end", "errorMessage": "HTTP 503"}))

    _patch_box(monkeypatch, _StubGateway(), Attempt)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda *a, **kw: ["primary", "backup"])
    run = run_true_pi_agent(
        prompt="整理名单", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
        caps=RunCaps(max_seconds=2, backend_model="primary"), conversation_id="conv",
        session_dir=tmp_path,
    )
    result, _ = await asyncio.wait_for(asyncio.gather(run, interrupt()), timeout=5)
    assert result.status == "succeeded"
    assert prompts == ["整理名单", "\n\n".join(["整理名单", *changes[consumed:]])]
    assert recorded_before_backup == changes[:consumed]
    assert [p["text"] for k, p in events if k == "run.steer"] == changes


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_id,lost_ack", [("first", False), ("first", True), ("other", False)])
async def test_limit_warning_survives_workspace_restart(
    ledger_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resume_id: str, lost_ack: bool,
) -> None:
    import time

    from app.artifact_store import LedgerArtifactStore
    from app.db import RunRow, TaskRow, append_event
    from app.run_resume import _resume_caps
    from pico_orchestrator import brain_ha

    async with ledger_db() as session:
        session.add(TaskRow(id="t", school_id="school-a", membership_id="member-a", title="t"))
        for rid in {"first", resume_id}:
            session.add(RunRow(id=rid, task_id="t", status="running"))
        await session.commit()
    for rid in {"first", resume_id}:
        await _add_search(rid, task_id="t")  # 14,500 / 18,125 = 80%
    events: list[tuple[str, dict[str, Any]]] = []
    steers: list[str] = []
    warned = asyncio.Event()

    class Attempt(_BoxBase):
        async def wait_response(self, command_type: str, **kw: Any) -> dict[str, Any]:
            reply = await super().wait_response(command_type, **kw)
            if command_type == "steer" and lost_ack and len(steers) == 1:
                raise TruePiClientError("timeout waiting for response steer")
            if command_type == "prompt" and warned.is_set():
                # Resume starts at 80%. The next model turn takes it over the hard cap.
                for ev in _turn(60_000, 10_000):
                    self._event_q.put_nowait(RpcEvent(ev))
            return reply

        async def send(self, cmd: dict[str, Any]) -> None:
            await super().send(cmd)
            if cmd["type"] == "steer":
                steers.append(cmd["message"])
                warned.set()

    _patch_box(monkeypatch, _StubGateway(), Attempt)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda primary, **kw: [primary])

    async def drive(run_id: str, caps: RunCaps) -> Any:
        async def emit(k: str, p: dict[str, Any]) -> None:
            async with ledger_db() as session:
                await append_event(session, run_id, k, p)
            events.append((k, p))

        return await run_true_pi_agent(
            prompt="整理名单", principal=Principal(), emit=emit, is_cancelled=_not_cancelled,
            caps=caps, run_id=run_id, session_dir=tmp_path, conversation_id="conv",
            artifact_store=LedgerArtifactStore(ledger_db, task_id="t", run_id=run_id),
        )

    spec = {
        "started": time.time(),
        "caps": {"max_seconds": 0, "backend_model": "gemini-3.8-flash", "max_millipoints": 18_125},
    }
    first = asyncio.create_task(drive("first", RunCaps(
        **spec["caps"], tool_millipoints_for_run=tool_millipoints_for_run,
    )))
    try:
        await asyncio.wait_for(warned.wait(), timeout=15)
    finally:
        first.cancel()  # API shutdown before any model output
    with pytest.raises(asyncio.CancelledError):
        await first
    result = await asyncio.wait_for(drive(resume_id, _resume_caps(spec)), timeout=15)
    assert result.status == "succeeded"
    _assert_stop(events, "spend.stop", 54_500)
    expected = 1 if resume_id == "first" else 2
    assert steers == [LIMIT_WARN_STEER] * expected
    assert [k for k, _ in events].count("run.limit_warn") == expected


def test_caps_for_tier_and_settings_wire_tool_pricer() -> None:
    from app.settings import Settings

    async def fake(_p: Any, _rid: str) -> int | None: return 0
    s = Settings()
    assert caps_for_tier("durable", max_millipoints=5_000, tool_millipoints_for_run=fake).tool_millipoints_for_run is fake
    assert s.delivery_run_caps().tool_millipoints_for_run is tool_millipoints_for_run
    assert s.durable_run_caps().tool_millipoints_for_run is tool_millipoints_for_run


@pytest.mark.asyncio
async def test_spend_cap_combines_llm_and_tool_rows_matching_settle(ledger_db: Any) -> None:
    """#1581: LLM (< cap) + search row >= cap triggers spend.stop matching settle_points_for_run."""
    from app.db import RunRow, TaskRow
    from app.points_meter import format_millipoints
    from app.usage_ledger import settle_points_for_run

    principal, run_id = Principal(), "spend-combo-1"
    async with ledger_db() as s:
        s.add_all((TaskRow(id="t1", school_id="school-a", membership_id="member-a", title="t"),
                   RunRow(id=run_id, task_id="t1", status="running", prompt="p", model="gemini-3.8-flash")))
        await s.commit()
    await _add_search(run_id, task_id="t1")  # 14,500 millipoints
    u = {"prompt_tokens": 60_000, "completion_tokens": 10_000, "total_tokens": 70_000}
    assert millipoints_for_usage(u, "gemini-3.8-flash") == 40_000  # +14,500 = 54,500 >= 50,000
    res, events = await _run_cap(run_id, [(60_000, 10_000)], cap=50_000, principal=principal)
    assert res.status == "succeeded" and [p for k, p in events if k == "run.spend"][-1]["cap_millipoints"] == 50_000
    _assert_stop(events, "spend.stop", 54_500)
    copy = "".join(str(p.get("text") or "") for k, p in events if k == "message.delta")
    assert "54.5 点" in copy and "50 点" in copy
    await record_usage_event(school_id="school-a", membership_id="member-a", kind="llm", model="gemini-3.8-flash",
                             tokens_unknown=False, task_id="t1", run_id=run_id, source="test",
                             idempotency_key=f"llm:{run_id}", **u)
    async with ledger_db() as s:
        row = await s.get(RunRow, run_id)
        assert row is not None
        row.status = "succeeded"
        await s.commit()
        settled = await settle_points_for_run(s, principal, run_id)  # type: ignore[arg-type]
    assert settled and settled["phase"] == "settled" and settled["points"] == format_millipoints(54_500)
    res_p, ev_p = await _run_cap("spend-pure-llm", [(600, 100), (600, 100)], cap=1_000, pricer=_one_milli_per_token)
    assert res_p.status == "succeeded"
    _assert_stop(ev_p, "spend.stop", 1_400)


@pytest.mark.asyncio
@pytest.mark.parametrize("emit_agent_end_after_409", [False, True])
async def test_spend_gate_blocks_tool_before_drive_poll_on_production_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, emit_agent_end_after_409: bool
) -> None:
    """#1581: ToolServer rejects web_search with 409 inside _drive's 50ms gap before abort."""
    gw, step_seen, resp, hits = _StubGateway(), asyncio.Event(), {}, []

    class _ProbeBox(_BoxBase):
        async def send(self, cmd: dict[str, Any]) -> None:
            await super().send(cmd)
            if cmd.get("type") == "prompt":
                async def _hit() -> None:
                    await asyncio.sleep(0.015)
                    await self._event_q.put(RpcEvent({"type": "thinking_delta", "delta": "w"}))
                    for ev in _turn(600, 100):
                        await self._event_q.put(RpcEvent(ev))
                    await asyncio.wait_for(step_seen.wait(), timeout=5.0)
                    resp["aborted_before"] = any(c.get("type") == "abort" for c in self.sent)
                    port = urlparse(self.tool_url).port
                    assert port is not None
                    st, body = await _post_tool(port, self.tool_token, "late")
                    resp.update(status=st, payload=body, aborted_on_409=any(c.get("type") == "abort" for c in self.sent))
                    if emit_agent_end_after_409:
                        await self._event_q.put(RpcEvent({"type": "agent_end", "messages": []}))
                hits.append(asyncio.create_task(_hit()))

    _patch_box(monkeypatch, gw, _ProbeBox)
    events: list[tuple[str, dict[str, Any]]] = []
    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))
        if k == "agent.step":
            step_seen.set()
    async def prior_tools(_p: Any, _rid: str) -> int | None: return 400
    res = await _run_box(tmp_path, f"spend-gate-{emit_agent_end_after_409}", emit=emit, max_millipoints=1_000,
                         millipoints_for_usage=_one_milli_per_token, tool_millipoints_for_run=prior_tools)
    # 产品在 409 之后就结束这一轮，探针可能还没读完回复；等它跑完再断言，探针里的失败照常抛出。
    await asyncio.wait_for(asyncio.gather(*hits), timeout=5.0)
    assert resp["aborted_before"] is False and resp["aborted_on_409"] is True and gw.invoked == []
    assert resp["status"] == 409 and resp["payload"]["ok"] is False
    assert resp["payload"]["code"] == "spend.stop" and res.status == "succeeded"
    _assert_stop(events, "spend.stop", 1_100)


@pytest.mark.asyncio
async def test_tool_server_cancels_inflight_on_disconnect_and_cancel_modes() -> None:
    """#1581: disconnect cancels invoke; closing=False allows retry; closing=True locks code."""
    from pico_orchestrator import ask_user as ask_mod

    gw = _StubGateway(block=True)
    srv = ToolServer(principal=Principal(), gateway=gw, run_id="cancel-modes")  # type: ignore[arg-type]
    await srv.start()
    async def wf(c: Any) -> Any: return await asyncio.wait_for(c, timeout=2.0)

    async def start_req(q: str) -> asyncio.Task[tuple[int, dict[str, Any]]]:
        gw.block = True
        gw.started.clear()
        gw.cancelled.clear()
        t = asyncio.create_task(_post_tool(srv.port, srv.token, q))
        await wf(gw.started.wait())
        return t

    try:
        _, writer = await _send_tool(srv.port, srv.token, "slow")
        await wf(gw.started.wait())
        writer.close()
        await writer.wait_closed()
        await wf(gw.cancelled.wait())
        await _wait_until(lambda: bool(srv.invocations), 20)
        assert gw.invoked == [] and srv.invocations and srv.invocations[-1][2] is False
        req1 = await start_req("q1")
        await srv.cancel_inflight(closing=False)
        await wf(gw.cancelled.wait())
        st1, b1 = await wf(req1)
        gw.block = False
        st_ok, b_ok = await _post_tool(srv.port, srv.token, "q-ok")
        assert (st1, b1["code"], st_ok, b_ok["ok"], gw.invoked) == (409, "tool.cancelled", 200, True, ["q-ok"])
        ask_args = {"question": "继续吗？", "options": ["是", "否"]}
        ask_req = asyncio.create_task(_post_tool(srv.port, srv.token, "", tool="ask_user", args=ask_args))
        await _wait_until(lambda: bool(ask_mod.pending("cancel-modes")))
        await srv.cancel_inflight(closing=False)
        st_ask, b_ask = await wf(ask_req)
        assert (st_ask, b_ask["code"]) == (409, "tool.cancelled") and not ask_mod.pending("cancel-modes")
        req2 = await start_req("q2")
        await srv.cancel_inflight(closing=True, code="spend.stop")
        await srv.cancel_inflight(closing=True, code="run.stopped")
        await wf(gw.cancelled.wait())
        st2, b2 = await wf(req2)
        gw.block = False
        st3, b3 = await _post_tool(srv.port, srv.token, "q3")
        st4, b4 = await _post_tool(srv.port, srv.token, "", tool="ask_user", args=ask_args)
        assert all((s, b["code"]) == (409, "spend.stop") for s, b in ((st2, b2), (st3, b3), (st4, b4)))
        assert gw.invoked == ["q-ok"]
    finally:
        ask_mod.cancel("cancel-modes")
        gw.release.set()
        await srv.stop()


@pytest.mark.asyncio
async def test_runtime_cancel_aborts_inflight_tool_without_billing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1581: run cancel/abort cancels ToolServer in-flight invoke before client.abort."""
    order, req_task = [], []
    gw = _StubGateway(block=True, on_cancel=lambda: order.append("tool.cancelled"))

    class _CancelBox(_BoxBase):
        async def send(self, cmd: dict[str, Any]) -> None:
            if cmd.get("type") == "abort":
                await asyncio.sleep(0.02)
                order.append("client.abort")
            await super().send(cmd)
            if cmd.get("type") == "prompt":
                port = urlparse(self.tool_url).port
                assert port is not None
                async def _call() -> tuple[int, dict[str, Any]]:
                    out = await _post_tool(port, self.tool_token, "hang")
                    order.append("http.409")
                    return out
                req_task.append(asyncio.create_task(_call()))

    _patch_box(monkeypatch, gw, _CancelBox)
    async def is_cancelled() -> bool: return gw.started.is_set()
    try:
        res = await asyncio.wait_for(_run_box(tmp_path, "runtime-cancel-inflight", is_cancelled=is_cancelled), 3.0)
    finally:
        gw.release.set()
    st, payload = await asyncio.wait_for(req_task[0], timeout=2.0)
    assert res.status == "cancelled" and gw.invoked == [] and st == 409 and payload["ok"] is False
    assert order[:3] == ["tool.cancelled", "client.abort", "http.409"]


@pytest.mark.asyncio
async def test_run_spend_reads_this_run_not_the_teachers_whole_history(ledger_db: Any) -> None:
    """pico#2030: priced before every prompt and tool call, so it must not grow with past usage."""
    from app import db as dbmod
    from sqlalchemy import event

    await _add_search("run-a")
    seen: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, sql: str, params: Any, *_rest: Any) -> None:
        seen.append((sql, params))

    engine = dbmod._engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await run_tool_millipoints(Principal(), "run-a") == 14_500  # type: ignore[arg-type]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    async with dbmod._engine.connect() as conn:
        plan = [r[3] for sql, params in seen for r in await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    assert plan[0] == "SEARCH usage_events USING INDEX ix_usage_events_run_id (run_id=?)", plan


@pytest.mark.asyncio
async def test_run_tool_millipoints_isolates_runs_and_tenants(ledger_db: Any) -> None:
    """#1581: concurrent runs and tenants never leak tool spend across run_id / school / member."""
    from types import SimpleNamespace

    del ledger_db
    specs = [("school-a", "member-a", 2), ("school-a", "member-b", 3), ("school-b", "member-a", 4)]
    pa, pb, pc = (SimpleNamespace(school_id=s, membership_id=m, scopes=["ai:run"]) for s, m, _ in specs)
    for sc, mb, n in specs:
        for _ in range(n):
            await _add_search("run-a", school_id=sc, membership_id=mb)
    assert [await run_tool_millipoints(p, "run-a") for p in (pa, pb, pc)] == [29_000, 43_500, 58_000]  # type: ignore[arg-type]
    assert await run_tool_millipoints(pa, "run-b") is None  # type: ignore[arg-type]
    sent_a: list[dict[str, Any]] = []
    (ra, ea), (rb, eb) = await asyncio.gather(
        _run_cap("run-a", [(500, 100)], cap=20_000, max_seconds=1, pricer=_one_milli_per_token, principal=pa, sent_out=sent_a),
        _run_cap("run-b", [(500, 100)], cap=20_000, max_seconds=1, pricer=_one_milli_per_token, principal=pa),
    )
    assert ra.status == "succeeded" and rb.status == "succeeded"
    assert not any(c.get("type") == "prompt" for c in sent_a) and not any(k == "run.spend" for k, _ in eb)
    _assert_stop(ea, "spend.stop", 29_000)
    _assert_stop(eb, "wall.stop")


@pytest.mark.asyncio
async def test_spend_cap_edge_cases_and_personal_billing(ledger_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1581: empty/unknown/ok=false/unpriced/personal-LLM never false-stop; paid tools stop."""
    from pico_orchestrator import provider
    from pico_orchestrator.true_pi import runtime as rt_mod

    del ledger_db
    usage = {"prompt_tokens": 100_000, "completion_tokens": 20_000, "total_tokens": 120_000}
    assert millipoints_for_usage({}, "gemini-3.8-flash") is None
    assert millipoints_for_usage({"tokens_unknown": True, "total_tokens": 999_999}, "gemini-3.8-flash") is None
    assert millipoints_for_usage({**usage, "bill_to": "personal"}, "gemini-3.8-flash") == 0
    assert (millipoints_for_usage({**usage, "bill_to": "school"}, "gemini-3.8-flash") or 0) > 0
    await _add_search("run-fail-tool", ok=False)
    assert await run_tool_millipoints(Principal(), "run-fail-tool") is None  # type: ignore[arg-type]
    _, ev_ok = await _run_cap("run-fail-tool", [(500, 100)], cap=10_000, max_seconds=1, model="no-such-xyz")
    _assert_stop(ev_ok, "wall.stop")
    await _add_search("run-unpriced-tool", ok=True)  # 14,500 >= 10,000
    _, ev_stop = await _run_cap("run-unpriced-tool", [(500, 100)], cap=10_000, model="no-such-xyz")
    _assert_stop(ev_stop, "spend.stop", 14_500)
    cfg = provider.ProviderConfig(name="personal", base_url="https://personal.example/v1", api_key="k", model="gemini-3.8-flash")
    monkeypatch.setattr(rt_mod, "resolve_provider", lambda: cfg)
    _, ev_free = await _run_cap("run-personal-llm", [(100_000, 20_000)], cap=10_000, max_seconds=1)
    _assert_stop(ev_free, "wall.stop")
    await _add_search("run-personal-tool", bill_to="school")  # 14,500 >= 10,000
    _, ev_tool = await _run_cap("run-personal-tool", [(100_000, 20_000)], cap=10_000)
    _assert_stop(ev_tool, "spend.stop", 14_500)


@pytest.mark.asyncio
async def test_spend_cap_retries_tool_pricer_error_and_rechecks_self_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1581: transient tool_pricer error retries on next poll; self_check recheck still runs."""
    from pico_orchestrator.true_pi import runtime as rt_mod

    attempts = 0
    async def flaky_tools(_p: Any, _rid: str) -> int | None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("database is locked")
        return 0 if attempts == 1 else 1_500

    _, ev = await _run_cap("run-flaky-tool", [(100, 0)], cap=1_000, max_seconds=1,
                           pricer=_one_milli_per_token, tool_pricer=flaky_tools)
    assert attempts >= 3
    _assert_stop(ev, "spend.stop", 1_600)
    checks: list[int] = []
    async def fake_check(*a: Any, **_kw: Any) -> list[str]:
        checks.append(int((a[1].spent_usage or {}).get("total_tokens") or 0))
        return ["missing.docx"] if len(checks) == 1 else []
    async def fake_write(*_a: Any, **_kw: Any) -> bool: return True

    class _RepairBox(_BoxBase):
        def __init__(self, **kw: Any) -> None:
            super().__init__(**kw)
            self.scripted = [{"type": "agent_start"}, *_turn(300, 100), {"type": "agent_end"}]
            self.scripted_after_prompt = [[{"type": "agent_start"}, *_turn(600, 100), {"type": "agent_end", "messages": []}]]

    _patch_box(monkeypatch, _StubGateway(), _RepairBox)
    monkeypatch.setattr(rt_mod, "_self_check_now", fake_check)
    monkeypatch.setattr(rt_mod, "_write_self_check", fake_write)
    res = await _run_box(tmp_path, "self-check-recheck", outputs_since=1.0,
                         max_millipoints=1_000, millipoints_for_usage=_one_milli_per_token)
    assert checks == [400, 1_100] and res.status == "succeeded"
