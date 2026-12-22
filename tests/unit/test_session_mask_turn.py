"""edu-core#11313: pico-api tells the box's runner, and masks its own session disk."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_runner_queue import _FakeWs, _transport
from test_session_mask import ASK, PASSWORD, _entry, _lines


@pytest.mark.asyncio
async def test_transport_tells_the_runner(tmp_path: Path, monkeypatch) -> None:
    import websockets.asyncio.client as ws_client
    from pico_orchestrator.true_pi.runner import mask_box_session

    sent: list[dict[str, Any]] = []

    class Ws(_FakeWs):
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

        def __aiter__(self):
            return self

        async def __anext__(self) -> str:
            raise StopAsyncIteration

    async def connect(*_a: Any, **_k: Any) -> Ws:
        return Ws([{"type": "ready"}])

    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner")
    monkeypatch.setenv("PICO_API_BACKEND_PORT", "18770")
    monkeypatch.setattr(ws_client, "connect", connect)
    transport = _transport(tmp_path)
    transport.runner.mask = {"typed-earlier"}
    await mask_box_session("run1", {PASSWORD})  # no box yet: nothing to tell
    await transport.start()
    await mask_box_session("run1", {PASSWORD})
    await transport.close()
    await mask_box_session("run1", {PASSWORD})

    assert (sent[0]["mask"], sent[0]["api_port"]) == (["typed-earlier"], 18770)
    assert sent[1:] == [{"type": "mask", "values": [PASSWORD]}, {"type": "close"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("in_box", [False, True])
async def test_turn_end_masks_the_local_session(tmp_path: Path, monkeypatch, in_box) -> None:
    from app import ask_mask
    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi import runner as tp_runner
    from pico_orchestrator.true_pi import runtime as rt
    from pico_orchestrator.true_pi.client import FakeTransport
    from pico_orchestrator.true_pi.config import persist_session_file

    monkeypatch.setenv("PICO_TRUE_PI_SESSION_ROOT", str(tmp_path / "sessions"))
    monkeypatch.setenv("PICO_TRUE_PI_MEMORY_ROOT", str(tmp_path / "memory"))
    monkeypatch.setattr(
        rt, "resolve_provider",
        lambda: SimpleNamespace(name="p", base_url="https://model.example/v1", model="m", api_key="k"),
    )
    saved = persist_session_file(school_id="s", membership_id="m", conversation_id="c")
    saved.parent.mkdir(parents=True)
    saved.write_bytes(_lines(_entry("u1", role="user", content=ASK)))
    at_close: list[str] = []
    boxes: list[Any] = []

    class Pi(FakeTransport):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(scripted=[{"type": "agent_end", "messages": []}], assistant_text="登录好了")
            self.runner = kwargs.get("runner")
            boxes.append(self.runner)

        def prepare_agent_home(self) -> Path:
            return tmp_path

        async def close(self, *, kill: bool = True) -> None:
            at_close.append(saved.read_text())
            await super().close(kill=kill)

    monkeypatch.setattr(rt, "SubprocessTransport", Pi)
    monkeypatch.setattr(tp_runner, "RunnerTransport", Pi)
    if in_box:
        monkeypatch.setenv("PICO_RUNNER_URL", "http://runner")
        monkeypatch.delenv("PICO_RUNNER_MEMBERSHIPS", raising=False)

        async def none(*_a: Any, **_k: Any) -> dict[str, Any]:
            return {}

        monkeypatch.setattr(tp_runner, "list_outputs", none)
    monkeypatch.setitem(ask_mask._typed, "r", {PASSWORD})

    async def emit(*_a: Any) -> None:
        return None

    async def not_cancelled() -> bool:
        return False

    await rt.run_true_pi_agent(
        principal=SimpleNamespace(school_id="s", membership_id="m", scopes=["*"], role="teacher"),
        prompt="继续", emit=emit, is_cancelled=not_cancelled, run_id="r", conversation_id="c",
        caps=RunCaps(edu_sidebar=not in_box), persist_pi_session=True,
    )
    while rt._CLOSING:
        await next(iter(rt._CLOSING))

    assert json.loads(at_close[0])["message"]["content"] == ASK  # never while Pi is alive
    assert json.loads(saved.read_text())["message"]["content"] == "登录练习站，密码 ***"
    assert [b.mask for b in boxes if b] == ([{PASSWORD}] if in_box else [])
