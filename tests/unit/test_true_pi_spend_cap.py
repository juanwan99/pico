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



async def _init_ledger_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app import db as dbmod
    from app.db import init_db, session_factory
    from app.settings import get_settings

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'spend.db'}")
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    return session_factory()


async def _add_search_row(
    run_id: str,
    *,
    school_id: str = "school-a",
    membership_id: str = "member-a",
    task_id: str | None = None,
    ok: bool = True,
    bill_to: str | None = None,
) -> None:
    from app.usage_ledger import record_usage_event

    await record_usage_event(
        school_id=school_id,
        membership_id=membership_id,
        kind="search",
        model="web_search",
        tokens_unknown=True,
        task_id=task_id,
        run_id=run_id,
        source="web_search",
        bill_to=bill_to,
        extra={"tool": "web_search", "query_count": 1, "ok": ok},
    )


def _collector(on_event=None):
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))
        if on_event is not None:
            on_event(k, p)

    return events, emit


def _http_post_bytes(token: str, tool: str, args: dict[str, Any]) -> bytes:
    import json

    body = json.dumps({"tool": tool, "arguments": args}).encode("utf-8")
    return (
        f"POST /v1/tool HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("latin-1") + body


async def _post_tool(port: int, token: str, tool: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    import asyncio
    import json

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(_http_post_bytes(token, tool, args))
    await writer.drain()
    data = await reader.read(65536)
    writer.close()
    await writer.wait_closed()
    header, _, rest = data.partition(b"\r\n\r\n")
    return int(header.split()[1]), json.loads(rest.decode("utf-8") or "{}")


def _patch_box_runtime(monkeypatch: pytest.MonkeyPatch, gateway: Any, transport_cls: type) -> None:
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
    monkeypatch.setattr(runner_mod, "list_outputs", AsyncMock(return_value={}))
    monkeypatch.setattr(runner_mod, "land_outputs", AsyncMock(return_value=[]))
    monkeypatch.setattr(runtime_mod, "build_default_gateway", lambda *a, **kw: gateway)
    monkeypatch.setattr(runner_mod, "RunnerTransport", transport_cls)


def test_caps_for_tier_and_settings_wire_tool_pricer() -> None:
    from app.settings import Settings, tool_millipoints_for_run

    async def fake_tool_pricer(principal: Any, run_id: str) -> int | None:
        del principal, run_id
        return 0

    caps = caps_for_tier(
        "durable",
        max_millipoints=5_000,
        millipoints_for_usage=_one_milli_per_token,
        tool_millipoints_for_run=fake_tool_pricer,
    )
    assert caps.tool_millipoints_for_run is fake_tool_pricer
    s = Settings()
    assert s.delivery_run_caps().tool_millipoints_for_run is tool_millipoints_for_run
    assert s.durable_run_caps().tool_millipoints_for_run is tool_millipoints_for_run


@pytest.mark.asyncio
async def test_spend_cap_combines_llm_and_tool_rows_matching_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1581: LLM (< cap) + search row >= cap triggers spend.stop matching settle_points_for_run."""
    from app.db import RunRow, TaskRow
    from app.points_meter import format_millipoints
    from app.settings import get_settings, millipoints_for_usage, tool_millipoints_for_run
    from app.usage_ledger import record_usage_event, settle_points_for_run

    factory = await _init_ledger_db(tmp_path, monkeypatch)
    try:
        principal, run_id = Principal(), "spend-combo-1"
        async with factory() as session:
            task = TaskRow(id="task-combo-1", school_id="school-a", membership_id="member-a", title="t")
            session.add_all(
                (task, RunRow(id=run_id, task_id=task.id, status="running", prompt="p", model="gemini-3.8-flash"))
            )
            await session.commit()
        await _add_search_row(run_id, task_id="task-combo-1")  # 14,500 millipoints
        llm_only = millipoints_for_usage(
            {"prompt_tokens": 60_000, "completion_tokens": 10_000, "total_tokens": 70_000},
            "gemini-3.8-flash",
        )
        assert llm_only == 40_000  # below 50,000 cap alone; +14,500 = 54,500

        events, emit = _collector()
        result = await run_true_pi_agent(
            prompt="查资料写方案",
            principal=principal,
            emit=emit,
            is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0,
                max_seconds=10,
                backend_model="gemini-3.8-flash",
                max_millipoints=50_000,
                millipoints_for_usage=millipoints_for_usage,
                tool_millipoints_for_run=tool_millipoints_for_run,
            ),
            transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(60_000, 10_000)], assistant_text=""),
            run_id=run_id,
        )
        assert result.status == "succeeded"
        assert [p for k, p in events if k == "run.status"][-1]["code"] == "spend.stop"
        spend_ev = [p for k, p in events if k == "run.spend"][-1]
        assert spend_ev["millipoints"] == 54_500 and spend_ev["cap_millipoints"] == 50_000
        copy = "".join(str(p.get("text") or "") for k, p in events if k == "message.delta")
        assert "54.5 点" in copy and "50 点" in copy

        await record_usage_event(
            school_id="school-a",
            membership_id="member-a",
            kind="llm",
            model="gemini-3.8-flash",
            prompt_tokens=60_000,
            completion_tokens=10_000,
            total_tokens=70_000,
            tokens_unknown=False,
            task_id="task-combo-1",
            run_id=run_id,
            source="test",
            idempotency_key=f"llm:{run_id}",
        )
        async with factory() as session:
            row = await session.get(RunRow, run_id)
            assert row is not None
            row.status = "succeeded"
            await session.commit()
            settled = await settle_points_for_run(session, principal, run_id)  # type: ignore[arg-type]
        assert settled is not None and settled["phase"] == "settled"
        assert settled["points"] == format_millipoints(spend_ev["millipoints"])
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_pure_llm_with_tool_pricer_matches_existing_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1581: with no tool rows in ledger, pure LLM spend_cap point is unchanged."""
    from app.settings import get_settings, tool_millipoints_for_run

    await _init_ledger_db(tmp_path, monkeypatch)
    try:
        events, emit = _collector()
        result = await run_true_pi_agent(
            prompt="纯模型长文",
            principal=Principal(),
            emit=emit,
            is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0,
                max_seconds=10,
                backend_model="gemini-3.8-flash",
                max_millipoints=1_000,
                millipoints_for_usage=_one_milli_per_token,
                tool_millipoints_for_run=tool_millipoints_for_run,
            ),
            transport=FakeTransport(
                scripted=[{"type": "agent_start"}, *_turn(600, 100), *_turn(600, 100)], assistant_text=""
            ),
            run_id="spend-pure-llm-1",
        )
        assert result.status == "succeeded"
        assert [p for k, p in events if k == "run.status"][-1]["code"] == "spend.stop"
        assert [p for k, p in events if k == "run.spend"][-1]["millipoints"] == 1_400
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("emit_agent_end_after_409", [False, True])
async def test_spend_gate_blocks_tool_before_drive_poll_on_production_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, emit_agent_end_after_409: bool
) -> None:
    """#1581: once message_end + prior tool rows hit cap, ToolServer rejects web_search
    with 409 spend.stop inside _drive's 50ms poll gap before abort, never invoking gateway."""
    import asyncio
    from urllib.parse import urlparse

    invoked: list[tuple[str, dict[str, Any]]] = []
    step_seen = asyncio.Event()
    tool_resp: dict[str, Any] = {}

    class _CountingGateway:
        def restricted_to(self, allowed: Any) -> _CountingGateway:
            return self

        async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
            invoked.append((name, args))
            return {"ok": True}

    class _ProbeBoxTransport(FakeTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(scripted=[{"type": "agent_start"}], assistant_text="")
            self.runner, self.model, self.tool_token, self.tool_url = (
                kwargs["runner"],
                kwargs["model"],
                kwargs["tool_token"],
                "",
            )

        def prepare_agent_home(self) -> None:
            return None

        async def send(self, cmd: dict[str, Any]) -> None:
            await super().send(cmd)
            if cmd.get("type") == "prompt":

                async def _hit_tool() -> None:
                    await asyncio.sleep(0.015)
                    # Make _FailoverGate live so agent.step reaches emit before abort flushes.
                    await self._event_q.put(RpcEvent({"type": "thinking_delta", "delta": "thinking"}))
                    for ev in _turn(600, 100):
                        await self._event_q.put(RpcEvent(ev))
                    await asyncio.wait_for(step_seen.wait(), timeout=5.0)
                    tool_resp["aborted_before"] = any(c.get("type") == "abort" for c in self.sent)
                    port = urlparse(self.tool_url).port
                    assert port is not None
                    st, payload = await _post_tool(port, self.tool_token, "web_search", {"query": "late"})
                    tool_resp.update(status=st, payload=payload)
                    if emit_agent_end_after_409:
                        await self._event_q.put(RpcEvent({"type": "agent_end", "messages": []}))

                asyncio.create_task(_hit_tool())

    _patch_box_runtime(monkeypatch, _CountingGateway(), _ProbeBoxTransport)
    events, emit = _collector(lambda k, _p: step_seen.set() if k == "agent.step" else None)

    async def prior_tool_spend(principal: Any, run_id: str) -> int | None:
        return 400

    result = await run_true_pi_agent(
        prompt="检索并汇总",
        principal=Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        caps=RunCaps(
            min_artifacts=0,
            max_seconds=10,
            backend_model="primary",
            max_millipoints=1_000,
            millipoints_for_usage=_one_milli_per_token,
            tool_millipoints_for_run=prior_tool_spend,
        ),
        session_dir=tmp_path,
        run_id=f"spend-gate-{emit_agent_end_after_409}",
    )
    assert tool_resp["aborted_before"] is False
    assert tool_resp["status"] == 409 and tool_resp["payload"]["ok"] is False
    assert tool_resp["payload"]["code"] == "spend.stop" and invoked == []
    assert result.status == "succeeded"
    assert [p for k, p in events if k == "run.status"][-1]["code"] == "spend.stop"
    assert [p for k, p in events if k == "run.spend"][-1]["millipoints"] == 1_100


@pytest.mark.asyncio
async def test_tool_server_cancels_inflight_on_client_disconnect() -> None:
    """#1581: closing the HTTP socket cancels an in-flight gateway.invoke without billing."""
    import asyncio

    from pico_orchestrator.true_pi.tool_server import ToolServer

    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    billed: list[bool] = []

    class _SlowGateway:
        async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            billed.append(True)
            return {"ok": True}

    server = ToolServer(principal=Principal(), gateway=_SlowGateway(), run_id="disc-run")  # type: ignore[arg-type]
    await server.start()
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(_http_post_bytes(server.token, "web_search", {"query": "slow"}))
        await writer.drain()
        await asyncio.wait_for(started.wait(), timeout=2.0)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
        assert billed == []
        for _ in range(20):
            if server.invocations:
                break
            await asyncio.sleep(0.01)
        assert server.invocations and server.invocations[-1][2] is False
    finally:
        release.set()
        await server.stop()


@pytest.mark.asyncio
async def test_tool_server_cancel_inflight_closing_vs_hang_retry() -> None:
    """#1581: closing=False keeps server open for hang resume; closing=True locks stop code."""
    import asyncio

    from pico_orchestrator.true_pi.tool_server import ToolServer

    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    billed: list[str] = []
    block = True

    class _ToggleGateway:
        async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
            if block:
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            billed.append(str(args.get("query") or ""))
            return {"results": []}

    server = ToolServer(principal=Principal(), gateway=_ToggleGateway(), run_id="cancel-modes")  # type: ignore[arg-type]
    await server.start()
    try:
        req1 = asyncio.create_task(_post_tool(server.port, server.token, "web_search", {"query": "q1"}))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await server.cancel_inflight(closing=False)
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
        st1, body1 = await asyncio.wait_for(req1, timeout=2.0)
        assert st1 == 409 and body1["code"] == "tool.cancelled" and billed == []

        block = False
        st_ok, body_ok = await _post_tool(server.port, server.token, "web_search", {"query": "q-ok"})
        assert st_ok == 200 and body_ok["ok"] is True and billed == ["q-ok"]

        block = True
        started.clear()
        cancelled.clear()
        req2 = asyncio.create_task(_post_tool(server.port, server.token, "web_search", {"query": "q2"}))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await server.cancel_inflight(closing=True, code="spend.stop")
        await server.cancel_inflight(closing=True, code="run.stopped")  # must keep first close code
        await asyncio.wait_for(cancelled.wait(), timeout=2.0)
        st2, body2 = await asyncio.wait_for(req2, timeout=2.0)
        assert st2 == 409 and body2["code"] == "spend.stop"

        block = False
        st3, body3 = await _post_tool(server.port, server.token, "web_search", {"query": "q3"})
        assert st3 == 409 and body3["code"] == "spend.stop" and billed == ["q-ok"]
    finally:
        release.set()
        await server.stop()


@pytest.mark.asyncio
async def test_runtime_cancel_aborts_inflight_tool_without_billing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#1581: run cancel/abort cancels ToolServer in-flight invoke before client.abort."""
    import asyncio
    from urllib.parse import urlparse

    order: list[str] = []
    started, release = asyncio.Event(), asyncio.Event()
    billed: list[bool] = []
    req_task: list[asyncio.Task[Any]] = []

    class _SlowGateway:
        def restricted_to(self, allowed: Any) -> _SlowGateway:
            return self

        async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                order.append("tool.cancelled")
                raise
            billed.append(True)
            return {"ok": True}

    class _CancelBoxTransport(FakeTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(scripted=[{"type": "agent_start"}], assistant_text="")
            self.runner, self.model, self.tool_token, self.tool_url = (
                kwargs["runner"],
                kwargs["model"],
                kwargs["tool_token"],
                "",
            )

        def prepare_agent_home(self) -> None:
            return None

        async def send(self, cmd: dict[str, Any]) -> None:
            if cmd.get("type") == "abort":
                order.append("client.abort")
            await super().send(cmd)
            if cmd.get("type") == "prompt":
                port = urlparse(self.tool_url).port
                assert port is not None
                req_task.append(
                    asyncio.create_task(_post_tool(port, self.tool_token, "web_search", {"query": "hang"}))
                )

    _patch_box_runtime(monkeypatch, _SlowGateway(), _CancelBoxTransport)
    _, emit = _collector()

    async def is_cancelled() -> bool:
        return started.is_set()

    try:
        result = await asyncio.wait_for(
            run_true_pi_agent(
                prompt="长检索",
                principal=Principal(),
                emit=emit,
                is_cancelled=is_cancelled,
                caps=RunCaps(min_artifacts=0, max_seconds=10, backend_model="primary"),
                session_dir=tmp_path,
                run_id="runtime-cancel-inflight",
            ),
            timeout=3.0,
        )
    finally:
        release.set()
    assert result.status == "cancelled" and billed == []
    assert order[:2] == ["tool.cancelled", "client.abort"]
    st, payload = await asyncio.wait_for(req_task[0], timeout=2.0)
    assert st == 409 and payload["ok"] is False


@pytest.mark.asyncio
async def test_run_tool_millipoints_isolates_runs_and_tenants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1581: concurrent runs and tenants never leak tool spend across run_id / school / member."""
    import asyncio
    from types import SimpleNamespace

    from app.settings import get_settings, tool_millipoints_for_run
    from app.usage_ledger import run_tool_millipoints

    await _init_ledger_db(tmp_path, monkeypatch)
    try:
        pa = SimpleNamespace(school_id="school-a", membership_id="member-a", scopes=["ai:run"])
        pb = SimpleNamespace(school_id="school-a", membership_id="member-b", scopes=["ai:run"])
        pc = SimpleNamespace(school_id="school-b", membership_id="member-a", scopes=["ai:run"])
        for school, member, rid, count in [
            ("school-a", "member-a", "run-a", 2),
            ("school-a", "member-b", "run-a", 3),
            ("school-b", "member-a", "run-a", 4),
        ]:
            for _ in range(count):
                await _add_search_row(rid, school_id=school, membership_id=member)

        assert await run_tool_millipoints(pa, "run-a") == 29_000  # type: ignore[arg-type]
        assert await run_tool_millipoints(pb, "run-a") == 43_500  # type: ignore[arg-type]
        assert await run_tool_millipoints(pc, "run-a") == 58_000  # type: ignore[arg-type]
        assert await run_tool_millipoints(pa, "run-b") is None  # type: ignore[arg-type]

        events_a, emit_a = _collector()
        events_b, emit_b = _collector()
        caps = RunCaps(
            min_artifacts=0,
            max_seconds=1,
            backend_model="gemini-3.8-flash",
            max_millipoints=20_000,
            millipoints_for_usage=_one_milli_per_token,
            tool_millipoints_for_run=tool_millipoints_for_run,
        )
        res_a, res_b = await asyncio.gather(
            run_true_pi_agent(
                prompt="A", principal=pa, emit=emit_a, is_cancelled=_not_cancelled, caps=caps,
                transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(500, 100)], assistant_text=""),
                run_id="run-a",
            ),
            run_true_pi_agent(
                prompt="B", principal=pa, emit=emit_b, is_cancelled=_not_cancelled, caps=caps,
                transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(500, 100)], assistant_text=""),
                run_id="run-b",
            ),
        )
        assert res_a.status == "succeeded" and res_b.status == "succeeded"
        assert [p for k, p in events_a if k == "run.status"][-1]["code"] == "spend.stop"
        assert [p for k, p in events_a if k == "run.spend"][-1]["millipoints"] == 29_600
        assert [p for k, p in events_b if k == "run.status"][-1]["code"] == "wall.stop"
        assert not any(k == "run.spend" for k, _ in events_b)
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_spend_cap_empty_usage_unknown_tokens_failed_tool_and_unpriced_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1581: empty/unknown/ok=false/unpriced never crash or false-stop; paid tools still stop."""
    from app.settings import get_settings, millipoints_for_usage, tool_millipoints_for_run
    from app.usage_ledger import run_tool_millipoints

    assert millipoints_for_usage({}, "gemini-3.8-flash") is None
    assert millipoints_for_usage({"tokens_unknown": True, "total_tokens": 999_999}, "gemini-3.8-flash") is None

    await _init_ledger_db(tmp_path, monkeypatch)
    try:
        principal = Principal()
        await _add_search_row("run-fail-tool", ok=False)
        assert await run_tool_millipoints(principal, "run-fail-tool") is None  # type: ignore[arg-type]

        ev_ok, emit_ok = _collector()
        await run_true_pi_agent(
            prompt="failed search", principal=principal, emit=emit_ok, is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0, max_seconds=1, backend_model="no-such-model-xyz", max_millipoints=10_000,
                millipoints_for_usage=millipoints_for_usage, tool_millipoints_for_run=tool_millipoints_for_run,
            ),
            transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(500, 100)], assistant_text=""),
            run_id="run-fail-tool",
        )
        assert [p for k, p in ev_ok if k == "run.status"][-1]["code"] == "wall.stop"

        await _add_search_row("run-unpriced-paid-tool", ok=True)  # 14,500 >= 10,000
        ev_stop, emit_stop = _collector()
        await run_true_pi_agent(
            prompt="unpriced paid tool", principal=principal, emit=emit_stop, is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0, max_seconds=10, backend_model="no-such-model-xyz", max_millipoints=10_000,
                millipoints_for_usage=millipoints_for_usage, tool_millipoints_for_run=tool_millipoints_for_run,
            ),
            transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(500, 100)], assistant_text=""),
            run_id="run-unpriced-paid-tool",
        )
        assert [p for k, p in ev_stop if k == "run.status"][-1]["code"] == "spend.stop"
        assert [p for k, p in ev_stop if k == "run.spend"][-1]["millipoints"] == 14_500
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_spend_cap_bill_to_personal_vs_school(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1581: personal LLM bills 0 points while metered tool rows still count against spend_cap."""
    from app.settings import get_settings, millipoints_for_usage, tool_millipoints_for_run
    from pico_orchestrator import provider
    from pico_orchestrator.true_pi import runtime as runtime_mod

    usage = {"prompt_tokens": 100_000, "completion_tokens": 20_000, "total_tokens": 120_000}
    assert millipoints_for_usage({**usage, "bill_to": "personal"}, "gemini-3.8-flash") == 0
    school_milli = millipoints_for_usage({**usage, "bill_to": "school"}, "gemini-3.8-flash")
    assert school_milli is not None and school_milli > 0

    personal_cfg = provider.ProviderConfig(
        name="personal", base_url="https://personal.example/v1", api_key="k", model="gemini-3.8-flash"
    )
    monkeypatch.setattr(runtime_mod, "resolve_provider", lambda: personal_cfg)
    await _init_ledger_db(tmp_path, monkeypatch)
    try:
        ev_free, emit_free = _collector()
        await run_true_pi_agent(
            prompt="personal llm", principal=Principal(), emit=emit_free, is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0, max_seconds=1, backend_model="gemini-3.8-flash", max_millipoints=10_000,
                millipoints_for_usage=millipoints_for_usage, tool_millipoints_for_run=tool_millipoints_for_run,
            ),
            transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(100_000, 20_000)], assistant_text=""),
            run_id="run-personal-llm-only",
        )
        assert [p for k, p in ev_free if k == "run.status"][-1]["code"] == "wall.stop"

        await _add_search_row("run-personal-with-tool", bill_to="school")  # 14,500 >= 10,000
        ev_tool, emit_tool = _collector()
        await run_true_pi_agent(
            prompt="personal llm + search", principal=Principal(), emit=emit_tool, is_cancelled=_not_cancelled,
            caps=RunCaps(
                min_artifacts=0, max_seconds=10, backend_model="gemini-3.8-flash", max_millipoints=10_000,
                millipoints_for_usage=millipoints_for_usage, tool_millipoints_for_run=tool_millipoints_for_run,
            ),
            transport=FakeTransport(scripted=[{"type": "agent_start"}, *_turn(100_000, 20_000)], assistant_text=""),
            run_id="run-personal-with-tool",
        )
        assert [p for k, p in ev_tool if k == "run.status"][-1]["code"] == "spend.stop"
        assert [p for k, p in ev_tool if k == "run.spend"][-1]["millipoints"] == 14_500
    finally:
        get_settings.cache_clear()
