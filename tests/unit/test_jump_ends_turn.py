"""edu-core#5227: a sidebar turn that only goes to a page ends with the jump.

Runs the real pico-gateway-tools.ts under Node (type stripping) against a
stand-in ExtensionAPI and gateway, like test_lazy_page_hands.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_lazy_page_hands import _HOOKS, BRIDGE, _node_strips_types

# Steps: ["start"]; ["end", toolName]; ["say", content] = assistant message_end,
# prints the content Pi keeps; ["call", toolName, args] = execute, prints terminate;
# ["reply", result] = what the gateway returns from now on.
_RUN = """
import { register } from "node:module";
register(process.argv[2]);
let gateway = async () => ({ ok: true, status: 200, json: async () => ({ ok: true, result: { proposed: true } }) });
globalThis.fetch = (...args) => gateway(...args);
const mod = await import(process.argv[3]);
const handlers = {}; const tools = {};
const pi = {
  on: (e, h) => (handlers[e] ??= []).push(h),
  registerTool: (t) => { tools[t.name] = t; },
  getAllTools: () => Object.keys(tools).map((name) => ({ name })),
  getActiveTools: () => Object.keys(tools),
  setActiveTools: () => {},
};
mod.default(pi);
const gatewayNames = new Set(Object.keys(tools));
const memory = await import(new URL("./vendor/pi-mem-1.2.0/index.ts", process.argv[3]));
memory.default(pi);
const fire = async (e, ev) => { let out; for (const h of handlers[e] ?? []) out = (await h(ev, { sessionManager: { getBranch: () => [] } })) ?? out; return out; };
// Pi 0.84.4 preflights in source order, executes concurrently, then writes
// all finalized results to the session in source order before testing every
// result's terminate flag. Control gateway completion order without timers.
const batch = async (cfg) => {
  const calls = cfg.names.map((name, i) => ({ type: "toolCall", id: `c${i}`, name, arguments: {} }));
  await fire("message_end", { message: { role: "assistant", content: calls } });
  const abort = new AbortController();
  const gates = {}; const executed = []; const completed = []; const session = [];
  let allStarted;
  const started = new Promise((resolve) => { allStarted = resolve; });
  const skipped = cfg.skipEnter || cfg.omitEnter;
  const count = calls.length - (skipped ? 1 : 0);
  const waitForTool = async (tool) => {
    executed.push(tool);
    const gate = new Promise((resolve) => { gates[tool] = resolve; });
    if (executed.length === count) allStarted();
    await gate;
    completed.push(tool);
  };
  gateway = async (_url, options) => {
    const { tool } = JSON.parse(options.body);
    await waitForTool(tool);
    if (cfg.throwEnter && tool === "enter_workspace") throw new Error("connection lost");
    const fail = (cfg.failed ?? []).includes(tool);
    return { ok: !fail, status: fail ? 403 : 200, json: async () => fail
      ? { ok: false, code: tool === "enter_workspace" ? "workspace.unavailable" : "kb.unavailable", error: "denied" }
      : { ok: true, result: { tool, value: `saved:${tool}` } } };
  };
  // A blocked/aborted preflight never calls execute().
  if (cfg.skipEnter) {
    const call = calls.find((c) => c.name === "enter_workspace");
    await fire("tool_execution_end", { toolName: call.name, toolCallId: call.id, isError: true, result: {} });
  }
  const pending = calls.filter((c) => !(skipped && c.name === "enter_workspace")).map(async (call) => {
    let result; let isError = false;
    try {
      if (!gatewayNames.has(call.name)) await waitForTool(call.name);
      result = await tools[call.name].execute(call.id, cfg.args?.[call.name] ?? {}, abort.signal);
    }
    catch (error) { isError = true; result = { content: [{ type: "text", text: error.message }] }; }
    await fire("tool_execution_end", { toolName: call.name, toolCallId: call.id, isError, result });
    return { call, result, isError };
  });
  if (count) await started;
  for (const name of cfg.order ?? cfg.names) {
    gates[name]?.();
    await new Promise(setImmediate);
  }
  if (cfg.abort) abort.abort();
  if (cfg.reset === "start") await fire("before_agent_start", {});
  if (cfg.reset === "message") await fire("message_end", { message: { role: "assistant", content: [] } });
  const finalized = await Promise.all(pending);
  for (const { call, result, isError } of finalized) {
    const message = { role: "toolResult", toolName: call.name, toolCallId: call.id, content: result.content, details: result.details, isError };
    await fire("message_end", { message });
    session.push(message);
  }
  return { executed, completed, session, terminating: finalized.map(({ result }) => result.terminate === true) };
};
const out = [];
for (const [kind, ...rest] of JSON.parse(process.argv[4])) {
  if (kind === "start") await fire("before_agent_start", {});
  else if (kind === "end") await fire("tool_execution_end", { toolName: rest[0], isError: false, result: {} });
  else if (kind === "reply") gateway = async () => ({ ok: true, status: 200, json: async () => ({ ok: true, result: rest[0] }) });
  else if (kind === "say") {
    const r = await fire("message_end", { message: { role: "assistant", content: rest[0] } });
    out.push(r ? r.message.content : null);
  } else if (kind === "batch") out.push(await batch(rest[0]));
  else out.push(!!(await tools[rest[0]].execute("c1", rest[1])).terminate);
}
console.log(JSON.stringify(out));
"""


def _run(tmp_path: Path, steps: list[list[object]]) -> list[object]:
    memory = tmp_path / "memory"
    memory.mkdir(exist_ok=True)
    (memory / "MEMORY.md").write_text("Lesson preference: use tables.\n")
    (tmp_path / "hooks.mjs").write_text(_HOOKS)
    (tmp_path / "run.mjs").write_text(_RUN)
    run = subprocess.run(
        [
            "node",
            str(tmp_path / "run.mjs"),
            (tmp_path / "hooks.mjs").as_uri(),
            BRIDGE.as_uri(),
            json.dumps(steps),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={
            "PATH": "/usr/bin:/bin:" + str(Path(shutil.which("node") or "node").parent),
            "PICO_TRUE_PI_TOOL_URL": "http://127.0.0.1:1",
            "PICO_TRUE_PI_TOOL_TOKEN": "t",
            "PI_MEMORY_DIR": str(memory),
        },
        check=True,
    )
    return json.loads(run.stdout.strip().splitlines()[-1])


def _jump(label: str = "打开校历", **params: object) -> dict[str, object]:
    return {
        "affordance_id": "nav:go",
        "label": label,
        "params": {"tab": "school-affairs", **params},
    }


def _call(args: dict[str, object]) -> dict[str, object]:
    return {"type": "toolCall", "id": "c1", "name": "propose_page_mutation", "arguments": args}


needs_node = pytest.mark.skipif(
    not _node_strips_types(), reason="needs node >= 22.18 (type stripping)"
)


@needs_node
def test_a_bare_jump_says_one_line_and_ends(tmp_path: Path) -> None:
    said, ends = _run(
        tmp_path, [["start"], ["say", [_call(_jump())]], ["call", "propose_page_mutation", _jump()]]
    )
    assert said[0] == {"type": "text", "text": "好的，这就打开校历。"}
    assert said[1]["type"] == "toolCall"
    assert ends is True


@needs_node
def test_own_words_kept_and_label_gets_a_verb(tmp_path: Path) -> None:
    words = [{"type": "text", "text": "校历在校务公开里。"}, _call(_jump())]
    kept, bare = _run(
        tmp_path, [["start"], ["say", words], ["say", [_call(_jump("校务公开 · 作息"))]]]
    )
    assert kept is None
    assert bare[0]["text"] == "好的，这就去校务公开 · 作息。"


@needs_node
def test_data_read_or_button_keeps_the_answer_round(tmp_path: Path) -> None:
    read = _run(
        tmp_path,
        [
            ["start"],
            ["end", "edu_query"],
            ["say", [_call(_jump())]],
            ["call", "propose_page_mutation", _jump()],
        ],
    )
    assert read == [None, False]
    button = _run(
        tmp_path,
        [
            ["start"],
            ["say", [_call(_jump(jump=False))]],
            ["call", "propose_page_mutation", _jump(jump=False)],
        ],
    )
    assert button == [None, False]
    mixed = [_call(_jump()), {"type": "toolCall", "id": "c2", "name": "edu_query", "arguments": {}}]
    assert _run(tmp_path, [["start"], ["say", mixed]]) == [None]


@needs_node
def test_next_run_starts_clean_and_query_list_does_not_count(tmp_path: Path) -> None:
    ends = _run(
        tmp_path,
        [
            ["start"],
            ["end", "edu_query"],
            ["start"],
            ["end", "edu_query_list"],
            ["call", "propose_page_mutation", _jump()],
        ],
    )
    assert ends == [True]


@needs_node
def test_jump_without_a_tab_is_not_a_jump(tmp_path: Path) -> None:
    # edu-core#5680：只写了 reason 的跳页会被退回补齐，不补「这就去」、不收尾
    bare = {"affordance_id": "nav:go", "label": "打开荣誉墙", "params": {"reason": "打开荣誉墙"}}
    assert _run(tmp_path, [["start"], ["say", [_call(bare)]], ["call", "propose_page_mutation", bare]]) == [None, False]


def _batch_jump(**params: object) -> dict[str, object]:
    return {
        "command": "shell.nav",
        "object": "nav:go",
        "params": params,
        "summary": "打开校历",
        "idempotency_key": "k1",
    }


def _say_and_call(tmp_path: Path, actions: list[dict[str, object]], staged: int) -> list[object]:
    args = {"actions": actions}
    return _run(
        tmp_path,
        [
            ["start"],
            ["reply", {"staged": staged}],
            ["say", [_call(args)]],
            ["call", "propose_page_mutation", args],
        ],
    )


@needs_node
def test_a_batch_with_only_the_jump_says_one_line_and_ends(tmp_path: Path) -> None:
    said, ends = _say_and_call(tmp_path, [_batch_jump(tab="school-affairs")], 1)
    assert said[0] == {"type": "text", "text": "好的，这就打开校历。"}
    assert said[1]["type"] == "toolCall"
    assert ends is True


@needs_node
def test_a_refused_batch_jump_goes_back_to_the_model(tmp_path: Path) -> None:
    # The gateway answers ok with staged: 0 when this page has no such hand.
    assert _say_and_call(tmp_path, [_batch_jump(tab="school-affairs")], 0)[1] is False


@needs_node
def test_other_batches_keep_the_answer_round(tmp_path: Path) -> None:
    fill = {
        "command": "ctl.fill",
        "object": "form",
        "summary": "填写课程",
        "idempotency_key": "k2",
        "cells": [{"row": "1", "field": "name", "value": "数学"}],
    }
    for actions in (
        [_batch_jump(tab="school-affairs", jump=False)],
        [_batch_jump(reason="打开校历")],
        [_batch_jump(tab="school-affairs"), fill],
    ):
        assert _say_and_call(tmp_path, actions, len(actions)) == [None, False]
