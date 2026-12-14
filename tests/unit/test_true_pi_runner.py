"""#1627: RunnerTransport.close() must isolate a cancelled reader and finish cleanup."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pico_orchestrator import ask_user
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi import runner as runner_mod
from pico_orchestrator.true_pi import runtime as true_pi_runtime
from pico_orchestrator.true_pi.runner import (
    ProxyEntry,
    RunnerSpec,
    RunnerTransport,
    WorkspaceKey,
    proxy_entry,
    register_proxy,
    unregister_proxy,
)
from pico_orchestrator.true_pi.tool_server import ToolServer

ROOT = Path(__file__).resolve().parents[2]


class _FakeWs:
    def __init__(self, frames: list[dict[str, Any]] | None = None) -> None:
        self._frames = list(frames or [])
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        for frame in self._frames:
            self._incoming.put_nowait(json.dumps(frame))
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.close_calls = 0

    async def recv(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise RuntimeError("ws closed")
        return item

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1
        self._incoming.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


def _make_transport(tmp_path: Path, run_id: str) -> RunnerTransport:
    key = WorkspaceKey.for_run(
        school_id="school-a",
        membership_id="member-a",
        conversation_id="conv-a",
        run_id=run_id,
    )
    ext = ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts"
    return RunnerTransport(
        runner=RunnerSpec(
            key=key,
            llm_upstream="http://127.0.0.1:3000/v1",
            llm_key="test-key",
        ),
        session_dir=tmp_path,
        tool_url="http://127.0.0.1:5555",
        tool_token="tool-token",
        run_id=run_id,
        provider="openai",
        model="gemini-3.8-flash",
        api="openai-completions",
        ext=ext,
        system_prompt_text="SYS",
        env={},
    )


def _register_entry(transport: RunnerTransport) -> None:
    register_proxy(
        ProxyEntry(
            run_id=transport.run_id,
            llm_token=transport.llm_token,
            llm_upstream=transport.runner.llm_upstream,
            llm_key=transport.runner.llm_key,
            tool_url=transport.tool_url,
            tool_token=transport.tool_token,
            model=transport.model,
            workspace_key=transport.runner.key,
        )
    )


async def test_close_isolates_cancelled_reader_and_unregisters_proxy(tmp_path: Path) -> None:
    run_id = "runner-close-cancelled-reader"
    transport = _make_transport(tmp_path, run_id)
    ws = _FakeWs()
    transport._ws = ws
    _register_entry(transport)

    async def cancelled_reader() -> None:
        raise asyncio.CancelledError

    reader = asyncio.create_task(cancelled_reader())
    await asyncio.wait({reader})
    assert reader.cancelled()
    transport._reader_task = reader

    try:
        await transport.close()
        assert {"type": "close"} in ws.sent
        assert ws.closed
        assert transport._ws is None
        assert proxy_entry(run_id) is None
    finally:
        unregister_proxy(run_id)


async def test_close_propagates_outer_cancel_after_cleanup(tmp_path: Path) -> None:
    run_id = "runner-close-outer-cancel"
    transport = _make_transport(tmp_path, run_id)
    ws = _FakeWs()
    transport._ws = ws
    _register_entry(transport)

    reader_started = asyncio.Event()

    async def hanging_reader() -> None:
        reader_started.set()
        await asyncio.Event().wait()

    reader = asyncio.create_task(hanging_reader())
    await reader_started.wait()
    transport._reader_task = reader

    close_task = asyncio.create_task(transport.close())
    await asyncio.sleep(0.05)
    close_task.cancel()

    try:
        with pytest.raises(asyncio.CancelledError):
            await close_task
        await asyncio.wait({reader}, timeout=1.0)
        assert ws.closed
        assert transport._ws is None
        assert proxy_entry(run_id) is None
        assert reader.cancelled()
    finally:
        if not reader.done():
            reader.cancel()
            await asyncio.wait({reader})
        unregister_proxy(run_id)


async def test_plan_cancel_in_runner_stops_tool_server_and_unregisters_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "runner-plan-cancel-cleanup"
    monkeypatch.setenv("PICO_RUNNER_URL", "http://127.0.0.1:19999")
    monkeypatch.setenv("PICO_RUNNER_TOKEN", "runner-secret")
    monkeypatch.setenv("PICO_RUNNER_PROXY_URL", "http://127.0.0.1:18791")
    monkeypatch.setenv("PICO_TRUE_PI_SESSION_ROOT", str(tmp_path / "sessions"))

    ws = _FakeWs(frames=[{"type": "ready"}])

    async def fake_connect(*args: Any, **kwargs: Any) -> _FakeWs:
        return ws

    import websockets.asyncio.client as ws_client

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    monkeypatch.setattr(
        runner_mod,
        "list_outputs",
        lambda *args, **kwargs: asyncio.sleep(0, result={}),
    )
    monkeypatch.setattr(
        runner_mod,
        "land_outputs",
        lambda *args, **kwargs: asyncio.sleep(0, result=[]),
    )

    original_send = ws.send

    async def scripted_send(raw: str) -> None:
        await original_send(raw)
        frame = json.loads(raw)
        if frame.get("type") == "in":
            inner = json.loads(frame["line"])
            if inner.get("type") == "prompt":
                ws._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "out",
                            "line": json.dumps(
                                {
                                    "type": "response",
                                    "command": "prompt",
                                    "id": inner.get("id"),
                                    "success": True,
                                }
                            ),
                        }
                    )
                )
                ws._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "out",
                            "line": json.dumps({"type": "agent_start"}),
                        }
                    )
                )
                ws._incoming.put_nowait(
                    json.dumps(
                        {
                            "type": "out",
                            "line": json.dumps(
                                {
                                    "type": "extension_ui_request",
                                    "id": "plan-ui-1",
                                    "method": "select",
                                    "options": ["Execute the plan", "Stay in plan mode"],
                                }
                            ),
                        }
                    )
                )

    monkeypatch.setattr(ws, "send", scripted_send)
    monkeypatch.setattr(
        true_pi_runtime,
        "resolve_provider",
        lambda: SimpleNamespace(
            name="openai",
            base_url="http://127.0.0.1:3000/v1",
            api_key="test-key",
            model="gemini-3.8-flash",
        ),
    )

    tool_stops = 0
    orig_stop = ToolServer.stop

    async def tracked_stop(self: ToolServer) -> None:
        nonlocal tool_stops
        tool_stops += 1
        await orig_stop(self)

    monkeypatch.setattr(ToolServer, "stop", tracked_stop)

    parked = asyncio.Event()
    events: list[tuple[str, dict[str, Any]]] = []
    cancelled = False

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))
        if kind == "ui.prompt.begin":
            parked.set()

    async def is_cancelled() -> bool:
        return cancelled

    run_task = asyncio.create_task(
        true_pi_runtime._run_with_workspace(
            prompt="先做一份计划",
            principal=SimpleNamespace(
                school_id="school-a", membership_id="member-a", scopes=None
            ),
            emit=emit,
            is_cancelled=is_cancelled,
            caps=RunCaps(plan_on=True, max_seconds=60, min_artifacts=0),
            run_id=run_id,
            conversation_id="conv-plan-stop",
        )
    )
    try:
        await asyncio.wait_for(parked.wait(), timeout=5.0)
        assert proxy_entry(run_id) is not None
        cancelled = True
        ask_user.cancel(run_id)
        result = await asyncio.wait_for(run_task, timeout=5.0)
        assert result.status == "cancelled"
        assert ws.closed
        assert proxy_entry(run_id) is None
        assert tool_stops == 1
        status_events = [p for k, p in events if k == "run.status"]
        assert status_events and status_events[-1]["status"] == "cancelled"
        assert "重新运行" not in str(status_events[-1].get("user_message") or "")
    finally:
        ask_user.cancel(run_id)
        if not run_task.done():
            run_task.cancel()
            await asyncio.wait({run_task})
        unregister_proxy(run_id)
