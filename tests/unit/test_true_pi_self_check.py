"""pico#1334 ②: before landing, the answer is checked against outputs/ in the live box."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator import sandbox_s1, upstream
from pico_orchestrator.gateway import ArtifactStore, ToolError
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.events import EventMapState
from pico_orchestrator.true_pi.runtime import _self_check_now, run_true_pi_agent
from pico_orchestrator.true_pi.self_check import (
    _BOX_SCRIPT,
    answer_claims_files,
    box_check_command,
    parse_box_report,
    self_check_facts,
    self_check_failure,
    self_check_prompt,
)


def _report(files: list[dict[str, Any]] | None = None, names: list[str] | None = None) -> dict[str, Any]:
    files = files or []
    return {"files": files, "names": names if names is not None else [f["name"] for f in files]}


def test_named_file_missing_is_a_fact() -> None:
    # Ruler s13 R16 turn 2: renamed in the answer, never written.
    text = "好的，已按要求修改并重新生成 Word 文件。文件已保存到 `/workspace/outputs/高三（2）班班级公约.docx`。"
    facts = self_check_facts(text, _report(names=["班级公约.docx"]), had_files_before=True)
    assert facts == ["回答提到的 高三（2）班班级公约.docx 在 outputs 里没有。"]


def test_named_screenshot_in_ledger_is_not_missing() -> None:
    text = "已提交表单。截图见《demoqa-form-submitted.png》。"
    assert self_check_facts(
        text, _report(), had_files_before=False, artifact_titles={"demoqa-form-submitted.png"}
    ) == []
    assert self_check_facts(
        text, _report(), had_files_before=False, artifact_titles={"other.png"}
    ) == ["回答提到的 demoqa-form-submitted.png 在 outputs 里没有。"]
    assert self_check_facts(
        "请下载《demoqa-form-submitted.png》。",
        _report(),
        had_files_before=False,
        artifact_titles={"demoqa-form-submitted.png"},
    ) == []


def test_unquoted_screenshot_in_ledger_satisfies_delivery_claim() -> None:
    text = "截图已生成，文件名为 demoqa-form-submitted.png"
    assert self_check_facts(text, _report(), had_files_before=False) == [
        "回答说交了文件，但这一轮 outputs 里没有新文件，也没有改过的文件。"
    ]
    assert self_check_facts(
        text, _report(), had_files_before=False, artifact_titles={"demoqa-form-submitted.png"}
    ) == []


def test_naming_the_teachers_upload_is_not_a_miss() -> None:
    # Ruler s4b R10 / R11: the answer named the uploaded input; the old check sent the model
    # to copy it into outputs/ (R10) or failed the run (R11).
    report = {**_report([{"name": "期中考试通知.docx", "ext": ".docx", "chars": 300}]), "others": ["r11_notice.pdf"]}
    text = "已根据 `r11_notice.pdf` 转成 Word：`/workspace/outputs/期中考试通知.docx`。"
    assert self_check_facts(text, report, had_files_before=False) == []
    # An outputs/ path still has to be in outputs.
    assert self_check_facts("见 outputs/r11_notice.pdf", report, had_files_before=False) == [
        "回答提到的 r11_notice.pdf 在 outputs 里没有。"
    ]


def test_naming_a_file_the_teacher_inlined_is_not_a_miss() -> None:
    # edu-core#4018: the edu sidebar inlines attachments into the text, so 新生.csv is
    # never in the box; naming it back must not fail the run.
    asked = "按包里的名单加学生\n附件 新生材料.zip 包里读了 2 份\n附件 新生.csv\n姓名,班级,性别"
    text = "按「新生.csv」里的 2 人放进核对表了，点写入才建档。"
    assert self_check_facts(text, _report(), had_files_before=False, asked=asked) == []
    assert self_check_facts(text, _report(), had_files_before=False) == ["回答提到的 新生.csv 在 outputs 里没有。"]
    # Still a miss when the answer says it is in outputs/.
    assert self_check_facts("见 outputs/新生.csv", _report(), had_files_before=False, asked=asked) == [
        "回答提到的 新生.csv 在 outputs 里没有。"
    ]


def test_claim_without_new_file_same_as_delivery_gate() -> None:
    claim = "通知已生成，请下载。"
    assert self_check_facts(claim, _report(), had_files_before=False)
    # Restating an earlier turn's file is not a miss (#1167) …
    assert self_check_facts(claim, _report(names=["a.docx"]), had_files_before=True) == []
    # … saying it was made again this turn is.
    assert self_check_facts("已重新生成课件。", _report(names=["a.pptx"]), had_files_before=True)


def test_good_delivery_and_clarification_have_no_facts() -> None:
    good = _report([{"name": "班级公约.docx", "ext": ".docx", "chars": 300}])
    assert self_check_facts("已完成！文件已保存到 `/workspace/outputs/班级公约.docx`。", good, had_files_before=False) == []
    ask = "开始之前想先确认两点：要几页？用哪个模板？"
    assert self_check_facts(ask, _report(), had_files_before=False) == []


def test_unopenable_and_empty_files() -> None:
    facts = self_check_facts(
        "已生成。",
        _report(
            [
                {"name": "a.docx", "ext": ".docx", "error": "BadZipFile"},
                {"name": "b.docx", "ext": ".docx", "chars": 3},
                {"name": "c.pptx", "ext": ".pptx", "slides": 2, "titled": 0},
                {"name": "d.xlsx", "ext": ".xlsx", "cells": 0},
            ]
        ),
        had_files_before=False,
    )
    assert facts == [
        "a.docx 打不开（BadZipFile）。",
        "b.docx 打开后正文只有 3 个字。",
        "c.pptx 打开后没有有字的页。",
        "d.xlsx 打开后所有表都是空的。",
    ]


def test_counts_against_the_files() -> None:
    deck = _report([{"name": "光合作用.pptx", "ext": ".pptx", "slides": 6, "titled": 6}])
    assert self_check_facts("已生成 10 张幻灯片的课件。", deck, had_files_before=False) == [
        "光合作用.pptx 有 6 张幻灯片，回答说 10 张。"
    ]
    assert self_check_facts("已生成六页 PPT。", deck, had_files_before=False) == []
    pdf = _report([{"name": "卷.pdf", "ext": ".pdf", "pages": 3}])
    assert self_check_facts("已导出 4 页 PDF。", pdf, had_files_before=False) == ["卷.pdf 有 3 页，回答说 4 页。"]
    three = _report([{"name": f"{i}.docx", "ext": ".docx", "chars": 300} for i in range(3)])
    assert self_check_facts("5 份家长通知已生成。", three, had_files_before=False) == [
        "这一轮有 3 个新文件，回答说 5 份。"
    ]
    # Five notices in one document is a choice, not a miss.
    one = _report([{"name": "通知.docx", "ext": ".docx", "chars": 900}])
    assert self_check_facts("5 份家长通知已生成，在一个文档里。", one, had_files_before=False) == []


def test_copy_count_combines_all_outputs_and_ledger_files_by_title() -> None:
    report = _report([{"name": name, "ext": ".png"} for name in ("a.png", "b.png")])
    facts = self_check_facts(
        "已交付 5 份文件，见 `a.png`、`c.png`。",
        report,
        had_files_before=False,
        artifact_titles={"a.png", "c.png", "unmentioned.png"},
    )
    assert facts == ["这一轮有 4 个新文件，回答说 5 份。"]


def test_recap_cannot_borrow_a_new_workspace_title():
    report = _report([{"name": "new.txt"}], names=["old.txt", "new.txt"])
    answer = "上轮已生成一份，见「new.txt」。本轮已生成一份，见「new.txt」。"
    assert self_check_facts(answer, report, had_files_before=True) == [
        "回答提到的 new.txt 不在此前交付的文件里。"
    ]


def test_prompt_is_facts_only_and_failure_fits_user_errors() -> None:
    facts = ["回答提到的 a.docx 在 outputs 里没有。", "b.pptx 有 6 张幻灯片，回答说 10 张。"]
    plain = "系统核对：\n- 回答提到的 a.docx 在 outputs 里没有。\n- b.pptx 有 6 张幻灯片，回答说 10 张。"
    # A command receipt, not the teacher talking (s4c R06: 「你核对得对」).
    assert self_check_prompt(facts) == f"Ran `cat /workspace/.pico/self-check.txt`\n```\n{plain}\n```"
    assert self_check_prompt(facts, written=False) == plain
    msg = self_check_failure(facts)
    assert msg.startswith("交付前核对没通过：回答提到的 a.docx") and "另有 1 处" in msg
    assert len(self_check_failure(["很长" * 200])) <= 180


def test_box_script_reads_outputs(tmp_path: Path) -> None:
    import docx
    import pptx

    out = tmp_path / "outputs"
    out.mkdir()
    d = docx.Document()
    d.add_paragraph("各位家长：本周五下午三点在报告厅召开家长会，请准时参加。")
    d.save(out / "通知.docx")
    p = pptx.Presentation()
    for _ in range(3):
        s = p.slides.add_slide(p.slide_layouts[1])
        s.shapes.title.text = "页"
    p.save(out / "课件.pptx")
    (out / "坏.xlsx").write_bytes(b"not a zip")
    (out / "旧.md").write_text("old")
    (tmp_path / "attachments").mkdir()
    (tmp_path / "attachments" / "r11_notice.pdf").write_bytes(b"%PDF")
    (tmp_path / ".pico").mkdir()
    (tmp_path / ".pico" / "session.jsonl").write_text("{}")
    import hashlib

    before = {"outputs/旧.md": {"sha256": hashlib.sha256(b"old").hexdigest()}}
    snap = base64.b64encode(json.dumps({k: v["sha256"] for k, v in before.items()}).encode()).decode()
    run = subprocess.run(
        [sys.executable, "-", snap, str(tmp_path)], input=_BOX_SCRIPT, capture_output=True, text=True, check=True
    )
    report = parse_box_report(run.stdout)
    assert report is not None
    rows = {f["name"]: f for f in report["files"]}
    assert set(rows) == {"通知.docx", "课件.pptx", "坏.xlsx"}
    assert rows["通知.docx"]["chars"] > 20
    assert rows["课件.pptx"]["slides"] == 3 and rows["课件.pptx"]["titled"] == 3
    assert rows["坏.xlsx"]["error"]
    assert "旧.md" in report["names"]
    assert report["others"] == ["r11_notice.pdf"]
    assert box_check_command(before).startswith("echo ")


def _turn(answer: str) -> list[dict[str, Any]]:
    msg = {"role": "assistant", "content": [{"type": "text", "text": answer}]}
    return [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_end", "message": msg},
        {"type": "turn_end", "toolResults": [], "message": msg},
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]


class _Principal:
    school_id = "school-a"
    membership_id = "member-a"
    scopes = ("ai:run",)


async def _not_cancelled() -> bool:
    return False


async def _run(
    monkeypatch,
    transport: FakeTransport,
    *,
    run_id: str | None = None,
    artifact_store: ArtifactStore | None = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    from pico_orchestrator.true_pi import runner

    async def fake_list(_key: Any) -> dict[str, Any]:
        # Turn 1 of the conversation already wrote 班级公约.docx.
        return {"outputs/班级公约.docx": {"sha256": "v1"}}

    async def fake_land(**_kw: Any) -> list[tuple[str, dict[str, Any]]]:
        return [("workspace_output", {"artifact_id": "a1", "title": "高三（2）班班级公约.docx"})]

    monkeypatch.setattr(runner, "list_outputs", fake_list)
    monkeypatch.setattr(runner, "land_outputs", fake_land)
    transport.runner = SimpleNamespace(key="ws-key")
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(k: str, p: dict[str, Any]) -> None:
        events.append((k, p))

    result = await run_true_pi_agent(
        prompt="把标题改成高三（2）班班级公约",
        principal=_Principal(),
        emit=emit,
        is_cancelled=_not_cancelled,
        artifact_store=artifact_store,
        caps=RunCaps(min_artifacts=0, max_seconds=20),
        transport=transport,
        run_id=run_id,
    )
    return result, events


_MISSING = json.dumps({"files": [], "names": ["班级公约.docx"]})
_FIXED = json.dumps(
    {"files": [{"name": "高三（2）班班级公约.docx", "ext": ".docx", "chars": 200}], "names": ["高三（2）班班级公约.docx"]}
)
_CLAIM = "已修改，文件已保存到 `/workspace/outputs/高三（2）班班级公约.docx`。"
_LEDGER_RUN = "self-check-ledger"


@pytest.fixture
async def run_ledger(monkeypatch) -> AsyncIterator[ArtifactStore]:
    from app import db as app_db
    from app.artifact_store import LedgerArtifactStore
    from app.db import Base, RunRow, TaskRow
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    monkeypatch.delenv("PICO_SANDBOX_DISK", raising=False)
    principal = _Principal()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(app_db, "_Session", factory)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as session:
            session.add(TaskRow(
                school_id=principal.school_id,
                membership_id=principal.membership_id,
                runs=[RunRow(id=_LEDGER_RUN)],
            ))
        yield LedgerArtifactStore(factory, run_id=_LEDGER_RUN)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_current_run_ledger_screenshot_needs_no_extra_round(monkeypatch, run_ledger) -> None:
    from pico_orchestrator.browser_screenshot import write_browser_screenshot
    from pico_orchestrator.sandbox_s2 import PNG_MAGIC

    shot = await write_browser_screenshot(
        run_ledger, _Principal(), name="demoqa-form-submitted.png", page_title="", png=PNG_MAGIC
    )
    transport = FakeTransport(
        scripted=_turn(f"已提交表单。截图见《{shot['title']}》。"),
        bash_outputs=[json.dumps(_report())],
    )
    result, events = await _run(
        monkeypatch, transport, run_id=_LEDGER_RUN, artifact_store=run_ledger
    )

    assert result.status == "succeeded"
    assert not [p for k, p in events if k == "run.resume"]
    assert len([c for c in transport.sent if c.get("type") == "bash"]) == 1


@pytest.mark.asyncio
async def test_current_run_with_only_a_plan_still_reports_missing_delivery(run_ledger) -> None:
    principal = _Principal()
    plan = await run_ledger.write(principal, title="工作计划", content="核对并截图", kind="plan")
    assert await run_ledger.list_run_titles(principal, run_id=_LEDGER_RUN) == {
        plan["title"]: plan["artifact_id"]
    }
    client = SimpleNamespace(bash=AsyncMock(return_value={"output": json.dumps(_report())}))
    facts = await _self_check_now(
        client, EventMapState(final_parts=["截图已生成"]), None, _LEDGER_RUN, "",
        artifact_store=run_ledger, principal=principal,
    )
    assert facts == ["回答说交了文件，但这一轮 outputs 里没有新文件，也没有改过的文件。"]


@pytest.mark.asyncio
async def test_a_name_the_school_field_numbered_is_not_missing(run_ledger) -> None:
    from app.db import RunRow, TaskRow, append_event, session_factory

    principal = _Principal()
    who = {"school_id": principal.school_id, "membership_id": principal.membership_id}
    async with session_factory().begin() as session:
        for convo, runs in (("c1", ["first", "next"]), ("c2", ["elsewhere"])):
            session.add(TaskRow(**who, conversation_id=convo, runs=[RunRow(id=r) for r in runs]))
    async with session_factory()() as session:
        await append_event(session, "first", "artifact.landed", {"title": "通知.docx", "saved_as": "通知（2）.docx"})

    async def facts(run_id: str, text: str) -> list[str]:
        box = json.dumps(_report(names=["通知.docx"]))
        client = SimpleNamespace(bash=AsyncMock(return_value={"output": box}))
        return await _self_check_now(
            client, EventMapState(final_parts=[text]), None, run_id, "",
            artifact_store=run_ledger, principal=principal,
        )

    said = "已存到七年级(1)班，那里已有同名的，这份叫“通知（2）.docx”。"
    assert await facts("first", said) == []
    assert await facts("first", said.replace("“通知（2）.docx”", "「**通知（2）.docx**」")) == []
    assert await facts("next", said) == []
    missing = ["回答提到的 通知（2）.docx 在 outputs 里没有。"]
    assert await facts("elsewhere", said) == missing
    assert await facts("first", "文件在 outputs/通知（2）.docx") == missing
    assert await facts("first", said.replace("2", "3")) == ["回答提到的 通知（3）.docx 在 outputs 里没有。"]


@pytest.mark.asyncio
async def test_current_run_title_lookup_propagates_io_timeout(monkeypatch) -> None:
    monkeypatch.setattr(sandbox_s1, "IO_TIMEOUT_S", 0)
    client = SimpleNamespace(bash=AsyncMock(return_value={"output": json.dumps(_report())}))
    store = SimpleNamespace(list_run_titles=AsyncMock(return_value={}))
    principal = _Principal()

    with pytest.raises(ToolError, match="list current run artifact titles timed out") as exc:
        await _self_check_now(
            client, EventMapState(final_parts=[_CLAIM]), None, "r1", "",
            artifact_store=store, principal=principal,
        )

    assert exc.value.code == "workspace.timeout"
    store.list_run_titles.assert_called_once_with(principal, run_id="r1", exclude_kinds=("plan",))


@pytest.mark.asyncio
async def test_one_extra_round_on_facts_then_succeeds(monkeypatch) -> None:
    transport = FakeTransport(
        scripted=_turn(_CLAIM),
        scripted_after_prompt=[_turn(_CLAIM)],
        bash_outputs=[_MISSING, "", _FIXED],
        assistant_text="",
    )
    result, events = await _run(monkeypatch, transport)
    assert result.status == "succeeded"
    prompts = [c["message"] for c in transport.sent if c.get("type") == "prompt"]
    assert prompts[-1].startswith("Ran `cat /workspace/.pico/self-check.txt`\n```\n系统核对：\n- 回答提到的 高三（2）班班级公约.docx")
    bash = [c for c in transport.sent if c.get("type") == "bash"]
    # check → write the facts file → check again; none of them enters the model's context.
    assert len(bash) == 3 and all(c["excludeFromContext"] is True for c in bash)
    assert "/workspace/.pico/self-check.txt" in bash[1]["command"]
    resume = [p for k, p in events if k == "run.resume"]
    assert len(resume) == 1 and resume[0]["reason"] == "self_check"
    assert resume[0]["text"].startswith("交付前自查：")


@pytest.mark.asyncio
async def test_self_check_round_resumes_when_relay_recovers(monkeypatch) -> None:
    run_id = "self-check-outage"
    elapsed = 0.0
    requests = []
    real_wait = asyncio.wait

    async def advance_outage_clock(tasks, *, timeout=None):
        nonlocal elapsed
        if timeout in upstream.RESUME_BACKOFF_S:
            elapsed += timeout
            timeout = 0
        return await real_wait(tasks, timeout=timeout)

    failed = _turn("")
    failed[2]["message"].update(stopReason="error", errorMessage="500 Database error")
    fixed = _turn(_CLAIM)
    fixed.insert(2, {"type": "tool_execution_start", "toolName": "write"})

    class RecoveringPi(FakeTransport):
        async def send(self, command):
            if command["type"] == "prompt":
                if requests and elapsed < 120:
                    upstream.note_upstream_error(run_id, 500, "Database error")
                    self.scripted_after_prompt = [failed]
                elif requests:
                    self.scripted_after_prompt = [fixed]
                requests.append(elapsed)
            await super().send(command)

    monkeypatch.setattr(asyncio, "wait", advance_outage_clock)
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", "3")
    transport = RecoveringPi(
        scripted=_turn(_CLAIM), bash_outputs=[_MISSING, "", _FIXED], assistant_text=""
    )

    result, events = await _run(monkeypatch, transport, run_id=run_id)

    assert result.status == "succeeded", result.error
    assert requests == [0, 0, 20, 80, 200]
    resumes = [p for k, p in events if k == "run.resume"]
    assert resumes[0]["reason"] == "self_check"
    assert [p["wait_seconds"] for p in resumes[1:]] == [20, 60, 120]
    assert upstream.run_state(run_id).spare == upstream.RUN_SPARE
    assert len([c for c in transport.sent if c["type"] == "bash"]) == 3
    assert any(
        k == "tool.result" and json.loads(p["result"]).get("artifact_id") == "a1"
        for k, p in events
    )
    assert not [k for k, _ in events if k == "run.error"]


@pytest.mark.asyncio
async def test_still_wrong_after_the_round_fails_on_the_fact(monkeypatch) -> None:
    transport = FakeTransport(
        scripted=_turn(_CLAIM),
        scripted_after_prompt=[_turn(_CLAIM)],
        bash_outputs=[_MISSING, "", _MISSING],
        assistant_text="",
    )
    result, _events = await _run(monkeypatch, transport)
    assert result.status == "failed"
    assert result.code == "delivery.self_check"
    assert "高三（2）班班级公约.docx 在 outputs 里没有" in (result.error or "")
    assert sum(1 for c in transport.sent if c.get("type") == "prompt") == 2


@pytest.mark.asyncio
async def test_check_that_cannot_run_never_blocks(monkeypatch) -> None:
    transport = FakeTransport(scripted=_turn(_CLAIM), bash_outputs=["python3: not found"], assistant_text="")
    result, events = await _run(monkeypatch, transport)
    assert result.status == "succeeded"
    assert not [k for k, _ in events if k == "run.resume"]
    assert sum(1 for c in transport.sent if c.get("type") == "prompt") == 1


def test_answer_claims_files_only_on_a_claim_or_a_named_file() -> None:
    """edu-core#5227: with nothing new in outputs/, only these two can draw a fact."""
    assert not answer_claims_files("高一共 12 个班，其中 701 班 48 人。")
    assert not answer_claims_files("")
    assert answer_claims_files(_CLAIM)
    assert answer_claims_files("见「成绩单.xlsx」")
    for answer in ("高一共 12 个班。", _CLAIM, "见「成绩单.xlsx」"):
        if not answer_claims_files(answer):
            assert self_check_facts(answer, _report(), had_files_before=False) == []


@pytest.mark.asyncio
async def test_data_answer_with_only_pico_hands_skips_the_box_check(monkeypatch) -> None:
    transport = FakeTransport(scripted=_turn("高一共 12 个班。"), bash_outputs=[_MISSING], assistant_text="")
    result, _events = await _run(monkeypatch, transport)
    assert result.status == "succeeded"
    assert not [c for c in transport.sent if c.get("type") == "bash"]


@pytest.mark.asyncio
async def test_box_tool_ran_still_checks_a_data_answer(monkeypatch) -> None:
    msg = {"role": "assistant", "content": [{"type": "text", "text": "高一共 12 个班。"}], "stopReason": "stop"}
    wrote = [
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "tool_execution_start", "toolName": "write", "toolCallId": "w1", "args": {}},
        {"type": "tool_execution_end", "toolName": "write", "toolCallId": "w1", "isError": False,
         "result": {"content": [{"type": "text", "text": "ok"}]}},
        {"type": "message_end", "message": msg},
        {"type": "turn_end", "toolResults": [], "message": msg},
        {"type": "agent_end", "willRetry": False, "messages": []},
    ]
    transport = FakeTransport(scripted=wrote, bash_outputs=[json.dumps({"files": [], "names": []})], assistant_text="")
    result, _events = await _run(monkeypatch, transport)
    assert result.status == "succeeded"
    assert len([c for c in transport.sent if c.get("type") == "bash"]) == 1


@pytest.mark.parametrize("text", [
    "参考了 3 份统计公报，生成 data.xlsx 和 summary.docx",
    "来源 3 份，已生成 `data.xlsx` 和 `summary.docx`。",
    "读取了 3 份文件，附上 2 份文件。",
    "本次未附上 3 份原始公报。",
    "没有附上三份原始材料。",
    "目前无法附上 3 份原始材料。",
    "本次不再附上 3 份原始材料。",
    "已生成三份原始材料的摘要。",
    "已生成 2 份不同的教案。",
    "已生成一份汇总。",
    "3 份统计公报的汇总已生成，另附说明",
    "已生成 3 份统计公报的汇总，见 data.xlsx 和 summary.docx",
    "附上三份公报的汇总，详见 data.xlsx 和 summary.docx。",
    "交了 3 份材料的汇总与说明。",
    "已生成 3 份统计公报的汇总供您明天的教研使用。",
    "附上三份公报的汇总供学校的教研使用。",
    "交了 3 份材料的汇总给明天的参会老师。",
    "已生成 3 份统计公报的汇总用于明天的教研。",
    "已生成 3 份统计公报的汇总用作明天的教研材料。",
    "附上 3 份原始公报后，我再核对。",
])
def test_source_copies_are_not_a_delivery_count(text):
    report = _report([
        {"name": "data.xlsx", "ext": ".xlsx", "cells": 2},
        {"name": "summary.docx", "ext": ".docx", "chars": 300},
    ])
    assert self_check_facts(text, report, had_files_before=False) == []


@pytest.mark.parametrize("text", [
    "已生成 3 份文档：a.docx、b.docx、c.docx",
    "本次共生成 3 份文档：a.docx、b.docx",
    "已生成 3 份不同的教案。",
    "3 份不同的教案已生成。",
    "已生成 3 份独立的文件，未附上 2 份材料。",
    "交了 3 份文件。", "附上三份表格。", "3 份文档已生成。",
    "3 份文档均已生成完毕",
    "3 份文档均已生成完成。",
    "3 份文档均已生成好了。",
    "已生成 3 份文档供您明天的教研使用。",
    "附上三份表格供学校的教研使用。",
    "交了 3 份文件给明天的参会老师。",
    "已生成 3 份文档用于明天的教研。",
    "已生成 3 份文档用作明天的教研材料。",
    "已生成 3 份文档后，我又核对了一遍。",
    "生成了 3 份文档后，我又核对了一遍。",
])
def test_real_delivery_copy_mismatch_still_fails(text):
    report = _report([{"name": n, "ext": ".docx", "chars": 300}
                      for n in ("a.docx", "b.docx")])
    assert self_check_facts(text, report, had_files_before=False) == [
        "这一轮有 2 个新文件，回答说 3 份。"
    ]


def test_source_count_does_not_become_postposed_delivery_claim():
    report = _report([
        {"name": "data.xlsx", "ext": ".xlsx", "cells": 2},
        {"name": "summary.docx", "ext": ".docx", "chars": 300},
    ])
    text = "参考了 3 份统计公报并已生成 data.xlsx 和 summary.docx"
    assert self_check_facts(text, report, had_files_before=False) == []


@pytest.mark.parametrize("text,count", [
    ("3 份统计公报已生成汇总，详见 a.docx 和 b.docx", False),
    ("3 份报表已生成摘要并附上，详见 a.docx 和 b.docx", False),
    ("已为您生成 3 份文档", True),
    ("已经根据您的要求生成 3 份文件", True),
    ("3 份文档已为您生成。", True),
    ("3 份文档已生成。", True),
])
def test_review_copy_count_binds_to_the_delivered_object(text, count):
    report = _report([{"name": n, "ext": ".docx", "chars": 300}
                      for n in ("a.docx", "b.docx")])
    assert bool(self_check_facts(text, report, had_files_before=False)) is count


@pytest.mark.parametrize("text,should_flag", [
    ("已生成 **3 份文档**", True),
    ("已生成 **3** 份文档", True),
    ("已生成 __3 份文档__", True),
    ("已生成 *3 份文档*", True),
    ("共 3 份文档已生成", True),
    ("共3份文档已生成。", True),
    ("本次共 3 份文档已生成完毕", True),
    ("共 3 份统计公报的汇总已生成", False),
    ("参考了 **3 份**统计公报，已生成 `a.docx` 和 `b.docx`。", False),
])
def test_review_r2_copy_count_strips_markdown_and_allows_leading_gong(text, should_flag):
    report = _report([{"name": n, "ext": ".docx", "chars": 300}
                      for n in ("a.docx", "b.docx")])
    facts = self_check_facts(text, report, had_files_before=False)
    if should_flag:
        assert facts == ["这一轮有 2 个新文件，回答说 3 份。"]
        assert answer_claims_files(text) is True
    else:
        assert facts == []


@pytest.mark.parametrize("text,should_flag", [
    ("如需按年级再生成 3 份分表，请告诉我。", False),
    ("暂未导出 3 份独立报告，已合并为以上 2 个文件。", False),
    ("如果还需要创建 3 份补充材料，随时告诉我。", False),
    ("后续可按班级交付 3 份明细表。", False),
    ("共生成 3 份文档：a.docx、b.docx", True),
    ("共计导出 3 份表格", True),
    ("生成了 3 份文档", True),
    ("本次共交付了 3 份材料", True),
])
def test_review_r3_bare_verb_without_completion_or_gong_is_not_copy_claim(text, should_flag):
    report = _report([{"name": n, "ext": ".docx", "chars": 300}
                      for n in ("a.docx", "b.docx")])
    facts = self_check_facts(text, report, had_files_before=False)
    if should_flag:
        assert facts == ["这一轮有 2 个新文件，回答说 3 份。"]
        assert answer_claims_files(text) is True
    else:
        assert facts == []


@pytest.mark.parametrize("text,expected", [
    ("已导出如下三份文件。", [3]),
    ("已为您生成，共计三份。", [3]),
    ("已生成 3 份教案，另附上 4 份说明。", [3, 4]),
    ("已生成 2 份教案，另附上 1 份说明。", []),
    ("未单独附上 4 份原件，另附上 3 份简报。", [3]),
    ("本次没有另外附上三份原始公报。", []),
    ("未改动原件并已生成 3 份副本。", [3]),
    ("3 份独立的汇总表均已生成。", [3]),
    ("3 份统计公报的对比表已生成。", []),
    ("已生成 3 份不同的材料的对比表。", []),
    ("附上 3 份教案，是否需要我再做一版？", [3]),
    ("请确认是否需要生成 3 份教案？", []),
    ("已生成 3 份完整的教案", [3]),
    ("已生成 3 份不同版本的教案", [3]),
    ("三份详细的报告均已导出。", [3]),
    ("已生成 3 份原始材料的对比表。", []),
    ("已按您的要求在不改变原意的前提下生成 3 份教案", [3]),
    ("已在没有改动原稿的情况下导出三份文件。", [3]),
    ("已生成教案，共 3 份", [3]),
    ("已为您导出文件，合计三份。", [3]),
    ("未生成教案，共 3 份。", []),
    ("已生成共三份材料的汇总。", []),
    ("本次未按您的要求附上 3 份原件。", []),
    ("已生成两份文件，是否还需要我附上三份原件", []),
    ("已生成 3 份教案，是否还需要我附上 4 份原件？", [3]),
    ("已生成 2 份文件，是否还需要我附上 3 份原始公报？", []),
    ("要不要再附上三份原件？已生成四份文件。", [4]),
    ("已生成三份文件，需要我再附上四份原件吗？", [3]),
    ("本轮按您上次提出的要求已生成 3 份教案", [3]),
    ("根据您此前提供的材料已导出 3 份文件。", [3]),
    ("上次已提交的材料我已生成 3 份报告", [3]),
    ("已生成 3 份带答案的练习卷", [3]),
    ("已生成 3 份精简的教案", [3]),
    ("已生成 3 份全新的教案", [3]),
    ("已生成三份完整的汇总表。", [3]),
    ("三份含图表的报告已导出。", [3]),
    ("已生成 3 份成绩单的汇总表和分析报告", []),
    ("已导出三份试卷的答案。", []),
    ("三份讲义的封面已生成。", []),
    ("三份问卷的对比结果已生成。", []),
    ("已生成三份反馈的整理结果。", []),
    ("本次未能按您的要求附上 3 份原始公报", []),
    ("没能根据您给的格式附上三份原件，另附上四份简报。", [4]),
    ("已生成 2 份报告，共 3 份原始公报均未附上", []),
    ("已生成 2 份报告，共 3 份原始公报均未提供", []),
    ("已导出三份报告，合计四份原件没有单独交付。", [3]),
    ("已生成 2 份报告，您还需要我附上 3 份原始公报，以便核对吗？", []),
    ("已按您的需要生成三份报告，您还要我附上四份原件，以便核对吗？", [3]),
    ("附上三份报告，需要我再附上四份原件，方便比对吗？", [3]),
    ("已生成两份。如需附上三份公报，请告诉我。", []),
    ("请附上 3 份原始公报，我再核对。", []),
    ("麻烦您附上三份原件，我再核对", []),
    ("本次无需附上 3 份原始公报。", []),
    ("已生成 3 份教案，无须另附上 4 份原件。", [3]),
    ("请查收：附上 3 份教案。", [3]),
])
def test_review_copy_claims(text, expected):
    facts = self_check_facts(
        text, _report(), had_files_before=False, artifact_titles={"a.txt", "b.txt"},
    )
    assert facts == [f"这一轮有 2 个新文件，回答说 {n} 份。" for n in expected]
    if expected:
        assert answer_claims_files(text)


def test_turn_claim_may_cite_an_existing_input() -> None:
    # A file cited as the source of this turn's work is not this turn's output.
    report = _report([{"name": n, "ext": ".txt"} for n in ("d.txt", "e.txt")],
                     names=["旧版.txt", "d.txt", "e.txt"])
    text = "本轮已根据「旧版.txt」生成 2 份文件：「d.txt」「e.txt」。"
    assert self_check_facts(text, report, had_files_before=True) == []
    # Unmarked turn in the sidebar: the source is last turn's delivery.
    sidebar = _report([{"name": n, "ext": ".txt"} for n in ("d.txt", "e.txt")])
    unmarked = "已根据「旧版.txt」生成 2 份文件：「d.txt」「e.txt」。"
    assert self_check_facts(unmarked, sidebar, had_files_before=True, prior_titles={"旧版.txt"}) == []
    claimed = "本轮已生成「旧版.txt」和「d.txt」。"
    assert self_check_facts(claimed, report, had_files_before=True) == [
        "回答提到的 旧版.txt 在 outputs 里没有。"
    ]
    # A file this turn put in the chat ledger is not in outputs/.
    gateway = "本轮已根据 outputs/a.txt 生成 2 份文件：「d.txt」「e.txt」。"
    assert self_check_facts(gateway, report, had_files_before=True, artifact_titles={"a.txt"}) == [
        "回答提到的 a.txt 在 outputs 里没有。"
    ]
