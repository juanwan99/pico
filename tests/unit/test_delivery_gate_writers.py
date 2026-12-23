"""#1334: a turn given no tools makes no file claim — edu server text calls were failed by mistake."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

# Live shape (10-07 枫溪 AI 评分细则, 10-17 #3219 阅卷): text answer, no tools, says 已生成.
RUBRIC = "评分细则已生成如下：\n1. 化学式全对得 2 分；\n2. 配平错扣 1 分。"
REDELIVER = "已重新生成评分细则：第 3 空同义表达给分。"


async def _gate(tmp_path, monkeypatch, *, writers: bool | None, text: str):
    from app import db as db_mod
    from app.db import EventRow, RunRow, TaskRow, new_id
    from app.delivery_gate import apply_delivery_gate, mark_turn_writers
    from app.settings import get_settings
    from sqlalchemy import select

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'gate.db'}")
    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._Session = None
    await db_mod.init_db()
    factory = db_mod.session_factory()
    task_id, run_id = new_id(), new_id()
    async with factory() as session:
        session.add(TaskRow(id=task_id, school_id="school-a", membership_id="m-1334", title="细则"))
        session.add(RunRow(id=run_id, task_id=task_id, status="succeeded", prompt="细则", model="pico-fast"))
        await session.commit()
    if writers is not None:
        mark_turn_writers(writers)
    async with factory() as session:
        run = await session.get(RunRow, run_id)
        await apply_delivery_gate(session, run, final_text=text, user_prompt="细则")
        await session.commit()
    async with factory() as session:
        run = await session.get(RunRow, run_id)
        rows = (await session.execute(
            select(EventRow.payload_json).where(
                EventRow.run_id == run_id, EventRow.type == "delivery.summary"
            )
        )).scalars().all()
        return run, json.loads(rows[0])


@pytest.mark.asyncio
async def test_no_tools_turn_saying_generated_is_not_failed(tmp_path, monkeypatch) -> None:
    run, summary = await _gate(tmp_path, monkeypatch, writers=False, text=RUBRIC)
    assert run.status == "succeeded"
    assert summary["writers_visible"] is False


@pytest.mark.asyncio
async def test_no_tools_turn_saying_regenerated_is_not_failed(tmp_path, monkeypatch) -> None:
    run, _ = await _gate(tmp_path, monkeypatch, writers=False, text=REDELIVER)
    assert run.status == "succeeded"


@pytest.mark.asyncio
async def test_turn_with_tools_still_fails_an_empty_claim(tmp_path, monkeypatch) -> None:
    run, summary = await _gate(tmp_path, monkeypatch, writers=True, text=RUBRIC)
    assert run.status == "failed"
    assert summary["writers_visible"] is True


@pytest.mark.asyncio
async def test_unmarked_turn_keeps_the_old_judgement(tmp_path, monkeypatch) -> None:
    run, summary = await _gate(tmp_path, monkeypatch, writers=None, text=RUBRIC)
    assert run.status == "failed"
    assert summary["writers_visible"] is None


def test_turn_has_tools_rule() -> None:
    from app.openai_compat import _turn_has_tools

    # Direct chat never has tools, whatever the request lists.
    assert not _turn_has_tools(use_direct=True, skill_snapshot=None, request_tools=None)
    # edu server sends tools: [] → Pi turn with nothing visible.
    assert not _turn_has_tools(use_direct=False, skill_snapshot=None, request_tools=[])
    # No list = CORE, which has writer tools.
    assert _turn_has_tools(use_direct=False, skill_snapshot=None, request_tools=None)
    # #1334 ②: judged by writer tools — search only cannot land a file …
    assert not _turn_has_tools(use_direct=False, skill_snapshot=None, request_tools=["web_search"])
    assert _turn_has_tools(
        use_direct=False, skill_snapshot=None, request_tools=["web_search", "sandbox_office_lib"]
    )


def test_box_turn_can_write_with_any_tool(monkeypatch) -> None:
    from app.delivery_gate import turn_writers

    monkeypatch.delenv("PICO_RUNNER_URL", raising=False)
    assert not turn_writers(["web_search"], membership_id="m-1")
    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner:8790")
    # … unless the turn runs in the box, which has Pi's own write / bash.
    assert turn_writers(["web_search"], membership_id="m-1")
    # Toolless stays no even in the box: edu 细则 / JSON calls (#1335's 19 misfires).
    assert not turn_writers([], membership_id="m-1")


@pytest.fixture
async def named_gate():
    from app.db import Base
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _named_gate(factory, *, prompt, delivered=(), existing=(), saved=(), workspace=(), status="succeeded", later_workspace=None, writers=True):
    import base64
    import io

    import docx
    import openpyxl
    from app.db import ArtifactRow, EventRow, RunRow, TaskRow, append_event
    from app.delivery_gate import apply_delivery_gate, mark_turn_writers
    from pico_orchestrator.delivery_policy import delivery_input_titles, named_outputs
    from sqlalchemy import select

    async with factory() as session:
        session.add(TaskRow(id="current-task", school_id="s", membership_id="m",
                            conversation_id="chat"))
        run = RunRow(id="current", task_id="current-task", status=status)
        session.add(run)
        for i, item in enumerate(existing):
            name, member, chat, uploaded = item
            task = TaskRow(id=f"prior-task-{i}", school_id="s", membership_id=member,
                           conversation_id=chat, title="edu-read · upload" if uploaded else "old")
            session.add(task)
            if not uploaded:
                session.add(RunRow(id=f"prior-{i}", task_id=task.id, status="succeeded"))
            session.add(ArtifactRow(task_id=task.id, run_id=None if uploaded else f"prior-{i}",
                                    title=name, kind="file", inline="data", byte_size=4,
                                    origin="upload" if uploaded else "pico"))
        for i, (name, member, chat) in enumerate(saved):
            session.add(TaskRow(id=f"saved-task-{i}", school_id="s", membership_id=member, conversation_id=chat))
            session.add(RunRow(id=f"saved-{i}", task_id=f"saved-task-{i}", status="succeeded"))
            await session.flush()
            await append_event(session, f"saved-{i}", "artifact.landed", {"saved_as": name}, commit=False)
        for name in delivered:
            stream = io.BytesIO()
            if name.endswith(".docx"):
                document = docx.Document()
                document.add_paragraph("这是一份有完整正文的测试报告。" * 30)
                document.save(stream)
            elif name.endswith(".xlsx"):
                book = openpyxl.Workbook()
                book.active.append(["成绩", 90])
                book.save(stream)
            else:
                stream.write(b"<html><body>report</body></html>")
            session.add(ArtifactRow(task_id="current-task", run_id="current", title=name,
                                    kind=name.rsplit(".", 1)[-1], byte_size=len(stream.getvalue()),
                                    inline=base64.b64encode(stream.getvalue()).decode(),
                                    content_encoding="base64"))
        await session.flush()
        # Model event as recorded by runtime before Pi starts; the API consumes it.
        inputs = await delivery_input_titles(session, run)
        required = named_outputs(prompt, inputs | set(workspace)) if writers else []
        await append_event(session, "current", "run.model", {
            "workspace_files_before": list(workspace), "required_outputs": required,
        }, commit=False)
        if later_workspace is not None:
            await append_event(session, "current", "run.model",
                               {"workspace_files_before": list(later_workspace)}, commit=False)
        mark_turn_writers(writers)
        await apply_delivery_gate(session, run, final_text="开始之前请确认：用哪个模板？",
                                  user_prompt=prompt)
        await session.flush()
        summary = (await session.execute(select(EventRow).where(
            EventRow.run_id == "current", EventRow.type == "delivery.summary"
        ))).scalar_one_or_none()
        return run, summary.payload if summary else None


@pytest.mark.parametrize("names", [("data.xlsx", "summary.docx"), ("brief.html",)])
@pytest.mark.parametrize("delivered_all", [True, False])
async def test_named_gate_requires_actual_current_files(named_gate, names, delivered_all):
    run, summary = await _named_gate(
        named_gate, prompt="交 " + "、".join(names),
        delivered=names if delivered_all else ("unrelated.html",),
    )
    assert summary["min_required"] == len(names)
    assert summary["ok"] is delivered_all
    assert run.status == ("succeeded" if delivered_all else "failed")
    if not delivered_all:
        assert all(name in run.error for name in names)


@pytest.mark.parametrize("existing", [
    (("成绩.xlsx", "m", "chat", True),),
    (("成绩.xlsx", "m", "chat", False),),
])
async def test_gate_real_attachment_or_prior_artifact_is_input(named_gate, existing):
    run, summary = await _named_gate(
        named_gate, prompt="按 成绩.xlsx 做分析，交 report.docx", existing=existing,
        delivered=("report.docx",),
    )
    assert run.status == "succeeded" and summary["ok"]
    assert summary["min_required"] == 1


@pytest.mark.parametrize("member,chat", [("other", "chat"), ("m", "other-chat")])
async def test_other_person_or_conversation_cannot_hide_a_requirement(named_gate, member, chat):
    run, summary = await _named_gate(
        named_gate, prompt="交 report.docx", existing=(("report.docx", member, chat, False),),
    )
    assert run.status == "failed" and not summary["ok"]
    assert summary["min_required"] == 1


@pytest.mark.parametrize("saved,required", [
    ((("通知（2）.docx", "m", "chat"),), 0),
    ((("通知（2）.docx", "other", "chat"),), 1),
    ((("通知（2）.docx", "m", "other-chat"),), 1),
    ((), 1),
])
async def test_the_name_a_school_field_gave_the_file_is_an_input(named_gate, saved, required):
    """#2017: the teacher asks to change the numbered name they see in the field."""
    run, summary = await _named_gate(
        named_gate, prompt="把「通知（2）.docx」的时间改成周五", saved=saved,
        existing=(("通知.docx", "m", "chat", False),), delivered=("通知.docx",),
    )
    assert summary["min_required"] == required
    assert run.status == ("failed" if required else "succeeded")


async def test_gate_prior_file_does_not_replace_this_turn_new_requirement(named_gate):
    run, summary = await _named_gate(
        named_gate, prompt="参考 data.xlsx 写 summary.docx",
        existing=(("data.xlsx", "m", "chat", False),), delivered=("unrelated.html",),
    )
    assert run.status == "failed" and summary["min_required"] == 1
    assert "summary.docx" in run.error and "data.xlsx" not in run.error


async def test_gate_workspace_snapshot_inline_attachment_and_url(named_gate):
    run, summary = await _named_gate(
        named_gate,
        prompt=("参考 draft.md 与 成绩.xlsx，交 report.docx；看 https://example.test/index.html"
                "\n附件 成绩.xlsx\n姓名,成绩"),
        workspace=("draft.md",), delivered=("report.docx",),
    )
    assert run.status == "succeeded" and summary["min_required"] == 1 and summary["ok"]


async def test_gate_without_names_preserves_zero_minimum(named_gate):
    run, summary = await _named_gate(named_gate, prompt="请先说说思路")
    assert run.status == "succeeded" and summary["min_required"] == 0 and summary["ok"]


async def test_gate_formal_ask_still_running_is_not_a_finish(named_gate):
    run, summary = await _named_gate(named_gate, prompt="交 report.docx", status="running")
    assert run.status == "running" and summary is None


async def test_gate_checks_names_beyond_the_summary_display_limit(named_gate):
    delivered = tuple(f"part-{i}.html" for i in range(41)) + ("report.html",)
    run, summary = await _named_gate(named_gate, prompt="交 report.html", delivered=delivered)
    assert run.status == "succeeded" and summary["min_required"] == 1 and summary["ok"]
    assert summary["artifact_count"] == 42


async def test_review_restart_uses_first_input_snapshot(named_gate):
    run, summary = await _named_gate(
        named_gate, prompt="交 data.xlsx 和 summary.docx", delivered=("data.xlsx",),
        workspace=(), later_workspace=("data.xlsx",),
    )
    assert run.status == "failed" and summary["min_required"] == 2 and not summary["ok"]


@pytest.mark.parametrize("writers", [False, True])
async def test_named_gate_only_requires_files_when_writers_visible(named_gate, writers):
    run, summary = await _named_gate(named_gate, prompt="成绩.xlsx", writers=writers)
    assert run.status == ("failed" if writers else "succeeded")
    assert summary["min_required"] == int(writers)
    assert summary["ok"] is not writers


async def test_review_stale_unbound_upload_does_not_hide_missing_output(named_gate):
    from datetime import UTC, datetime, timedelta

    from app.db import UPLOAD_TASK_PREFIX, ArtifactRow, TaskRow

    async with named_gate.begin() as session:
        session.add(TaskRow(id="old-upload", school_id="s", membership_id="m",
                            conversation_id=None, title=UPLOAD_TASK_PREFIX + "report.docx"))
        session.add(ArtifactRow(task_id="old-upload", run_id=None, title="report.docx",
                                origin="upload", kind="docx", inline="old", byte_size=3,
                                created_at=datetime.now(UTC) - timedelta(days=1)))
    run, summary = await _named_gate(named_gate, prompt="交 report.docx")
    assert run.status == "failed" and "report.docx" in run.error
    assert summary["min_required"] == 1 and not summary["ok"]


@pytest.mark.parametrize("delivered", [(), ("成绩汇总.xlsx",)])
async def test_review_mixed_filename_matches_full_input_and_output(named_gate, delivered):
    run, summary = await _named_gate(
        named_gate, prompt="把高三A班.xlsx整理一下交成绩汇总.xlsx",
        existing=(("高三A班.xlsx", "m", "chat", True),), delivered=delivered,
    )
    assert summary["min_required"] == 1
    assert run.status == ("succeeded" if delivered else "failed")
    if not delivered:
        assert "成绩汇总.xlsx" in run.error and "高三A班.xlsx" not in run.error


@pytest.mark.parametrize("delivered", [("a.txt",), ("a.txt", "b.txt")])
async def test_review_r2_gate_merges_steered_named_outputs(named_gate, delivered):
    from app.db import ArtifactRow, EventRow, RunRow, TaskRow, append_event
    from app.delivery_gate import apply_delivery_gate, mark_turn_writers
    from sqlalchemy import select

    async with named_gate.begin() as session:
        session.add(TaskRow(id="task", school_id="s", membership_id="m"))
        run = RunRow(id="run", task_id="task", status="succeeded")
        session.add(run)
        for title in delivered:
            session.add(ArtifactRow(
                task_id="task", run_id="run", title=title, kind="txt",
                inline="body", byte_size=4,
            ))
        await session.flush()
        await append_event(session, "run", "run.model", {
            "workspace_files_before": [], "writers_visible": True,
            "required_outputs": ["a.txt"],
        }, commit=False)
        await append_event(session, "run", "run.steer", {
            "text": "再交 b.txt", "required_outputs": ["b.txt"],
        }, commit=False)
        mark_turn_writers(True)
        await apply_delivery_gate(session, run, final_text="已完成", user_prompt="交 a.txt")
        summary = (await session.scalars(select(EventRow).where(
            EventRow.run_id == "run", EventRow.type == "delivery.summary",
        ))).one().payload
        assert summary["min_required"] == 2
        if len(delivered) == 2:
            assert run.status == "succeeded" and summary["ok"] is True
        else:
            assert run.status == "failed" and summary["ok"] is False
            assert "b.txt" in (run.error or "")


@pytest.mark.parametrize("approved", [False, True])
async def test_review_r2_gate_skips_named_outputs_when_plan_not_approved(named_gate, approved):
    from app.db import EventRow, RunRow, TaskRow, append_event
    from app.delivery_gate import apply_delivery_gate, mark_turn_writers
    from sqlalchemy import select

    async with named_gate.begin() as session:
        session.add(TaskRow(id="task", school_id="s", membership_id="m"))
        run = RunRow(id="run", task_id="task", status="succeeded")
        session.add(run)
        await session.flush()
        await append_event(session, "run", "run.model", {
            "workspace_files_before": [], "writers_visible": True,
            "required_outputs": ["brief.html"],
        }, commit=False)
        await append_event(session, "run", "run.plan", {
            "approved": approved, "answer": "确认执行" if approved else "先不执行",
        }, commit=False)
        mark_turn_writers(True)
        await apply_delivery_gate(
            session, run, final_text="计划已生成，先不执行。", user_prompt="先计划，再交 brief.html",
        )
        summary = (await session.scalars(select(EventRow).where(
            EventRow.run_id == "run", EventRow.type == "delivery.summary",
        ))).one().payload
        if approved:
            assert summary["min_required"] == 1 and summary["ok"] is False
            assert run.status == "failed" and "brief.html" in (run.error or "")
        else:
            assert summary["min_required"] == 0 and summary["ok"] is True
            assert run.status == "succeeded"
