"""T-ASK-USER · park until the teacher picks."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.ask_user import ASK_TIMEOUT_SEC, answer, cancel, park, pending
from pico_orchestrator.capability_loading import CORE_VISIBLE_TOOLS
from pico_orchestrator.true_pi.config import ALLOWED_GATEWAY_TOOLS
from pico_orchestrator.true_pi.runtime import _hitl_ask_timed_out


def test_ask_timeout_is_three_minutes_not_ten() -> None:
    assert ASK_TIMEOUT_SEC == 180.0


def test_ask_user_is_core_visible() -> None:
    assert "ask_user" in CORE_VISIBLE_TOOLS
    assert "ask_user" in ALLOWED_GATEWAY_TOOLS


def test_pi_ask_user_does_not_quiz_collect_backend() -> None:
    """pico#1320: ask_user's description was slimmed to a one-liner — the
    'do not quiz about a topic' posture now lives in system.md's default-and-go
    rule. Scene / backend words must still never leak into the tool surface."""
    ts = (ROOT / "services" / "true_pi_bridge" / "pico-gateway-tools.ts").read_text(
        encoding="utf-8"
    )
    assert "cannot go on without their choice" in ts
    assert "试卷" not in ts
    assert "示意图" not in ts
    assert "Supabase" not in ts
    assert "DeepSeek official" not in ts


def test_ask_user_progress_is_waiting_not_generic_tool() -> None:
    from pico_orchestrator.workbench_progress import workbench_tool_step_line

    assert workbench_tool_step_line("ask_user") == "在等你选"


def test_tool_call_progress_stays_out_of_product_bubble() -> None:
    src = (ROOT / "services/api/app/openai_compat.py").read_text(encoding="utf-8")
    start = src.find('elif event_type == "tool.call":')
    assert start != -1
    nxt = src.find("elif event_type ==", start + len('elif event_type == "tool.call":'))
    block = src[start:nxt]
    # Workbench bubble stays clean. School rail has no TaskRunBar, so
    # tool process may ride content — only behind edu_sidebar.
    gated = False
    saw_delta = False
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("if edu_sidebar:"):
            gated = True
            continue
        # _sidebar_step: delta on the school rail, pico_progress in a box turn.
        if 'q.put(("delta"' not in stripped and "q.put(_sidebar_step(" not in stripped:
            continue
        saw_delta = True
        assert gated, "tool.call must not write the workbench bubble"
    assert gated and saw_delta
    assert "sidebar_progress_delta" in block


def test_system_identity_is_pico_never_backend_model() -> None:
    system = (ROOT / "services/orchestrator/pico_orchestrator/agent_assets/system.md").read_text(
        encoding="utf-8"
    )
    assert "You are **Pico**" in system
    assert "Do not name the underlying model, provider or service" in system
    assert "pick a sensible default and go" in system
    assert "ask only when you cannot go on without it" in system
    assert "示意图" not in system


async def test_park_resolves_on_answer() -> None:
    events: list[tuple[str, dict]] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))

    async def picker() -> None:
        for _ in range(50):
            if pending("run-ask"):
                assert answer("run-ask", "解释一下")
                return
            await asyncio.sleep(0.01)
        raise AssertionError("never parked")

    parked, _ = await asyncio.gather(
        park("run-ask", "你想做什么？", ["解释一下", "改文件"], emit, timeout=2),
        picker(),
    )
    assert parked == {"ok": True, "answer": "解释一下", "question": "你想做什么？"}
    kinds = [item[0] for item in events]
    assert kinds == ["ui.prompt.begin", "ui.prompt.end"]
    assert events[0][1]["options"] == ["解释一下", "改文件"]
    assert pending("run-ask") is None


async def test_park_timeout_reports_unanswered_without_choosing() -> None:
    events: list[tuple[str, dict]] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))

    out = await park(
        "run-to",
        "计划好了，下一步？",
        ["确认执行", "先不执行"],
        emit,
        timeout=0.05,
    )
    assert out["answered"] is False
    assert out["pending"] is True
    assert "answer" not in out
    assert "error" not in out
    assert "按最稳妥、事后最容易改的做法继续" in out["note"]
    kinds = [item[0] for item in events]
    assert "ui.prompt.begin" in kinds
    assert events[-1][0] == "ui.prompt.end"
    assert events[-1][1]["waiting"] is False
    assert events[-1][1]["pending"] is True
    assert events[-1][1]["text"] == "先按自己的判断往下做了，仍可回答"
    assert "老师稍后如果回答，会作为一条插话送到你这里，到时按老师的答案调整。" in out["note"]
    assert pending("run-to") is None


async def test_park_rejects_one_option() -> None:
    out = await park("run-bad", "?", ["only"], None)
    assert out["ok"] is False
    assert pending("run-bad") is None


async def test_second_park_on_new_run_ignores_old_answer() -> None:
    first = asyncio.create_task(
        park("run-old", "确认第一页？", ["确认发布 a", "取消"], None, timeout=2)
    )
    second = asyncio.create_task(
        park("run-new", "确认第二页？", ["确认发布 b", "取消"], None, timeout=2)
    )
    for _ in range(50):
        if pending("run-old") and pending("run-new"):
            break
        await asyncio.sleep(0.01)
    assert pending("run-old") is not None
    assert pending("run-new") is not None
    assert answer("run-old", "取消") is True
    assert answer("run-old", "确认发布 b") is False
    assert pending("run-new") is not None
    assert answer("run-new", "确认发布 b") is True
    old, new = await asyncio.gather(first, second)
    assert old == {"ok": True, "answer": "取消", "question": "确认第一页？"}
    assert new == {"ok": True, "answer": "确认发布 b", "question": "确认第二页？"}
    assert pending("run-old") is None
    assert pending("run-new") is None


def test_hitl_timeout_flag_only_covers_plan_confirmation() -> None:
    assert _hitl_ask_timed_out(type("T", (), {})()) is False
    assert _hitl_ask_timed_out(type("T", (), {"ask_timed_out": True})()) is False
    assert _hitl_ask_timed_out(type("T", (), {"plan_ask_timed_out": True})()) is True


async def test_ask_user_unanswered_result_is_http_200() -> None:
    from unittest.mock import AsyncMock, patch

    from pico_orchestrator.tools_builtin import build_default_gateway
    from pico_orchestrator.true_pi.tool_server import ToolServer

    class _Store:
        async def write(self, principal, *, title, content, kind):
            return {"title": title, "kind": kind}

        async def read(self, principal, *, artifact_id, title):
            return None

        async def list(self, principal, *, limit):
            return []

    class _Principal:
        def __init__(self) -> None:
            self.school_id = "school-a"
            self.membership_id = "member-a"
            self.scopes = ["ai:run"]

    server = ToolServer(
        principal=_Principal(),
        gateway=build_default_gateway(_Store()),  # type: ignore[arg-type]
        run_id="ask-200",
    )
    parked = {"answered": False, "pending": True, "question": "哪一步？", "note": "继续"}
    await server.start()
    try:
        import json as _json

        with patch("pico_orchestrator.ask_user.park", AsyncMock(return_value=parked)):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            body = _json.dumps(
                {"tool": "ask_user", "arguments": {"question": "哪一步？", "options": ["A", "B"]}}
            ).encode()
            req = (
                f"POST /v1/tool HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"Authorization: Bearer {server.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode() + body
            writer.write(req)
            await writer.drain()
            data = await reader.read(65536)
            writer.close()
            await writer.wait_closed()
        header, _, rest = data.partition(b"\r\n\r\n")
        status = int(header.split()[1])
        payload = _json.loads(rest.decode() or "{}")
    finally:
        await server.stop()

    assert status == 200
    assert payload["ok"] is True
    assert payload["result"] == parked
    assert server.unanswered_asks == ["哪一步？"]
    assert not hasattr(server, "ask_timed_out")
    assert not hasattr(server, "ask_timeout_hook")


async def test_cancel_drops_pending() -> None:
    async def emit(_kind: str, _payload: dict) -> None:
        return

    task = asyncio.create_task(
        park("run-cancel", "还做吗？", ["继续", "停下"], emit, timeout=2)
    )
    for _ in range(50):
        if pending("run-cancel"):
            break
        await asyncio.sleep(0.01)
    cancel("run-cancel")
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert pending("run-cancel") is None


async def test_next_ask_cannot_precede_the_previous_late_receipt() -> None:
    from pico_orchestrator import ask_user

    rid = "two-questions"
    order = []
    started = asyncio.Event()

    async def deliver(question, choice):
        order.append("ui.prompt.end")

    async def emit(kind, payload):
        order.append(kind)
        if kind == "ui.prompt.begin":
            assert answer(rid, "横版")

    async def next_ask():
        started.set()
        return await park(rid, "方向？", ["横版", "竖版"], emit, timeout=1)

    ask_user.register_late_sink(rid, deliver, lock=asyncio.Lock())
    try:
        async with ask_user.late_sink(rid) as send:
            task = asyncio.create_task(next_ask())
            await started.wait()
            await send("纸张？", "A3")
        assert (await task)["answer"] == "横版"
        assert order == ["ui.prompt.end", "ui.prompt.begin", "ui.prompt.end"]
    finally:
        ask_user.unregister_late_sink(rid)


async def test_parallel_asks_park_in_order() -> None:
    rid = "parallel"
    events = []

    async def emit(kind, payload):
        events.append(payload["text"])

    first = asyncio.create_task(park(rid, "纸张？", ["A3", "A4"], emit, timeout=0.02))
    second = asyncio.create_task(park(rid, "方向？", ["横", "竖"], emit, timeout=1))
    try:
        assert (await first)["pending"]
        await asyncio.sleep(0)
        assert events == ["纸张？", "先按自己的判断往下做了，仍可回答", "方向？"]
        assert answer(rid, "横")
        assert (await second)["answer"] == "横"
    finally:
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)


def test_two_asks_start_their_http_wait_separately(tmp_path: Path) -> None:
    import shutil
    import subprocess

    import pytest
    from test_lazy_page_hands import _HOOKS, BRIDGE, _node_strips_types

    if not _node_strips_types():
        pytest.skip("needs node >= 22.18 (type stripping)")
    hooks = tmp_path / "hooks.mjs"
    hooks.write_text(_HOOKS)
    script = tmp_path / "asks.mjs"
    script.write_text("""
import { register } from "node:module";
import assert from "node:assert/strict";
register(process.argv[2]);
const bridge = await import(process.argv[3]);
const tools = {};
bridge.default({ on() {}, registerTool(t) { tools[t.name] = t; } });
const starts = [];
let now = 0;
globalThis.fetch = async (_, init) => {
  const {tool} = JSON.parse(init.body);
  starts.push([tool, now]);
  if (tool === "web_search") return Response.json({ok: true, result: {}});

  await Promise.resolve();
  now += 180;
  return Response.json({ ok: true, result: { pending: true } });
};
// Pi 0.84.4 executeToolCalls chooses the execution mode for the whole batch.
const calls = [tools.ask_user, tools.web_search, tools.ask_user];
const execute = (tool, i) => tool.execute(String(i), {question: String(i), options: ["A","B"]});
if (calls.some(t => t.executionMode === "sequential")) {
  for (const [i, tool] of calls.entries()) await execute(tool, i);
} else {
  await Promise.all(calls.map(execute));
}
assert.deepEqual(starts.filter(([name]) => name === "web_search"), [["web_search", 0]]);
assert.deepEqual(starts.filter(([name]) => name === "ask_user"), [["ask_user", 0], ["ask_user", 180]]);
assert.notEqual(tools.web_search.executionMode, "sequential");
""")
    subprocess.run(
        [shutil.which("node"), str(script), hooks.as_uri(), BRIDGE.as_uri()],
        env={"PICO_TRUE_PI_TOOL_URL": "http://localhost", "PICO_TRUE_PI_TOOL_TOKEN": "test"},
        check=True,
    )


def test_parallel_page_changes_are_recorded_in_the_order_written(tmp_path: Path) -> None:
    """#1968: three changes in one turn; the first is slowest and the second is refused."""
    import shutil
    import subprocess

    import pytest
    from test_lazy_page_hands import _HOOKS, BRIDGE, _node_strips_types

    if not _node_strips_types():
        pytest.skip("needs node >= 22.18 (type stripping)")
    hooks = tmp_path / "hooks.mjs"
    hooks.write_text(_HOOKS)
    script = tmp_path / "changes.mjs"
    script.write_text("""
import { register } from "node:module";
import assert from "node:assert/strict";
register(process.argv[2]);
const bridge = await import(process.argv[3]);
const tools = {};
bridge.default({ on() {}, registerTool(t) { tools[t.name] = t; } });
const recorded = [];
let asked = false;
globalThis.fetch = async (_, init) => {
  const { tool, arguments: args } = JSON.parse(init.body);
  // A page change must not wait behind a question the user has yet to answer.
  if (tool === "ask_user") { asked = true; return new Promise(() => {}); }
  await new Promise((done) => setTimeout(done, args.idempotency_key === "rows" ? 60 : 5));
  recorded.push(args.idempotency_key);
  if (args.idempotency_key === "bad") return Response.json({ ok: false, error: "refused" }, { status: 400 });
  return Response.json({ ok: true, result: { staged: 1 } });
};
void tools.ask_user.execute("q", { question: "?", options: ["A", "B"] });
const ended = await Promise.allSettled(["rows", "bad", "save"].map((key) =>
  tools.propose_page_mutation.execute(key, { affordance_id: key, summary: key, idempotency_key: key })));
await new Promise((done) => setTimeout(done, 0));
assert.equal(asked, true);
assert.deepEqual(recorded, ["rows", "bad", "save"]);
assert.equal(ended[0].status, "fulfilled");
assert.equal(ended[2].status, "fulfilled");
assert.notEqual(tools.propose_page_mutation.executionMode, "sequential");
process.exit(0);
""")
    subprocess.run(
        [shutil.which("node"), str(script), hooks.as_uri(), BRIDGE.as_uri()],
        env={"PICO_TRUE_PI_TOOL_URL": "http://localhost", "PICO_TRUE_PI_TOOL_TOKEN": "test"},
        check=True,
    )


async def test_park_emits_free_text_default_and_plan_select_sets_false() -> None:
    events: list[tuple[str, dict]] = []

    async def emit(kind: str, payload: dict) -> None:
        events.append((kind, payload))
        if kind == "ui.prompt.begin":
            assert answer("run-ft-default", "随便写")

    res = await park("run-ft-default", "方向？", ["横版", "竖版"], emit, timeout=1)
    assert res == {"ok": True, "answer": "随便写", "question": "方向？"}
    assert events[0][1]["free_text"] is True

    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi.client import FakeTransport
    from pico_orchestrator.true_pi.runtime import run_true_pi_agent

    class _P:
        school_id, membership_id, scopes = "school-a", "member-a", ["ai:run"]

    plan_events: list[tuple[str, dict]] = []

    async def plan_emit(kind: str, payload: dict) -> None:
        plan_events.append((kind, payload))
        if kind == "ui.prompt.begin":
            assert pending("run-plan-ft")["free_text"] is False
            assert answer("run-plan-ft", "确认执行")

    class _PlanSelectTransport(FakeTransport):
        async def send(self, command):
            await super().send(command)
            if command.get("type") == "prompt" and getattr(self, "ui_select", None):
                assert await self.ui_select("计划好了，下一步？", ["确认执行", "先不执行"]) == "确认执行"

    done = {"role": "assistant", "content": [{"type": "text", "text": "好了"}]}
    transport = _PlanSelectTransport(
        scripted=[
            {"type": "agent_start"},
            {"type": "turn_start"},
            {"type": "message_end", "message": done},
            {"type": "turn_end", "message": done},
            {"type": "agent_end", "willRetry": False, "messages": []},
        ]
    )

    async def no_cancel() -> bool:
        return False

    await run_true_pi_agent(
        prompt="做计划",
        principal=_P(),
        emit=plan_emit,
        is_cancelled=no_cancel,
        caps=RunCaps(min_artifacts=0, max_seconds=5, plan_on=True),
        transport=transport,
        run_id="run-plan-ft",
    )
    begins = [p for k, p in plan_events if k == "ui.prompt.begin"]
    assert len(begins) == 1 and begins[0]["free_text"] is False


async def test_ask_answer_endpoint_enforces_free_text_false_and_preserves_counterexamples(
    tmp_path: Path, monkeypatch
) -> None:
    from app import db as dbmod
    from app.db import RunRow, TaskRow, append_event, init_db, new_id, session_factory
    from app.main import app
    from app.settings import get_settings
    from httpx import ASGITransport, AsyncClient
    from pico_orchestrator import ask_user

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'ask1902.db'}")
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    factory = session_factory()

    async def make_run(status: str = "running") -> str:
        async with factory() as s:
            t = TaskRow(id=new_id(), school_id="school-a", membership_id="member-a", title="t")
            r = RunRow(id=new_id(), task_id=t.id, status=status, prompt="p")
            s.add_all((t, r))
            await s.commit()
            return r.id

    async def post(rid: str, text: str, *, member: str = "member-a", event_id: str | None = None):
        hdrs = {"Authorization": "Bearer pico-dev", "X-Pico-Membership-Id": member}
        body = {"answer": text, **({"event_id": event_id} if event_id is not None else {})}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            return await c.post(f"/v1/runs/{rid}/ask-answer", json=body, headers=hdrs)

    try:
        # 1. Plan confirm (free_text=False): invalid free text -> 422 without consuming; valid option -> 200
        rid = await make_run()
        begin_id: list[str] = []

        async def db_emit(kind: str, payload: dict) -> None:
            async with factory() as s:
                row = await append_event(s, rid, kind, payload)
                if kind == "ui.prompt.begin":
                    begin_id.append(row.id)

        task = asyncio.create_task(
            park(rid, "计划好了，下一步？", ["确认执行", "先不执行"], db_emit, timeout=2, require_answer=True, free_text=False)
        )
        for _ in range(50):
            if pending(rid) and begin_id:
                break
            await asyncio.sleep(0.01)
        bad1 = await post(rid, "帮我顺便改下标题")
        assert bad1.status_code == 422 and bad1.json() == {"detail": "这一问只能从选项里选"}
        assert pending(rid) is not None
        bad2 = await post(rid, "随便填", event_id=begin_id[0])
        assert bad2.status_code == 422 and bad2.json() == {"detail": "这一问只能从选项里选"}
        assert pending(rid) is not None
        ok = await post(rid, "确认执行", event_id=begin_id[0])
        assert ok.status_code == 200 and ok.json() == {"ok": True, "run_id": rid}
        assert (await task) == {"ok": True, "answer": "确认执行", "question": "计划好了，下一步？"}

        # 2. Tool ask (free_text=True): custom free text -> 200 and passed verbatim
        rid_ft = await make_run()
        ft_task = asyncio.create_task(park(rid_ft, "风格？", ["简洁", "详细"], None, timeout=2))
        for _ in range(50):
            if pending(rid_ft):
                break
            await asyncio.sleep(0.01)
        ft_ok = await post(rid_ft, "按高三复习口径")
        assert ft_ok.status_code == 200
        assert (await ft_task)["answer"] == "按高三复习口径"

        # 3. Late-answer path: free_text=False rejects invalid (422) without invoking sink; legacy missing free_text allows free text
        rid_late = await make_run()
        delivered: list[str] = []

        async def sink(_begin, chosen: str) -> None:
            delivered.append(chosen)

        ask_user.register_late_sink(rid_late, sink, lock=asyncio.Lock())
        try:
            async with factory() as s:
                await append_event(s, rid_late, "ui.prompt.begin", {"text": "选一步", "options": ["甲", "乙"], "free_text": False})
                await append_event(s, rid_late, "ui.prompt.end", {"waiting": False, "pending": True})
            late_bad = await post(rid_late, "丙")
            assert late_bad.status_code == 422 and late_bad.json() == {"detail": "这一问只能从选项里选"}
            assert delivered == []
            late_ok = await post(rid_late, "甲")
            assert late_ok.status_code == 200 and late_ok.json()["late"] is True
            assert delivered == ["甲"]

            rid_legacy = await make_run()
            legacy_got: list[str] = []

            async def legacy_sink(_b, chosen: str) -> None:
                legacy_got.append(chosen)

            ask_user.register_late_sink(rid_legacy, legacy_sink, lock=asyncio.Lock())
            try:
                async with factory() as s:
                    await append_event(s, rid_legacy, "ui.prompt.begin", {"text": "旧事件", "options": ["A", "B"]})
                    await append_event(s, rid_legacy, "ui.prompt.end", {"waiting": False, "pending": True})
                leg_ok = await post(rid_legacy, "旧版自填文字")
                assert leg_ok.status_code == 200 and legacy_got == ["旧版自填文字"]
            finally:
                ask_user.unregister_late_sink(rid_legacy)
        finally:
            ask_user.unregister_late_sink(rid_late)

        # 4. Counterexamples: empty -> 409 no pending question; finished -> 409; other user / cross-school -> 404
        rid_empty = await make_run()
        r_empty = await post(rid_empty, "任意")
        assert r_empty.status_code == 409 and r_empty.json()["detail"] == "no pending question"
        rid_done = await make_run(status="succeeded")
        assert (await post(rid_done, "任意")).status_code == 409
        assert (await post(rid_empty, "任意", member="member-b")).status_code == 404
        assert (await post(rid_empty, "任意", member="school-b:member-a")).status_code == 404
    finally:
        if dbmod._engine is not None:
            await dbmod._engine.dispose()
        dbmod._engine = None
        dbmod._Session = None
        get_settings.cache_clear()
