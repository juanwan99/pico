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

PLAN_MODE = (
    Path(__file__).parents[2] / "services/true_pi_bridge/vendor/pi-0.73.1/plan-mode/index.ts"
)

PLAN = "Plan:\n1. 写一句提醒带水的话\n2. 写一句提醒带帽子的话\n"

_HOOKS = """
export async function resolve(spec, ctx, next) {
  if (spec === "@mariozechner/pi-tui") {
    return { url: "data:text/javascript,export const Key={ctrlAlt:(k)=>k};", shortCircuit: true };
  }
  if (spec === "@earendil-works/pi-ai") {
    return { url: "data:text/javascript,export const Type=new Proxy({},{get:()=>()=>({})});", shortCircuit: true };
  }
  return next(spec === "./utils.js" ? "./utils.ts" : spec, ctx);
}
"""

# argv[4] = the plan, then what the execution run does turn by turn: says a text, or ticks step n.
# argv[5] = what is in the session already.
_RUN = """
import { register } from "node:module";
register(process.argv[2]);
const mod = await import(process.argv[3]);
const handlers = {}; const sent = []; const status = []; const tools = {}; const seen = []; const kept = [];
let active = ["read", "bash", "write", "web_search", "read_office_skill"];
const pi = {
  on: (e, h) => (handlers[e] ??= []).push(h),
  registerFlag() {}, registerCommand() {}, registerShortcut() {}, appendEntry: (_k, data) => kept.push(structuredClone(data)),
  registerTool: (t) => { tools[t.name] = t; active.push(t.name); },
  getActiveTools: () => [...active],
  setActiveTools: (names) => { active = names; },
  getFlag: () => true,
  sendMessage: (message, options) => sent.push({ ...message, ...options }),
};
const ctx = {
  hasUI: true,
  ui: { select: async (_title, options) => options[0], setStatus: (_k, text) => status.push(text), setWidget() {}, notify() {} },
  sessionManager: { getEntries: () => JSON.parse(process.argv[5]) },
};
const fire = async (e, ev) => { for (const h of handlers[e] ?? []) await h(ev, ctx); };
mod.default(pi);
const says = (text) => ({ role: "assistant", content: [{ type: "text", text }] });
const [plan, ...turns] = JSON.parse(process.argv[4]);
await fire("session_start", {});
await fire("before_agent_start", {});
seen.push(active);
await fire("agent_end", { messages: [says(plan)] });
seen.push(active);
for (const turn of turns) {
  if (typeof turn === "number") await tools.plan_step_done.execute("c", { step: turn }, undefined, undefined, ctx);
  await fire("turn_end", { message: says(typeof turn === "number" ? "" : turn) });
}
await fire("agent_end", { messages: turns.map((turn) => says(String(turn))) });
console.log(JSON.stringify({ sent, status, tools: seen, kept: kept.at(-1) }));
"""


def _plan_mode(
    tmp_path: Path, *turns: str | int, session: list[Any] | None = None
) -> dict[str, Any]:
    (tmp_path / "hooks.mjs").write_text(_HOOKS)
    (tmp_path / "run.mjs").write_text(_RUN)
    run = subprocess.run(
        [
            "node",
            str(tmp_path / "run.mjs"),
            (tmp_path / "hooks.mjs").as_uri(),
            PLAN_MODE.as_uri(),
            json.dumps(turns),
            json.dumps(session or []),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": "/usr/bin:/bin:" + str(Path(shutil.which("node") or "node").parent)},
        check=True,
    )
    return json.loads(run.stdout.strip().splitlines()[-1])


def _kept(data: dict[str, Any]) -> dict[str, Any]:
    return {"type": "custom", "customType": "plan-mode", "data": data}


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18 (type stripping)")
def test_the_message_that_starts_the_work_asks_for_ticks(tmp_path: Path) -> None:
    seen = _plan_mode(
        tmp_path,
        PLAN,
        1,
        "记得带水。",
        2,
        "记得带帽子。",
    )
    (go,) = [m for m in seen["sent"] if m["customType"] == "plan-mode-execute"]
    assert go["triggerTurn"] is True
    # Pi 0.84.4 fires no before_agent_start for this message: the ask has to be inside it.
    assert "call plan_step_done with its number" in go["content"]
    # Two files out of one script: the list went from step 1 straight to the end.
    assert "never put the work of two steps into one tool call" in go["content"]
    assert "1. 写一句提醒带水的话\n2. 写一句提醒带帽子的话" in go["content"]
    # "Start with: step 1" made the model stop after step 1 and call it done.
    assert "every remaining step" in go["content"] and "Start with" not in go["content"]
    assert [s for s in seen["status"] if s and "/" in s] == ["📋 0/2", "📋 1/2", "📋 2/2"]
    assert seen["sent"][-1]["customType"] == "plan-complete"


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18 (type stripping)")
def test_the_work_gets_back_every_tool(tmp_path: Path) -> None:
    planning, working = _plan_mode(tmp_path, PLAN)["tools"]
    assert not {"bash", "write", "read_office_skill", "plan_step_done"} & set(planning)
    # A fixed list here left Pico without bash and the office skill: no real Word or Excel.
    assert working == ["read", "bash", "write", "web_search", "read_office_skill", "plan_step_done"]


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18 (type stripping)")
def test_a_second_plan_in_the_same_conversation(tmp_path: Path) -> None:
    done = _plan_mode(tmp_path, PLAN, 1, 2)["kept"]
    seen = _plan_mode(tmp_path, PLAN, 1, 2, session=[_kept(done)])
    assert [s for s in seen["status"] if s and "/" in s] == ["📋 0/2", "📋 1/2", "📋 2/2"]


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18 (type stripping)")
@pytest.mark.parametrize("ticks", [(), (1,)])
def test_a_plan_with_steps_left_goes_on(tmp_path: Path, ticks: tuple[int, ...]) -> None:
    """Cut off by a restart, a limit or an upstream error; the teacher presses 继续生成 with 先计划 still on."""
    cut = _plan_mode(tmp_path, PLAN, *ticks)["kept"]
    left = [n for n in (1, 2) if n not in ticks]
    seen = _plan_mode(tmp_path, "接着做", *left, session=[_kept(cut)])
    assert [s for s in seen["status"] if s and "/" in s] == [
        f"📋 {n}/2" for n in range(len(ticks), 3)
    ]
    assert "plan-mode-execute" not in [
        m["customType"] for m in seen["sent"]
    ]  # not planned over again
    assert all("bash" in tools for tools in seen["tools"])  # and nothing taken off


@pytest.mark.asyncio
async def test_teachers_never_see_the_tick_call() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        seen.append((kind, payload))

    state = EventMapState()
    for name in ("plan_step_done", "bash"):
        for event in (
            {"type": "toolcall_progress", "tool": name, "chars": 1},
            {"type": "tool_execution_start", "toolName": name, "toolCallId": name, "args": {}},
            {
                "type": "tool_execution_end",
                "toolName": name,
                "toolCallId": name,
                "result": {"content": []},
            },
        ):
            await map_event(RpcEvent(event), emit=emit, state=state)
    assert [(kind, payload["tool"]) for kind, payload in seen] == [
        ("tool.drafting", "bash"),
        ("tool.call", "bash"),
        ("tool.result", "bash"),
    ]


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
