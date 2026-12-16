"""Durable job unit tests (package B) — offline-friendly where possible."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

ROOT = Path(__file__).resolve().parents[2]
_ORCH = ROOT / "services" / "orchestrator" / "pico_orchestrator"


def _load_isolated(name: str, path: Path):
    if "pico_orchestrator" not in sys.modules:
        pkg = types.ModuleType("pico_orchestrator")
        pkg.__path__ = [str(_ORCH)]  # type: ignore[attr-defined]
        sys.modules["pico_orchestrator"] = pkg
    if name.endswith("run_types") and "pico_orchestrator.provider" not in sys.modules:
        stub = types.ModuleType("pico_orchestrator.provider")

        class ProviderConfig:
            pass

        def resolve_provider():
            return None

        stub.ProviderConfig = ProviderConfig
        stub.resolve_provider = resolve_provider
        sys.modules["pico_orchestrator.provider"] = stub
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_durable_tier_defaults() -> None:
    _load_isolated("pico_orchestrator.run_types", _ORCH / "run_types.py")
    caps_mod = _load_isolated("pico_orchestrator.run_caps", _ORCH / "run_caps.py")
    assert caps_mod.DURABLE_MAX_SECONDS == 21_600
    assert caps_mod.DURABLE_MAX_SECONDS >= caps_mod.DELIVERY_MAX_SECONDS
    durable = caps_mod.caps_for_tier("durable")
    delivery = caps_mod.caps_for_tier("delivery")
    assert durable.max_seconds >= 1800
    assert durable.max_seconds > delivery.max_seconds
    pub = caps_mod.spend_caps_public(
        delivery_seconds=900,
        delivery_tokens=32000,
        delivery_steps=24,
        delivery_retries=2,
        short_seconds=120,
        short_tokens=8000,
        durable_seconds=3600,
        detach_on_disconnect=True,
    )
    assert pub["durable"]["max_seconds"] == 3600
    assert pub["durable"]["detach_on_disconnect"] is True


def test_settings_detach_default_true() -> None:
    sys.path.insert(0, str(ROOT / "services" / "api"))
    try:
        from app.settings import Settings
    except ModuleNotFoundError as exc:
        import pytest

        pytest.skip(f"settings deps unavailable: {exc}")
    s = Settings(_env_file=None)
    assert s.pico_run_detach_on_disconnect is True
    assert s.pico_run_durable_max_seconds == 21_600
    d = s.durable_run_caps()
    assert d.max_seconds == 21_600
    snap = s.spend_caps_dict()
    assert snap["durable"]["detach_on_disconnect"] is True


@pytest.fixture
async def stream_runs(tmp_path, monkeypatch):
    """Real handler, ledger and finalizer; gate the runtime without model calls."""
    from app import db, run_service
    from app import openai_compat as oc
    from app.auth import issue_test_token
    from app.settings import get_settings
    from pico_orchestrator import runtime
    from pico_orchestrator.run_types import RunResult

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'stream.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "production")
    monkeypatch.setenv("PICO_ACCEPT_TEST_ISSUER", "true")
    monkeypatch.setenv("PICO_RUN_DETACH_ON_DISCONNECT", "true")
    monkeypatch.setenv("PICO_ALLOWED_MODELS", "pico-fast")
    monkeypatch.setenv("PICO_RUN_MAX_SECONDS", "900")
    monkeypatch.setenv("PICO_RUN_DURABLE_MAX_SECONDS", "3600")
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    get_settings.cache_clear()
    await db.init_db()
    controls = []
    bg_tasks = []
    real_track = run_service._track_inflight
    real_runtime = runtime.run_agent_runtime

    def track(task):
        bg_tasks.append(task)
        real_track(task)

    monkeypatch.setattr(run_service, "_track_inflight", track)

    async def fake_runtime(*, principal, emit, is_cancelled, caps, run_id, **kwargs):
        control = next(c for c in controls if c.member == principal.membership_id)
        control.task = asyncio.current_task()
        control.run_id = run_id
        control.is_cancelled = is_cancelled
        control.caps = caps
        try:
            if control.hosted:
                return await real_runtime(
                    principal=principal, emit=emit, is_cancelled=is_cancelled,
                    caps=caps, run_id=run_id, **kwargs,
                )
            if control.transport is not None:
                from pico_orchestrator.true_pi.runtime import run_true_pi_agent

                result = await run_true_pi_agent(
                    prompt="继续说明", principal=principal, emit=emit, is_cancelled=is_cancelled,
                    caps=caps, run_id=run_id, transport=control.transport,
                )
                control.cancel_seen = await is_cancelled()
                return result
            await emit("run.status", {"status": "running", "runtime": "pi-true"})
            # Existing live-spend ledger: a model call finished before the stop.
            await emit("agent.step", {"phase": "turn_end", "usage": control.usage})
            await emit("message.stream", {"text": "第一段"})
            released = asyncio.create_task(control.release.wait())
            try:
                while not released.done():
                    if await is_cancelled():
                        control.cancel_seen = True
                        return RunResult(status="cancelled", final_text="",
                                         token_usage=control.usage)
                    await asyncio.wait({released}, timeout=0.01)
            finally:
                released.cancel()
                with suppress(asyncio.CancelledError):
                    await released
            control.steps.append("next model/tool")
            await emit("message.stream", {"text": "第二段"})
            return RunResult(status="succeeded", final_text="第一段第二段",
                             token_usage=control.usage)
        except asyncio.CancelledError:
            control.cancel_seen = await is_cancelled()
            raise
        finally:
            # Async cleanup must finish before the stream teardown returns.
            async with db.session_factory()() as session:
                await session.get(db.RunRow, run_id)
            control.cleaned = True

    monkeypatch.setattr(runtime, "run_agent_runtime", fake_runtime)
    # Keep the production sidebar hook from wrapping our per-test runtime twice.
    monkeypatch.setattr(runtime, "_edu_sidebar_pi_hint", True, raising=False)

    async def open_stream(
        *, sidebar=True, member="member-a", detach=True, transport=None, hosted=False,
        real_dispatch=False,
    ):
        if real_dispatch:
            # Preserve the real selector identity through the fixture's observer.
            fake_runtime.__wrapped__ = real_runtime
        control = SimpleNamespace(
            member=member, release=asyncio.Event(), task=None, run_id=None,
            steps=[], cancel_seen=False, cleaned=False, transport=transport, bg_tasks=bg_tasks,
            hosted=hosted or real_dispatch,
            usage={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
        )
        controls.append(control)
        messages = [oc.ChatMessage(role="user", content="继续说明")]
        if sidebar:
            messages.insert(0, oc.ChatMessage(role="system", content=oc.EDU_SIDEBAR_MARK))
        settings = get_settings().model_copy(update={"pico_run_detach_on_disconnect": detach})
        control.response = await oc.chat_completions(
            body=oc.ChatCompletionRequest(model="pico-fast", stream=True, messages=messages),
            authorization=f"Bearer {issue_test_token(school_id='school-a', membership_id=member)}",
            x_conversation_id=f"conversation-{member}", x_workspace_id=None,
            x_pico_membership_id=None, x_pico_display_name=None, x_pico_output=None,
            x_pico_plan=None, settings=settings, request=None,
        )
        control.stream = control.response.body_iterator
        return control

    yield open_stream
    for control in controls:
        control.release.set()
        if control.transport is not None and control.task and not control.task.done():
            control.task.cancel()
    results = await asyncio.gather(*bg_tasks, return_exceptions=True)
    assert all(result is None or isinstance(result, asyncio.CancelledError) for result in results)
    for control in controls:
        # A shutdown-cancelled workbench task is re-awaited by generator teardown.
        with suppress(asyncio.CancelledError):
            await control.stream.aclose()
    await db._engine.dispose()
    get_settings.cache_clear()


async def _first_delta(control):
    assert b'"role": "assistant"' in await anext(control.stream)

    async def read_text():
        async for wire in control.stream:
            if "第一段" in wire.decode():
                return
        pytest.fail("stream ended before the first model text")

    await asyncio.wait_for(read_text(), timeout=5)


async def _disconnect(control, mode):
    if mode == "asgi":
        disconnected = asyncio.Event()

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if "第一段" in message.get("body", b"").decode():
                disconnected.set()

        await asyncio.wait_for(
            control.response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send),
            timeout=5,
        )
        return
    await _first_delta(control)
    if mode == "close":
        await control.stream.aclose()
    else:
        with pytest.raises((asyncio.CancelledError, StopAsyncIteration)):
            await control.stream.athrow(asyncio.CancelledError())


async def _stream_rows(control):
    from app import db

    async with db.session_factory()() as session:
        run = await session.get(db.RunRow, control.run_id)
        events = (await session.scalars(
            select(db.EventRow).where(db.EventRow.run_id == control.run_id)
            .order_by(db.EventRow.seq)
        )).all()
        usage = (await session.scalars(
            select(db.UsageEventRow).where(db.UsageEventRow.run_id == control.run_id)
        )).all()
    return run, [(e.type, json.loads(e.payload_json)) for e in events], usage


@pytest.mark.parametrize("mode", ["close", "cancel", "asgi"])
@pytest.mark.parametrize("detach", [True, False])
async def test_sidebar_disconnect_cancels_and_waits_for_cleanup(stream_runs, mode, detach):
    control = await stream_runs(detach=detach)
    await _disconnect(control, mode)
    run, events, usage = await _stream_rows(control)
    assert not any(kind == "run.client_detached" for kind, _ in events)
    assert run.cancel_requested and run.status == "cancelled"
    assert ("run.client_gone", {"source": "stream"}) in events
    assert control.task.done() and control.bg_tasks[0].cancelled()
    assert control.cancel_seen and await control.is_cancelled()
    assert control.cleaned and control.steps == []
    assert len(usage) == 1
    assert usage[0].prompt_tokens == 120 and usage[0].completion_tokens == 30
    assert not usage[0].tokens_unknown


@pytest.mark.parametrize("sidebar", [True, False])
async def test_stream_finishes_with_delta_done_and_matching_policy(stream_runs, sidebar):
    control = await stream_runs(sidebar=sidebar)
    await _first_delta(control)
    control.release.set()
    wire = b"".join([piece async for piece in control.stream])
    assert "第二段" in wire.decode() and wire.endswith(b"data: [DONE]\n\n")
    run, events, usage = await _stream_rows(control)
    assert run.status == "succeeded" and not run.cancel_requested
    assert run.request_message_id is None
    assert not any(kind in {"run.client_gone", "run.client_detached"} for kind, _ in events)
    durable = next(payload for kind, payload in events if kind == "run.durable")
    assert durable["detach_on_disconnect"] is (not sidebar)
    assert control.caps.max_seconds == durable["max_seconds"] == (900 if sidebar else 3600)
    assert len(usage) == 1 and usage[0].prompt_tokens == 120


@pytest.mark.parametrize("mode", ["close", "cancel", "asgi"])
async def test_workbench_disconnect_keeps_cloud_run(stream_runs, mode):
    control = await stream_runs(sidebar=False)
    await _disconnect(control, mode)
    run, events, _ = await _stream_rows(control)
    assert run.status == "running" and not run.cancel_requested
    assert any(kind == "run.client_detached" for kind, _ in events)
    assert not control.task.done() and not control.cancel_seen
    control.release.set()
    await asyncio.wait_for(control.task, timeout=5)
    run, _, _ = await _stream_rows(control)
    assert run.status == "succeeded" and control.steps == ["next model/tool"]


async def test_sidebar_disconnect_isolated_from_other_members_and_workbench(stream_runs):
    a, b, c = await asyncio.gather(
        stream_runs(member="member-a"),
        stream_runs(sidebar=False, member="member-b"),
        stream_runs(member="member-c"),
    )
    await asyncio.gather(*(_first_delta(control) for control in (a, b, c)))
    await a.stream.aclose()
    assert a.task.done() and a.cancel_seen and a.cleaned
    for control in (b, c):
        assert not control.task.done() and not await control.is_cancelled()
        control.release.set()
    wires = await asyncio.gather(*(_collect_stream(control) for control in (b, c)))
    assert all(wire.endswith(b"data: [DONE]\n\n") for wire in wires)
    rows = await asyncio.gather(*(_stream_rows(control) for control in (a, b, c)))
    assert [row[0].status for row in rows] == ["cancelled", "succeeded", "succeeded"]


async def _collect_stream(control):
    return b"".join([piece async for piece in control.stream])


@pytest.mark.parametrize("sidebar", [True, False])
async def test_disconnect_after_completion_preserves_success_and_is_idempotent(stream_runs, sidebar):
    control = await stream_runs(sidebar=sidebar)
    await _first_delta(control)
    control.release.set()
    await asyncio.wait_for(control.bg_tasks[0], timeout=5)
    await control.stream.aclose()
    await control.stream.aclose()
    run, events, _ = await _stream_rows(control)
    assert run.status == "succeeded" and not run.cancel_requested
    assert not any(kind in {"run.client_gone", "run.client_detached"} for kind, _ in events)


async def test_disconnect_during_success_metering_preserves_usage(stream_runs, monkeypatch):
    from app import run_service, usage_ledger

    metering = asyncio.Event()
    release_meter = asyncio.Event()
    cancel_attempted = asyncio.Event()
    real_meter = usage_ledger.emit_llm_usage_after_run
    real_cancel = run_service.request_cancel

    async def meter(*args, **kwargs):
        metering.set()
        await release_meter.wait()
        await real_meter(*args, **kwargs)

    async def request_cancel(*args, **kwargs):
        try:
            return await real_cancel(*args, **kwargs)
        finally:
            cancel_attempted.set()

    monkeypatch.setattr(usage_ledger, "emit_llm_usage_after_run", meter)
    monkeypatch.setattr(run_service, "request_cancel", request_cancel)
    control = await stream_runs()
    await _first_delta(control)
    control.release.set()
    await asyncio.wait_for(metering.wait(), timeout=5)
    closing = asyncio.create_task(control.stream.aclose())
    try:
        await asyncio.wait_for(cancel_attempted.wait(), timeout=5)
    finally:
        release_meter.set()
        await closing
    run, _, usage = await _stream_rows(control)
    assert run.status == "succeeded" and not run.cancel_requested
    assert len(usage) == 1 and usage[0].prompt_tokens == 120


async def test_sidebar_disconnect_closes_true_pi_and_keeps_spent_usage(stream_runs):
    from pico_orchestrator.true_pi.client import FakeTransport

    transport = FakeTransport(scripted=[
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": {
            "role": "assistant", "content": [],
            "usage": {"input": 120, "output": 30, "totalTokens": 150},
        }},
        {"type": "turn_end"},
        {"type": "text_delta", "delta": "第一段"},
    ])
    control = await stream_runs(transport=transport)
    await _disconnect(control, "close")
    run, _, usage = await _stream_rows(control)
    assert transport._closed and control.cleaned and control.cancel_seen
    assert run.status == "cancelled" and run.cancel_requested
    assert len(usage) == 1 and usage[0].prompt_tokens == 120
    assert usage[0].completion_tokens == 30 and not usage[0].tokens_unknown


def _mid_tool_transport():
    from pico_orchestrator.true_pi.client import FakeTransport

    call = {
        "role": "assistant", "content": [],
        "usage": {"input": 50_000, "output": 1_000, "totalTokens": 51_000},
    }
    return FakeTransport(scripted=[
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": call},
        {"type": "turn_end", "message": call},
        {"type": "turn_start"},
        {"type": "message_end", "message": call},
        {"type": "tool_execution_start", "toolCallId": "t2", "toolName": "bash",
         "args": {"command": "python build_ppt.py"}},
        {"type": "text_delta", "delta": "第一段"},
    ])


async def test_disconnect_during_runtime_close_waits_for_all_cleanup(stream_runs, monkeypatch):
    from app import run_service

    transport = _mid_tool_transport()
    close_started, release_close, bg_cancelled = (asyncio.Event() for _ in range(3))
    cleanup = []
    real_close = transport.close
    real_request_cancel = run_service.request_cancel

    async def close(*, kill=True):
        close_started.set()
        try:
            await release_close.wait()
        except asyncio.CancelledError:
            cleanup.append("interrupted")
            raise
        await real_close(kill=kill)
        cleanup.extend(["transport closed", "remaining cleanup"])

    async def request_cancel(session, run):
        result = await real_request_cancel(session, run)
        # Deterministically let the runtime's own stop poll enter finally first.
        await asyncio.wait_for(close_started.wait(), timeout=5)
        return result

    monkeypatch.setattr(transport, "close", close)
    monkeypatch.setattr(run_service, "request_cancel", request_cancel)
    control = await stream_runs(transport=transport)
    closing = None
    try:
        await _first_delta(control)
        bg_task = control.bg_tasks[0]
        real_bg_cancel = bg_task.cancel

        def cancel(*args, **kwargs):
            bg_cancelled.set()
            return real_bg_cancel(*args, **kwargs)

        monkeypatch.setattr(bg_task, "cancel", cancel)
        closing = asyncio.create_task(control.stream.aclose())
        await asyncio.wait_for(bg_cancelled.wait(), timeout=5)
        assert close_started.is_set() and not transport._closed
    finally:
        release_close.set()
        if closing is not None:
            await asyncio.wait_for(closing, timeout=5)
    assert cleanup == ["transport closed", "remaining cleanup"]
    assert transport._closed and control.cleaned and bg_task.done()
    run, _, _ = await _stream_rows(control)
    assert run.status == "cancelled" and run.cancel_requested


@pytest.mark.parametrize("mode", ["close", "cancel", "asgi"])
async def test_disconnect_mid_tool_bills_current_message_usage(stream_runs, mode):
    transport = _mid_tool_transport()
    control = await stream_runs(transport=transport)
    await _disconnect(control, mode)
    run, _, usage = await _stream_rows(control)
    assert run.status == "cancelled" and run.cancel_requested
    assert transport._closed and control.cleaned
    assert len(usage) == 1 and not usage[0].tokens_unknown
    assert usage[0].prompt_tokens == 100_000
    assert usage[0].completion_tokens == 2_000
    assert json.loads(run.token_usage_json)["total_tokens"] == 102_000


@pytest.mark.parametrize("sidebar", [True, False])
async def test_shutdown_cancellation_waits_for_cleanup_before_resume(
    stream_runs, monkeypatch, sidebar
):
    from app import run_resume

    control = await stream_runs(sidebar=sidebar)
    await _first_delta(control)
    kept = []

    async def keep_for_resume(run_id):
        assert control.cleaned
        kept.append(run_id)
        return True

    monkeypatch.setattr(run_resume, "shutting_down", lambda: True)
    monkeypatch.setattr(run_resume, "keep_for_resume", keep_for_resume)
    bg_task = control.bg_tasks[0]
    bg_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(bg_task, timeout=5)
    run, _, usage = await _stream_rows(control)
    assert kept == [control.run_id]
    assert run.status == "running" and not run.cancel_requested and usage == []


@pytest.mark.parametrize("phase", ["model", "tool"])
@pytest.mark.parametrize("forced", [True, False])
@pytest.mark.parametrize("mode", ["close", "cancel", "asgi"])
@pytest.mark.parametrize("completed_calls", [1, 2])
async def test_hosted_disconnect_interrupts_inflight_execution(
    stream_runs, monkeypatch, phase, forced, mode, completed_calls
):
    from pico_orchestrator import pi_runtime

    # Exercise both the explicit rollback and the ordinary hosted selection.
    monkeypatch.setenv("PICO_HOSTED_LOOP", "1" if forced else "0")
    monkeypatch.setenv("PICO_TRUE_PI_DEFAULT", "0")
    monkeypatch.setenv("PICO_TRUE_PI_BYPASS", "0")
    monkeypatch.setenv("PICO_TRUE_PI_CANARY", "")
    provider = SimpleNamespace(name="deepseek", model="deepseek-flash")
    started, interrupted, release_cleanup = (asyncio.Event() for _ in range(3))
    disconnect_sent = asyncio.Event()
    cleanup_finished = asyncio.Event()
    calls = []

    async def in_flight():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()
            await release_cleanup.wait()
            cleanup_finished.set()

    async def create(**kwargs):
        calls.append("model")
        if phase == "model" and calls.count("model") == completed_calls + 1:
            await in_flight()
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
            choices=[SimpleNamespace(message=SimpleNamespace(
                content="第一段", tool_calls=[SimpleNamespace(
                    id="t1", function=SimpleNamespace(name="web_search", arguments='{}')
                )],
            ))],
        )

    async def call_once(provider, kind, invoke):
        return await invoke()

    class Gateway:
        def restricted_to(self, allowed):
            return self

        async def invoke(self, principal, name, arguments):
            calls.append("tool")
            if phase == "tool" and calls.count("tool") == completed_calls:
                await in_flight()
            return {"retrieved": False}

    monkeypatch.setattr(pi_runtime, "resolve_provider", lambda: provider)
    monkeypatch.setattr(pi_runtime, "_llm_client", lambda _: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    ))
    monkeypatch.setattr(pi_runtime, "call_once", call_once)
    monkeypatch.setattr(pi_runtime, "build_default_gateway", lambda _: Gateway())
    monkeypatch.setattr(pi_runtime, "openai_tool_schemas", lambda *a, **k: [])
    control = await stream_runs(hosted=True)

    async def disconnect():
        if mode == "asgi":
            async def receive():
                await started.wait()
                disconnect_sent.set()
                return {"type": "http.disconnect"}

            async def send(message):
                return None

            await control.response(
                {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send
            )
        else:
            await _first_delta(control)
            await started.wait()
            disconnect_sent.set()
            if mode == "close":
                await control.stream.aclose()
            else:
                with pytest.raises(asyncio.CancelledError):
                    await control.stream.athrow(asyncio.CancelledError())

    closing = asyncio.create_task(disconnect())
    try:
        # Preparation and completed model/tool calls precede the disconnect.
        # Only start the interruption deadline once the disconnect is sent.
        await asyncio.wait_for(disconnect_sent.wait(), timeout=5)
        await asyncio.wait_for(interrupted.wait(), timeout=1)
        assert not closing.done()
        run, events, _ = await _stream_rows(control)
        assert run.status == "cancelled" and run.cancel_requested
        assert ("run.client_gone", {"source": "stream"}) in events
        assert not any(kind == "run.client_detached" for kind, _ in events)
    finally:
        release_cleanup.set()
        # On a red run, let the still-running hosted request finish unwinding
        # so fixture cleanup does not keep the test process alive.
        if not interrupted.is_set() and control.task is not None and not control.task.done():
            control.task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(closing, timeout=5)
    assert cleanup_finished.is_set() and control.cleaned and control.task.done()
    assert control.cancel_seen and await control.is_cancelled()
    assert control.bg_tasks[0].cancelled()
    assert calls == ["model", "tool"] * completed_calls + (["model"] if phase == "model" else [])
    run, _, usage = await _stream_rows(control)
    assert len(usage) == 1 and not usage[0].tokens_unknown
    assert usage[0].prompt_tokens == 120 * completed_calls
    assert usage[0].completion_tokens == 30 * completed_calls
    assert json.loads(run.token_usage_json)["total_tokens"] == 150 * completed_calls


@pytest.mark.parametrize("sidebar", [True, False])
@pytest.mark.parametrize("known_usage", [True, False])
async def test_shutdown_without_resume_bills_committed_usage(
    stream_runs, monkeypatch, sidebar, known_usage
):
    from app import run_resume
    from app.settings import get_settings

    # Actual keep_for_resume rejects an exhausted/disabled resume budget.
    monkeypatch.setenv("PICO_RUN_RESTART_RESUME_MAX", "0")
    get_settings.cache_clear()
    monkeypatch.setattr(run_resume, "shutting_down", lambda: True)
    control = await stream_runs(sidebar=sidebar)
    if not known_usage:
        control.usage = None
    await _first_delta(control)
    bg_task = control.bg_tasks[0]
    bg_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(bg_task, timeout=5)
    run, _, usage = await _stream_rows(control)
    assert run.status == "cancelled" and control.cleaned
    assert len(usage) == 1
    assert bool(usage[0].tokens_unknown) is (not known_usage)
    if known_usage:
        assert usage[0].prompt_tokens == 120 and usage[0].completion_tokens == 30
        assert json.loads(run.token_usage_json)["total_tokens"] == 150


@pytest.mark.parametrize("second_cancel", [False, True])
@pytest.mark.parametrize("cleanup_phase", ["client", "tool_server"])
async def test_true_pi_disconnect_before_first_output_protects_cleanup(
    stream_runs, monkeypatch, tmp_path, second_cancel, cleanup_phase
):
    from app import run_service
    from pico_orchestrator import provider, runtime
    from pico_orchestrator.true_pi import config
    from pico_orchestrator.true_pi import runtime as true_runtime
    from pico_orchestrator.true_pi.client import FakeTransport

    monkeypatch.setenv("PICO_HOSTED_LOOP", "0")
    monkeypatch.setenv("PICO_TRUE_PI_DEFAULT", "1")
    monkeypatch.setenv("PICO_TRUE_PI_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("PICO_TRUE_PI_MEMORY_ROOT", str(tmp_path / "memory"))
    monkeypatch.setattr(runtime, "_PI_IMPL", None)
    monkeypatch.setattr(config, "true_pi_available", lambda: True)
    monkeypatch.setattr(provider, "resolve_provider", lambda: provider.ProviderConfig(
        name="deepseek", api_key="offline-test", base_url="http://127.0.0.1:1/v1",
        model="deepseek-flash",
    ))
    monkeypatch.setattr(true_runtime, "resolve_provider", provider.resolve_provider)
    transport = FakeTransport(scripted=[
        {"type": "agent_start"}, {"type": "turn_start"},
        {"type": "message_end", "message": {
            "role": "assistant", "content": [],
            "usage": {"input": 120, "output": 30, "totalTokens": 150},
        }},
        {"type": "turn_end"},
    ])
    monkeypatch.setattr(transport, "prepare_agent_home", lambda: None, raising=False)
    monkeypatch.setattr(true_runtime, "SubprocessTransport", lambda **kwargs: transport)
    buffered, disconnect, close_started, stop_started, bg_cancelled = (
        asyncio.Event() for _ in range(5)
    )
    release_close, release_stop = asyncio.Event(), asyncio.Event()
    gates, servers, cleanup, cancel_calls = [], [], [], []
    real_gate_emit = true_runtime._FailoverGate.emit
    real_close = transport.close
    real_stop = true_runtime.ToolServer.stop
    real_request_cancel = run_service.request_cancel

    async def gate_emit(gate, kind, payload):
        await real_gate_emit(gate, kind, payload)
        if kind == "agent.step" and payload.get("phase") == "turn_end":
            gates.append(gate)
            buffered.set()

    async def close(*, kill=True):
        close_started.set()
        await release_close.wait()
        await real_close(kill=kill)
        cleanup.append("client.close")

    async def stop(server):
        servers.append(server)
        stop_started.set()
        await release_stop.wait()
        await real_stop(server)
        cleanup.append("tool_server.stop")

    async def request_cancel(session, run):
        result = await real_request_cancel(session, run)
        # Stop poll reaches finally while run.status is still held by the gate.
        await asyncio.wait_for(close_started.wait(), timeout=5)
        return result

    monkeypatch.setattr(true_runtime._FailoverGate, "emit", gate_emit)
    monkeypatch.setattr(transport, "close", close)
    monkeypatch.setattr(true_runtime.ToolServer, "stop", stop)
    monkeypatch.setattr(run_service, "request_cancel", request_cancel)
    control = await stream_runs(real_dispatch=True)

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        return None

    closing = asyncio.create_task(control.response(
        {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send
    ))
    try:
        await asyncio.wait_for(buffered.wait(), timeout=5)
        assert len(gates) == 1 and not gates[0].live
        _, events, _ = await _stream_rows(control)
        assert not any(kind == "run.status" for kind, _ in events)
        real_runtime_cancel = control.task.cancel
        real_bg_cancel = control.bg_tasks[0].cancel

        def cancel_runtime(*args, **kwargs):
            cancel_calls.append("runtime")
            return real_runtime_cancel(*args, **kwargs)

        def cancel_bg(*args, **kwargs):
            bg_cancelled.set()
            return real_bg_cancel(*args, **kwargs)

        monkeypatch.setattr(control.task, "cancel", cancel_runtime)
        monkeypatch.setattr(control.bg_tasks[0], "cancel", cancel_bg)
        disconnect.set()
        await asyncio.wait_for(bg_cancelled.wait(), timeout=5)
        if cleanup_phase == "tool_server":
            release_close.set()
            await asyncio.wait_for(stop_started.wait(), timeout=5)
        if second_cancel:
            # A second shutdown/drain cancel must not propagate into cleanup.
            control.bg_tasks[0].cancel()
            await asyncio.wait({control.bg_tasks[0]}, timeout=0.05)
        assert not closing.done()
    finally:
        release_close.set()
        release_stop.set()
        await asyncio.wait_for(closing, timeout=5)
    assert cancel_calls == []
    assert cleanup == ["client.close", "tool_server.stop"]
    assert transport._closed and control.cleaned and control.task.done()
    assert len(servers) == 1 and servers[0]._server is None
    run, _, usage = await _stream_rows(control)
    assert run.status == "cancelled" and run.cancel_requested
    assert len(usage) == 1 and not usage[0].tokens_unknown
    assert usage[0].prompt_tokens == 120 and usage[0].completion_tokens == 30


@pytest.mark.parametrize("mode", ["close", "cancel", "asgi"])
async def test_kimi_disconnect_bills_last_cumulative_usage(stream_runs, monkeypatch, mode):
    from app.settings import get_settings
    from pico_orchestrator import runtime

    monkeypatch.setenv("PICO_PI_AGENT_RUNTIME", "0")
    monkeypatch.setenv("PICO_LEGACY_KIMI_AGENT_RUNTIME", "1")
    monkeypatch.setenv("PICO_KIMI_AGENT_CANARY_MEMBERSHIP_IDS", "")
    get_settings.cache_clear()
    interrupted = asyncio.Event()

    async def kimi(*, emit, **kwargs):
        await emit("run.status", {"status": "running", "runtime": "kimi-agent"})
        for step, multiple in enumerate((1, 2), start=1):
            await emit("agent.step", {"phase": "model", "step": step})
            await emit("run.usage", {
                "input_tokens": 120, "output_tokens": 30, "total_tokens": 150,
                "cumulative_input_tokens": 120 * multiple,
                "cumulative_output_tokens": 30 * multiple,
                "cumulative_total_tokens": 150 * multiple,
                "cumulative_input_cache_read": 20 * multiple,
                "cumulative_input_cache_creation": 10 * multiple,
            })
        # Kimi also emits context-only StatusUpdates without cumulative counters.
        await emit("run.usage", {"context_usage": 0.2})
        await emit("message.delta", {"text": "第一段"})
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()

    monkeypatch.setattr(runtime, "_KIMI_IMPL", kimi)
    control = await stream_runs(real_dispatch=True)
    await _disconnect(control, mode)
    assert interrupted.is_set() and control.cleaned and control.task.cancelled()
    run, _, usage = await _stream_rows(control)
    assert run.status == "cancelled" and run.cancel_requested
    assert len(usage) == 1 and not usage[0].tokens_unknown
    assert usage[0].prompt_tokens == 240 and usage[0].completion_tokens == 60
    assert usage[0].total_tokens == 300
    extra = json.loads(usage[0].extra_json)
    assert extra["cached_tokens"] == 40 and extra["cache_write_tokens"] == 20


@pytest.mark.parametrize("runtime_kind", ["hosted", "kimi"])
@pytest.mark.parametrize("committed_calls", [0, 1])
@pytest.mark.parametrize("second_cancel", [False, True])
async def test_disconnect_during_usage_commit_preserves_paid_calls(
    stream_runs, monkeypatch, runtime_kind, committed_calls, second_cancel
):
    from app import openai_compat as oc
    from app.settings import get_settings
    from pico_orchestrator import pi_runtime, runtime

    monkeypatch.setenv("PICO_HOSTED_LOOP", "1")
    monkeypatch.setenv("PICO_PI_AGENT_RUNTIME", "1" if runtime_kind == "hosted" else "0")
    monkeypatch.setenv("PICO_LEGACY_KIMI_AGENT_RUNTIME", "1")
    monkeypatch.setenv("PICO_KIMI_AGENT_CANARY_MEMBERSHIP_IDS", "")
    get_settings.cache_clear()
    writing, release_write, interrupted, committed, disconnect, cancel_sent = (
        asyncio.Event() for _ in range(6)
    )
    calls = []
    usage_writes = 0
    real_append = oc.append_event

    async def append(session, run_id, event_type, payload, **kwargs):
        nonlocal usage_writes
        if event_type == "run.usage":
            usage_writes += 1
            if usage_writes == committed_calls + 1:
                # Model usage is already known, but the ledger writer has not committed.
                writing.set()
                try:
                    await release_write.wait()
                except asyncio.CancelledError:
                    interrupted.set()
                    raise
                row = await real_append(session, run_id, event_type, payload, **kwargs)
                committed.set()
                return row
        return await real_append(session, run_id, event_type, payload, **kwargs)

    monkeypatch.setattr(oc, "append_event", append)

    async def kimi(*, emit, **kwargs):
        await emit("run.status", {"status": "running", "runtime": "kimi-agent"})
        for step in range(1, committed_calls + 2):
            calls.append("model")
            await emit("agent.step", {"step": step, "phase": "model"})
            await emit("run.usage", {
                "input_tokens": 120, "output_tokens": 30, "total_tokens": 150,
                "cumulative_input_tokens": 120 * step,
                "cumulative_output_tokens": 30 * step,
                "cumulative_total_tokens": 150 * step,
                "cumulative_input_cache_read": 20 * step,
                "cumulative_input_cache_creation": 10 * step,
            })
            calls.append("tool")
        await asyncio.Event().wait()

    async def create(**kwargs):
        calls.append("model")
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30),
            choices=[SimpleNamespace(message=SimpleNamespace(
                content="第一段", tool_calls=[SimpleNamespace(
                    id="t1", function=SimpleNamespace(name="web_search", arguments='{}')
                )],
            ))],
        )

    async def call_once(provider, kind, invoke):
        return await invoke()

    class Gateway:
        def restricted_to(self, allowed):
            return self

        async def invoke(self, principal, name, arguments):
            calls.append("tool")
            return {"retrieved": False}

    monkeypatch.setattr(runtime, "_KIMI_IMPL", kimi)
    monkeypatch.setattr(pi_runtime, "resolve_provider", lambda: SimpleNamespace(
        name="deepseek", model="deepseek-flash"
    ))
    monkeypatch.setattr(pi_runtime, "_llm_client", lambda _: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    ))
    monkeypatch.setattr(pi_runtime, "call_once", call_once)
    monkeypatch.setattr(pi_runtime, "build_default_gateway", lambda _: Gateway())
    monkeypatch.setattr(pi_runtime, "openai_tool_schemas", lambda *a, **k: [])
    control = await stream_runs(real_dispatch=True)

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        return None

    closing = asyncio.create_task(control.response(
        {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send
    ))
    try:
        await asyncio.wait_for(writing.wait(), timeout=5)
        real_cancel = control.task.cancel

        def cancel(*args, **kwargs):
            cancel_sent.set()
            return real_cancel(*args, **kwargs)

        monkeypatch.setattr(control.task, "cancel", cancel)
        disconnect.set()
        await asyncio.wait_for(cancel_sent.wait(), timeout=5)
        if second_cancel:
            control.bg_tasks[0].cancel()
        await asyncio.wait({control.task}, timeout=0.05)
        run, events, usage = await _stream_rows(control)
        assert run.status == "cancelled" and run.cancel_requested
        assert ("run.client_gone", {"source": "stream"}) in events
        assert sum(kind == "run.usage" for kind, _ in events) == committed_calls
        assert not interrupted.is_set()
        assert not closing.done() and not control.task.done() and not usage
    finally:
        release_write.set()
        await asyncio.wait_for(closing, timeout=5)
    assert committed.is_set() and control.cleaned and control.task.cancelled()
    assert calls == ["model", "tool"] * committed_calls + ["model"]
    run, _, usage = await _stream_rows(control)
    assert len(usage) == 1 and not usage[0].tokens_unknown
    assert usage[0].prompt_tokens == 120 * (committed_calls + 1)
    assert usage[0].completion_tokens == 30 * (committed_calls + 1)
    assert usage[0].total_tokens == 150 * (committed_calls + 1)
    if runtime_kind == "kimi":
        extra = json.loads(usage[0].extra_json)
        assert extra["cached_tokens"] == 20 * (committed_calls + 1)
        assert extra["cache_write_tokens"] == 10 * (committed_calls + 1)
