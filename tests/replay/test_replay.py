"""Long-task replay (pico#1597): real door, real Pi, scripted model, nothing leaves the box.

Each ``testdata/replay/<scenario>/`` holds ``script.jsonl`` (one line per model call,
see scripts/pico-fault-upstream.py) and ``events.expected.jsonl``: the normalised run
events (racing ones last, ``"seq": "unordered"``), the text the client's stream got, then
the usage rows and points (``src`` says which). Optional ``workspace.expected/``: files the
run must have delivered, compared with what the store reads back (not the model's claim).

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
from decimal import Decimal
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
    silent = status != "succeeded" and not (run.get("error") or out["task"]["latest_run"].get(
        "user_message"))
    billed = Decimal(str(out["points"].get("points") or 0))
    return {
        "status": status,
        "crashes": len(crashes),
        "hung_or_zombies": len(left),
        "compaction_failed": sum(e["type"] == "compaction.failed" for e in events),
        "fake_deliveries": len(unreadable) + int(status == "succeeded" and not listed),
        "billing_overcharges": int(status in {"failed", "cancelled"} and billed != 0),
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


@pytest.mark.parametrize("name", NAMES)
async def test_replay(name, stack_for, offline, update, caplog):
    caplog.set_level(logging.ERROR)
    scenario = SCENARIOS / name
    stack = await stack_for(scenario)
    out = await stack.run(CONVERSATION, PROMPT)
    left = await _leftover_processes()
    crashes = [f"{r.name}: {r.getMessage()}" for r in caplog.records if _crash(r)]

    guard, _ = offline
    failures = list(stack.upstream.problems())
    if outbound := guard.hits + stack.outbound_log.read_text(encoding="utf-8").splitlines():
        failures.append(f"出网了（已拦下）：{outbound}")
    evidence = await _evidence(stack, out, crashes, left)
    verdict = checkers.check_reliability({"expected_outcome": "pass"}, evidence)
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
        + [("points", out["points"])])
    actual = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    expected_path = scenario / "events.expected.jsonl"
    if update:
        expected_path.write_text(actual, encoding="utf-8")
        return
    assert expected_path.is_file(), f"{expected_path.name} 不存在；先跑 --update 生成并核对"
    expected = expected_path.read_text(encoding="utf-8")
    if actual != expected:
        pytest.fail(_snapshot_diff(expected, actual), pytrace=False)
