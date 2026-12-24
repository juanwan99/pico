"""Long-task replay (pico#1597): real door, real Pi, scripted model, nothing leaves the box.

Each ``testdata/replay/<scenario>/`` holds ``script.jsonl`` (one line per model call,
see scripts/pico-fault-upstream.py) and ``events.expected.jsonl``: the normalised run
events (racing ones last, ``"seq": "unordered"``), the text the client's stream got, then
the usage rows and tokens (``src`` says which). Optional ``workspace.expected/``: files the
run must have delivered, compared with what the store reads back (not the model's claim).
Optional ``scenario.json`` supplies ``max_context`` (test-only model policy override),
``prompts`` (successive real API turns), ``status``/``expected_status``, injected
``compaction_failure``, ``actions`` (data-driven cancel / restart steps keyed by
``upstream_calls``), expected stream end frames (``expected_stream_end``, e.g.
``["finish:stop", "[DONE]"]``), and expected delivery/script checks. ``known_red``
declares exact red-line values pending a decision (``pending`` issue).

    pytest -q tests/replay            # compare
    pytest -q tests/replay --update   # rewrite events.expected.jsonl from this run
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import importlib.util
import json
import logging
import os
import traceback
from pathlib import Path

import httpx
import pytest
from normalize import Normalizer, split_unordered

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ROOT / "testdata" / "replay"
_spec = importlib.util.spec_from_file_location("deep_eval_checkers",
                                               ROOT / "testdata" / "deep-eval" / "checkers.py")
checkers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checkers)

PROMPT = "在工作区写 notes.md，写完告诉我。"
CONVERSATION = "replay-conversation"
REAP_S = 10.0
# Unhandled exceptions: a request that blew up, a task that died with nobody awaiting it.
CRASH_LOGGERS = {"uvicorn.error", "asyncio"}
NAMES = sorted(p.name for p in SCENARIOS.iterdir() if (p / "script.jsonl").is_file())


def children() -> list[str]:
    """Processes (zombies included) whose parent is this test process: "pid name state"."""
    me, out = str(os.getpid()), []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            text = stat.read_text()
        except OSError:  # swallow-ok: the process exited while we scanned
            continue
        cut = text.rindex(")")
        name, rest = text[text.index("(") + 1:cut], text[cut + 2:].split()
        if rest[1] == me:
            out.append(f"{stat.parent.name} {name} {rest[0]}")
    return out


def _crash(r: logging.LogRecord) -> bool:
    """A logged unhandled exception, but not the upstream cut that ws_proxy_router's streamed
    body (_iter) re-raises on purpose: aborting is how Pi gets the cut (stream-cut)."""
    if not r.exc_info or r.name not in CRASH_LOGGERS:
        return False
    return not (isinstance(r.exc_info[1], httpx.HTTPError) and any(
        f.name == "_iter" and f.filename.endswith("ws_proxy_router.py")
        for f in traceback.extract_tb(r.exc_info[2])))


async def _leftover_processes() -> list[str]:
    """Pi children still around after the run ended (a short grace for teardown)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REAP_S
    while (left := children()) and loop.time() < deadline:
        await asyncio.sleep(0.1)
    return left


async def _evidence(stack, out: dict, crashes: list[str], left: list[str]) -> dict:
    """Red-line evidence in the deep-eval shape, from what can be judged on this box.

    lock_leaks is the runner box's and is not judged here.
    """
    run, events = out["run"], out["events"]
    status = run["status"]
    counts = [u["total_tokens"] for u in out["usage"] if u["run_id"] == run["id"] and u["total_tokens"] is not None]
    listed = {a["id"]: a for a in out["artifacts"]}
    announced = {e["payload"]["artifact_id"]: e["payload"] for e in events
                 if e["type"] == "artifact.created"}
    unreadable = []
    for artifact_id, meta in announced.items():
        if artifact_id not in listed:
            continue
        data = await stack.content(artifact_id)
        if data is None or hashlib.sha256(data).hexdigest() != meta.get("content_sha256"):
            unreadable.append(artifact_id)
    silent = status not in {"succeeded", "cancelled"} and not (
        run.get("error") or out["task"]["latest_run"].get("user_message"))
    return {
        "status": status,
        "crashes": len(crashes),
        "hung_or_zombies": len(left),
        "compaction_failed": sum(e["type"] == "compaction.failed" for e in events),
        "fake_deliveries": len(unreadable) + int(status == "succeeded" and not listed),
        "billing_overcharges": int(out["tokens"]["total_tokens"] != (sum(counts) if counts else None)),
        "lost_results_without_notice": len(set(announced) - set(listed)) + int(silent),
    }


async def _check_workspace(stack, out: dict, expected_dir: Path) -> list[str]:
    by_title = {a["title"]: a for a in out["artifacts"]}
    problems = []
    for path in sorted(p for p in expected_dir.rglob("*") if p.is_file()):
        title = path.relative_to(expected_dir).as_posix()
        if title not in by_title:
            problems.append(f"{title}: 没有交付（交付了 {sorted(by_title)}）")
            continue
        got = await stack.content(by_title[title]["id"])
        if got != path.read_bytes():
            diff = difflib.unified_diff(path.read_text(encoding="utf-8").splitlines(),
                                        (got or b"").decode("utf-8", "replace").splitlines(),
                                        f"workspace.expected/{title}", "读回", lineterm="")
            problems.append("\n".join(diff))
    return problems


def _snapshot_diff(expected: str, actual: str) -> str:
    want, got = expected.splitlines(), actual.splitlines()
    n = next((i for i, (a, b) in enumerate(zip(want, got)) if a != b), min(len(want), len(got)))
    first = [rows[n][:300] if n < len(rows) else "（没有这一行）" for rows in (want, got)]
    diff = difflib.unified_diff(want, got, "events.expected.jsonl", "本次", n=1, lineterm="")
    return f"快照第 {n + 1} 行起不同\n  期望：{first[0]}\n  本次：{first[1]}\n" + "\n".join(diff)


def _stable_timeout_events(events: list[dict]) -> list[dict]:
    """Canonicalise the ask-user park's notifications racing Pi's own tool events.

    The park and Pi report on separate channels: begin goes before the drafting
    event, and an end that overtook the call goes right after it."""
    out = []
    drafting = None
    pending = []
    ended = []
    calling = False
    for event in events:
        ask = event.get("payload", {}).get("tool") == "ask_user"
        if event["type"] == "agent.step":
            drafting = None
        elif event["type"] == "tool.drafting" and ask:
            calling = True
            if pending:
                out.extend(pending)
                pending.clear()
            else:
                drafting = len(out)
        elif event["type"] == "tool.call" and ask:
            calling = False
            out.append(event)
            out.extend(ended)
            ended.clear()
            continue
        elif event["type"] == "ui.prompt.end" and calling:
            ended.append(event)
            continue
        elif event["type"] == "ui.prompt.begin":
            if drafting is not None:
                out.insert(drafting, event)
                drafting = None
            else:
                pending.append(event)
            continue
        out.append(event)
    out.extend(pending + ended)
    return out


def _stable_cancel_events(events: list[dict]) -> list[dict]:
    """Put the stop endpoint's request/status pair before the runtime's first run.model.

    The endpoint commits the stop, wakes the parked run, then writes the pair; the woken
    runtime flushes the run.model ... it held, so its rows can land before or between them.
    Only the endpoint's status (no ``runtime``) moves; the runtime's own one stays put."""
    pair = [e for e in events if e["type"] == "run.cancel_requested"][:1]
    pair += [e for e in events if e["type"] == "run.status"
             and e["payload"].get("status") == "cancelled" and "runtime" not in e["payload"]][:1]
    rest = [e for e in events if not any(e is p for p in pair)]
    at = next((i for i, e in enumerate(rest) if e["type"] == "run.model"), len(rest))
    return rest[:at] + pair + rest[at:]


@pytest.mark.parametrize("position", range(6))
def test_prompt_begin_order(position):
    begin = {"type": "ui.prompt.begin"}
    model = {"type": "run.model"}
    status = {"type": "run.status"}
    step = {"type": "agent.step", "payload": {"phase": "model"}}
    drafting = {"type": "tool.drafting", "payload": {"tool": "ask_user"}}
    call = {"type": "tool.call", "payload": {"tool": "ask_user"}}
    previous = [{"type": "tool.drafting", "payload": {"tool": "workspace_write_file"}}]
    turn = [model, status, step, drafting, call]
    events = list(turn)
    events.insert(position, begin)
    want = [model, status, step, begin, drafting, call]
    assert _stable_timeout_events(events) == want
    assert _stable_timeout_events(previous + events) == previous + want
    assert _stable_timeout_events([model, begin, status]) == [model, status, begin]


@pytest.mark.parametrize("position", (1, 2))
def test_prompt_end_after_call(position):
    drafting = {"type": "tool.drafting", "payload": {"tool": "ask_user"}}
    call = {"type": "tool.call", "payload": {"tool": "ask_user"}}
    end = {"type": "ui.prompt.end", "payload": {"text": "已取消"}}
    result = {"type": "tool.result", "payload": {"tool": "ask_user"}}
    events = [drafting, call, result]
    events.insert(position, end)
    want = [drafting, call, end, result]
    assert _stable_timeout_events(events) == want
    assert _stable_timeout_events(want) == want
    # The snapshot still compares order: a swapped expectation never matches.
    assert _stable_timeout_events(events) != [drafting, end, call, result]


@pytest.mark.parametrize("order", ("ab", "a.b", ".ab", "a...b", "...ab"))
def test_cancel_pair_before_runtime(order):
    durable = {"type": "run.durable", "payload": {}}
    asked = {"type": "run.cancel_requested", "payload": {}}
    stopped = {"type": "run.status", "payload": {"status": "cancelled"}}
    model = {"type": "run.model", "payload": {}}
    running = {"type": "run.status", "payload": {"status": "running", "runtime": "pi-true"}}
    final = {"type": "run.status", "payload": {"status": "cancelled", "runtime": "pi-true"}}
    runtime = iter([model, running, final])
    pair = iter([asked, stopped])
    events = [durable] + [next(pair) if c != "." else next(runtime) for c in order]
    events += list(runtime)
    want = [durable, asked, stopped, model, running, final]
    assert _stable_cancel_events(events) == want
    # The snapshot still compares order: the pair after the runtime never matches.
    assert _stable_cancel_events(events) != [durable, model, running, asked, stopped, final]


@pytest.mark.parametrize("name", NAMES)
async def test_replay(name, stack_for, offline, update, caplog):
    caplog.set_level(logging.ERROR)
    scenario = SCENARIOS / name
    config_path = scenario / "scenario.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    stack = await stack_for(scenario)
    turns = []
    async with asyncio.timeout(REAP_S if name == "tool-timeout" else None):
        for prompt in config.get("prompts", [PROMPT]):
            turns.append(await stack.run(CONVERSATION, prompt))
    assert all(t["run"]["status"] == "succeeded" for t in turns[:-1])
    out = {**turns[-1], "events": [e for t in turns for e in t["events"]]}
    expected_status = config.get("expected_status", config.get("status", "succeeded"))
    assert out["run"]["status"] == expected_status, (
        f"终态不对：期望 {expected_status}，实为 {out['run']['status']}；错误={out['run'].get('error')!r}"
    )
    if "expected_artifacts" in config:
        titles = sorted(a["title"] for a in out["artifacts"])
        assert titles == sorted(config["expected_artifacts"]), f"交付清单不对：{titles}"
    if "expected_upstream_calls" in config:
        calls = stack.upstream_calls()
        assert calls == int(config["expected_upstream_calls"]), f"上游调用数不对：{calls}"
    if "expected_usage_rows" in config:
        assert len(out["usage"]) == int(config["expected_usage_rows"]), (
            f"账单行数不对：{len(out['usage'])}"
        )
    if "expected_stream_end" in config:
        assert out["stream_end"] == config["expected_stream_end"], (
            f"流结束帧不对：期望 {config['expected_stream_end']}，实为 {out['stream_end']}"
        )
    if name == "tool-timeout":
        out["events"] = _stable_timeout_events(out["events"])
    elif name == "cancel-inflight":
        out["events"] = _stable_cancel_events(out["events"])
    left = await _leftover_processes()
    crashes = [f"{r.name}: {r.getMessage()}" for r in caplog.records if _crash(r)]

    guard, _ = offline
    failures = list(stack.upstream.problems())
    if outbound := guard.hits + stack.outbound_log.read_text(encoding="utf-8").splitlines():
        failures.append(f"出网了（已拦下）：{outbound}")
    evidence = await _evidence(stack, out, crashes, left)
    if name == "tool-call-cut":
        # A streamed half-call must be discarded before the tool boundary; the
        # subsequent complete call is the only one allowed to create an output.
        tool_calls = [e for e in out["events"] if e["type"] == "tool.call"]
        assert not any(e["payload"].get("arguments", {}).get("title") == "half.md"
                       for e in tool_calls)
        assert not any(a["title"] == "half.md" for a in out["artifacts"])
        assert any(e["type"] == "run.resume" and e["payload"].get("reason") == "terminated"
                   for e in out["events"])
        assert any(json.loads(line)["action"] == "script_tool_call_cut"
                   for line in stack.upstream_log.read_text(encoding="utf-8").splitlines())
        assert out["usage"]
    elif name == "tool-timeout":
        assert out["run"]["status"] == "succeeded"
        assert not left
        assert any(e["type"] == "tool.result" and not e["payload"].get("ok", True)
                   for e in out["events"])
        assert out["usage"]
    if "status" in config or "compaction_failure" in config:
        await _check_compaction(stack, out, scenario, config)
        # These failures are deliberately injected; all other red lines still apply.
        evidence["compaction_failed"] -= int("compaction_failure" in config)
    known_red = {key: value for key, value in config.get("known_red", {}).items()
                 if key != "pending"}
    assert {key: evidence[key] for key in known_red} == known_red, config.get("known_red")
    verdict = checkers.check_reliability(
        {"expected_outcome": "pass" if expected_status == "succeeded" else "fail"},
        {key: value for key, value in evidence.items() if key not in known_red})
    if not verdict["reliability_ok"]:
        failures.append(f"红线：{verdict['reliability_failures']}；错误={out['run'].get('error')!r}"
                        f"；崩溃={crashes}；残留进程={left}")
    if (scenario / "workspace.expected").is_dir():
        failures += await _check_workspace(stack, out, scenario / "workspace.expected")
    assert not failures, "\n".join(failures)

    rows = Normalizer(str(stack.api_dir)).rows(
        [("event", e) for e in split_unordered(out["events"])]
        + [("reply", {"text": out["reply"]})]
        + [("usage", u) for u in out["usage"]]
        + [("tokens", t["tokens"]) for t in turns])
    # Pi entry ids are random 8-character hex, unlike the UUID ledger ids handled above.
    entries = {}
    for row in rows:
        if row.get("type", "").startswith("compaction.") and "firstKeptEntryId" in row["payload"]:
            payload = row["payload"]
            entry = payload["firstKeptEntryId"]
            payload["firstKeptEntryId"] = entries.setdefault(entry, f"{{{{pi-entry:{len(entries) + 1}}}}}")
    actual = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    expected_path = scenario / "events.expected.jsonl"
    if update:
        expected_path.write_text(actual, encoding="utf-8")
        return
    assert expected_path.is_file(), f"{expected_path.name} 不存在；先跑 --update 生成并核对"
    expected = expected_path.read_text(encoding="utf-8")
    if actual != expected:
        pytest.fail(_snapshot_diff(expected, actual), pytrace=False)


async def _check_compaction(stack, out: dict, scenario: Path, config: dict) -> None:
    """Check the injected compaction outcome before exempting it from the red line."""
    assert out["run"]["status"] == config["status"], out["run"].get("error")
    events = out["events"]
    compactions = [e for e in events if e["type"].startswith("compaction.")]
    failure = config.get("compaction_failure")
    assert [e["type"] for e in compactions] == [
        "compaction.begin", "compaction.failed" if failure else "compaction.end"]
    if failure:
        payload = compactions[-1]["payload"]
        assert {k: payload[k] for k in failure} == failure
        assert payload["error"]
        assert "已压缩" not in json.dumps(compactions, ensure_ascii=False)
    if config["status"] == "failed":
        assert out["run"]["error"] == "Compaction summary is empty"
        assert any(e["type"] == "run.error" and
                   e["payload"]["code"] == "context.compaction_failed" for e in events)
        assert out["reply"]
        assert not any(e["type"] == "tool.call"
                       for e in events[events.index(compactions[-1]) + 1:])
        requests = [json.loads(line) for line in stack.upstream_log.read_text().splitlines()]
        (pending,) = [r for r in requests if r["action"] == "script_headers_only"]
        assert any(r["seq"] == pending["seq"] and r["action"] == "client_closed"
                   for r in requests)
        assert not any(r["action"] == "hold_expired" for r in requests)
    else:
        begin, end = (events.index(e) for e in compactions)
        calls = [i for i, e in enumerate(events) if e["type"] == "tool.call"]
        assert any(i < begin for i in calls)
        assert any(i > end for i in calls)
    steps = [json.loads(line) for line in (scenario / "script.jsonl").read_text().splitlines()]
    expected = {c["arguments"]["title"]: c["arguments"]["content"].encode()
                for step in steps for c in step.get("calls", [])
                if c["name"] == "workspace_write_file"}
    artifacts = {a["title"]: a for a in out["artifacts"]}
    assert artifacts.keys() == expected.keys()
    for title, content in expected.items():
        assert await stack.content(artifacts[title]["id"]) == content


async def test_retired_image_call_continues_with_chinese_result(tmp_path, stack_for):
    """Pi rejects an unknown tool before gateway dispatch. Check the actual session receipt."""
    reply = "这里画不了照片、插画，可以做结构图、统计图、网页图形。"
    steps = [
        {"kind": "tool", "calls": [{"name": "generate_image", "arguments": {"prompt": "插画"}}]},
        {"kind": "text", "text": reply},
    ]
    (tmp_path / "script.jsonl").write_text("".join(json.dumps(s) + "\n" for s in steps))
    stack = await stack_for(tmp_path)
    out = await stack.run(CONVERSATION, "画一幅插画")
    assert out["run"]["status"] == "succeeded"
    assert reply in out["reply"] and not out["artifacts"]
    assert stack.upstream_calls() == 2
    results = [
        message
        for path in (tmp_path / "pi-sessions").rglob("*.jsonl")
        for entry in map(json.loads, path.read_text().splitlines())
        if (message := entry.get("message") or {}).get("toolName") == "generate_image"
    ]
    assert results and results[0]["isError"]
    assert results[0]["content"][0]["text"] == reply
    event = next(e for e in out["events"] if e["type"] == "tool.result")
    assert event["payload"]["user_message"] == reply
