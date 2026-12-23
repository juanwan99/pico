"""pico#1967: 「先计划」 ticks its steps. Runs the real vendored plan-mode under Node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pico_orchestrator.true_pi.client import RpcEvent
from pico_orchestrator.true_pi.events import EventMapState, map_event
from test_lazy_page_hands import _node_strips_types

PLAN_MODE = Path(__file__).parents[2] / "services/true_pi_bridge/vendor/pi-0.73.1/plan-mode/index.ts"

_HOOKS = """
export async function resolve(spec, ctx, next) {
  if (spec === "@mariozechner/pi-tui") {
    return { url: "data:text/javascript,export const Key={ctrlAlt:(k)=>k};", shortCircuit: true };
  }
  return next(spec === "./utils.js" ? "./utils.ts" : spec, ctx);
}
"""

# argv[4] = the assistant messages: the plan, then what the execution run says turn by turn.
_RUN = """
import { register } from "node:module";
register(process.argv[2]);
const mod = await import(process.argv[3]);
const handlers = {}; const sent = []; const status = [];
const pi = {
  on: (e, h) => (handlers[e] ??= []).push(h),
  registerFlag() {}, registerCommand() {}, registerShortcut() {}, appendEntry() {}, setActiveTools() {},
  getFlag: () => true,
  sendMessage: (message, options) => sent.push({ ...message, ...options }),
};
const ctx = {
  hasUI: true,
  ui: { select: async (_title, options) => options[0], setStatus: (_k, text) => status.push(text), setWidget() {}, notify() {} },
  sessionManager: { getEntries: () => [] },
};
const fire = async (e, ev) => { for (const h of handlers[e] ?? []) await h(ev, ctx); };
mod.default(pi);
const [plan, ...turns] = JSON.parse(process.argv[4]).map((text) => ({ role: "assistant", content: [{ type: "text", text }] }));
await fire("session_start", {});
await fire("agent_end", { messages: [plan] });
for (const message of turns) await fire("turn_end", { message });
await fire("agent_end", { messages: turns });
console.log(JSON.stringify({ sent, status }));
"""


def _plan_mode(tmp_path: Path, *texts: str) -> dict[str, Any]:
    (tmp_path / "hooks.mjs").write_text(_HOOKS)
    (tmp_path / "run.mjs").write_text(_RUN)
    run = subprocess.run(
        [
            "node",
            str(tmp_path / "run.mjs"),
            (tmp_path / "hooks.mjs").as_uri(),
            PLAN_MODE.as_uri(),
            json.dumps(texts),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin:" + str(Path(shutil.which("node") or "node").parent)},
        check=True,
    )
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18 (type stripping)")
def test_the_message_that_starts_the_work_asks_for_ticks(tmp_path: Path) -> None:
    seen = _plan_mode(
        tmp_path,
        "Plan:\n1. 写一句提醒带水的话\n2. 写一句提醒带帽子的话\n",
        "记得带水。[DONE:1]",
        "记得带帽子。\n[DONE:2]",
    )
    (go,) = [m for m in seen["sent"] if m["customType"] == "plan-mode-execute"]
    assert go["triggerTurn"] is True
    # Pi 0.84.4 fires no before_agent_start for this message: the ask has to be inside it.
    assert "[DONE:n]" in go["content"]
    assert "1. 写一句提醒带水的话\n2. 写一句提醒带帽子的话" in go["content"]
    # "Start with: step 1" made the model stop after step 1 and call it done.
    assert "every remaining step" in go["content"] and "Start with" not in go["content"]
    assert [s for s in seen["status"] if s and "/" in s] == ["📋 0/2", "📋 1/2", "📋 2/2"]
    assert seen["sent"][-1]["customType"] == "plan-complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deltas", "shown"),
    [
        (["带水。", "[DONE:1]", "带帽子。"], "带水。带帽子。"),
        (["带水。[", "DO", "NE:", "1", "2]带", "帽子。"], "带水。带帽子。"),
        (["见[附", "件]，选[", "D", "]"], "见[附件]，选[D]"),
        (["数组写成 a", "["], "数组写成 a["),
    ],
)
async def test_teachers_never_see_a_tick(deltas: list[str], shown: str) -> None:
    streamed: list[str] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        if kind == "message.stream":
            streamed.append(payload["text"])

    state = EventMapState()
    for delta in deltas:
        await map_event(RpcEvent({"type": "text_delta", "delta": delta}), emit=emit, state=state)
    message = {"role": "assistant", "content": "".join(deltas)}
    await map_event(RpcEvent({"type": "message_end", "message": message}), emit=emit, state=state)
    assert "".join(streamed) == shown
    assert state.final_parts == [shown]


@pytest.mark.asyncio
async def test_the_work_starts_below_the_plan() -> None:
    streamed: list[str] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        if kind == "message.stream":
            streamed.append(payload["text"])

    state = EventMapState()
    go = {"role": "custom", "customType": "plan-mode-execute", "content": "Execute the plan now"}
    for event in (
        {"type": "text_delta", "delta": "2. 提醒带帽子"},
        {"type": "message_end", "message": {"role": "assistant", "content": "2. 提醒带帽子"}},
        {"type": "message_end", "message": go},
        {"type": "text_delta", "delta": "记得带水。"},
    ):
        await map_event(RpcEvent(event), emit=emit, state=state)
    assert "".join(streamed) == "2. 提醒带帽子\n\n记得带水。"
