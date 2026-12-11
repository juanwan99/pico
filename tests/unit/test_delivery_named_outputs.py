"""#1652: named deliverables are file facts, regardless of phrasing or tools."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pico_orchestrator import delivery_policy
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from pico_orchestrator.true_pi.self_check import self_check_facts
from test_true_pi_self_check import _not_cancelled, _Principal, _report, _turn


@pytest.mark.parametrize(
    "prompt,existing,want",
    [
        ("交 data.xlsx、summary.docx 和 data.xlsx", (), {"data.xlsx", "summary.docx"}),
        ("brief.html？", (), {"brief.html"}),
        ("按 成绩.xlsx 做分析，交 report.docx", ("成绩.xlsx",), {"report.docx"}),
        ("参考 data.xlsx 写 summary.docx", ("data.xlsx",), {"summary.docx"}),
        ("交 report.docx\n附件 成绩.xlsx\n姓名,成绩", (), {"report.docx"}),
        ("按 成绩.xlsx 分析，交 report.docx\n附件 成绩.xlsx\n姓名,成绩", (), {"report.docx"}),
        ("看 https://example.test/index.html，交 brief.html", (), {"brief.html"}),
        ("看 https://example.test/index.html?download=other.pdf", (), set()),
        ("普通聊天", (), set()),
        ("交 `meeting notes.docx` 与「汇总.xlsx」", (), {"meeting notes.docx", "汇总.xlsx"}),
        ("交 result.json 和 tool.py", (), {"result.json", "tool.py"}),
    ],
)
def test_named_outputs_are_names_minus_real_files(prompt, existing, want):
    assert set(delivery_policy.named_outputs(prompt, existing)) == want


@pytest.mark.parametrize("answer", ["", "开始之前想先确认：需要几页？用哪个模板？"])
def test_named_misses_survive_empty_or_clarifying_answer(answer):
    facts = self_check_facts(
        answer, _report(), had_files_before=False, asked="交 data.xlsx 和 summary.docx"
    )
    assert len(facts) == 1
    assert all(name in facts[0] for name in ("data.xlsx", "summary.docx"))
    assert "合理默认" in facts[0] and "假设" in facts[0]


def test_old_outputs_do_not_cover_a_different_new_named_output():
    facts = self_check_facts(
        "已完成", _report(names=["data.xlsx"]), had_files_before=True,
        asked="参考 data.xlsx 写 summary.docx",
    )
    assert len(facts) == 1 and "summary.docx" in facts[0] and "data.xlsx" not in facts[0]


@pytest.mark.parametrize("names", [("data.xlsx", "summary.docx"), ("brief.html",)])
@pytest.mark.parametrize("fixed", [True, False])
@pytest.mark.parametrize("tools", [None, []])
async def test_toolless_clarification_gets_exactly_one_correction(monkeypatch, names, fixed, tools):
    from pico_orchestrator.true_pi import runner

    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={}))
    monkeypatch.setattr(runner, "land_outputs", AsyncMock(return_value=[]))
    ask = "开始之前想先确认两点：需要几页？用哪个模板？"
    rows = [
        {"name": n, "ext": "." + n.rsplit(".", 1)[1], "chars": 300, "cells": 2}
        for n in names
    ]
    corrected = _turn("已生成 " + "、".join(names)) if fixed else _turn(ask)
    if fixed:
        corrected.insert(2, {"type": "tool_execution_start", "toolName": "write"})
    transport = FakeTransport(
        scripted=_turn(ask), scripted_after_prompt=[corrected], assistant_text="",
        bash_outputs=[json.dumps(_report()), json.dumps(_report()), "",
                      json.dumps(_report(rows if fixed else []))],
    )
    transport.runner = SimpleNamespace(key="named-workspace")
    events = []

    async def emit(kind, payload):
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="交 " + "、".join(names), principal=_Principal(), emit=emit,
        is_cancelled=_not_cancelled, transport=transport,
        caps=RunCaps(min_artifacts=0, max_seconds=5, allowed_tools=tools),
    )
    assert result.status == ("succeeded" if fixed else "failed")
    resumes = [p for k, p in events if k == "run.resume"]
    assert len(resumes) == 1 and resumes[0]["reason"] == "self_check"
    assert all(n in resumes[0]["facts"][0] for n in names)
    assert len([c for c in transport.sent if c["type"] == "prompt"]) == 2
    if not fixed:
        assert result.code == "delivery.self_check"
        assert all(n in result.error for n in names)


@pytest.mark.parametrize("failure", ["unreadable", "timeout"])
async def test_named_output_workspace_read_failure_is_not_success(monkeypatch, failure):
    from pico_orchestrator.true_pi import runner

    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={}))
    monkeypatch.setattr(runner, "land_outputs", AsyncMock(return_value=[]))
    transport = FakeTransport(scripted=_turn("开始之前请确认：用哪个模板？"),
                              bash_outputs=["python3: not found"], assistant_text="")
    transport.runner = SimpleNamespace(key="named-workspace")
    if failure == "timeout":
        transport.wait_response = AsyncMock(side_effect=TimeoutError("workspace unavailable"))
    result = await run_true_pi_agent(
        prompt="交 brief.html", principal=_Principal(), emit=AsyncMock(),
        is_cancelled=_not_cancelled, transport=transport, caps=RunCaps(max_seconds=5),
    )
    assert result.status == "failed"


@pytest.mark.parametrize("text,failed", [
    ("参考了 3 份统计公报，生成 data.xlsx 和 summary.docx", False),
    ("已生成 3 份文档：a.docx、b.docx、c.docx", True),
    ("已生成一份汇总。", False),
])
async def test_runtime_copy_claims_preserve_success_or_one_failed_correction(monkeypatch, text, failed):
    from pico_orchestrator.true_pi import runner

    names = ("a.docx", "b.docx") if failed else ("data.xlsx", "summary.docx")
    if text == "已生成一份汇总。":
        names = ("summary.docx",)
    report = _report([{"name": n, "ext": "." + n.rsplit(".", 1)[1], "chars": 300,
                       "cells": 2} for n in names])
    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={}))
    monkeypatch.setattr(runner, "land_outputs", AsyncMock(return_value=[]))
    turn = _turn(text)
    turn.insert(2, {"type": "tool_execution_start", "toolName": "write"})
    transport = FakeTransport(scripted=turn, scripted_after_prompt=[turn], assistant_text="",
                              bash_outputs=[json.dumps(report), "", json.dumps(report)])
    transport.runner = SimpleNamespace(key="copy-count-workspace")
    events = []

    async def emit(kind, payload):
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="完成报告", principal=_Principal(), emit=emit, is_cancelled=_not_cancelled,
        transport=transport, caps=RunCaps(max_seconds=5),
    )
    assert result.status == ("failed" if failed else "succeeded")
    assert len([p for k, p in events if k == "run.resume"]) == int(failed)
    if failed:
        assert "这一轮有 2 个新文件，回答说 3 份" in result.error


async def test_runtime_uses_real_workspace_and_prior_ledger_inputs(monkeypatch):
    from pico_orchestrator.true_pi import runner

    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={
        "outputs/data.xlsx": {"sha256": "old"}
    }))
    monkeypatch.setattr(runner, "land_outputs", AsyncMock(return_value=[]))
    before = {**_report(names=["data.xlsx"]), "others": ["成绩.xlsx", "notes.md"]}
    after = {**_report([{"name": "summary.docx", "ext": ".docx", "chars": 300}],
                      names=["data.xlsx", "summary.docx"]), "others": before["others"]}
    turn = _turn("已生成 `summary.docx`。")
    turn.insert(2, {"type": "tool_execution_start", "toolName": "write"})
    transport = FakeTransport(scripted=turn, assistant_text="",
                              bash_outputs=[json.dumps(before), json.dumps(after)])
    transport.runner = SimpleNamespace(key="input-workspace")
    store = SimpleNamespace(
        read=AsyncMock(side_effect=lambda _p, *, title, artifact_id: (
            {"title": title} if title == "ledger.csv" else None
        )),
        list_run_titles=AsyncMock(return_value={}),
    )
    events = []

    async def emit(kind, payload):
        events.append((kind, payload))

    result = await run_true_pi_agent(
        prompt="按 成绩.xlsx 和 notes.md、data.xlsx、ledger.csv 写 summary.docx",
        principal=_Principal(), emit=emit, is_cancelled=_not_cancelled,
        transport=transport, artifact_store=store, run_id="input-check",
        caps=RunCaps(max_seconds=5),
    )
    assert result.status == "succeeded"
    assert not [p for k, p in events if k == "run.resume"]
    model = next(p for k, p in events if k == "run.model")
    assert set(model["workspace_files_before"]) == {"data.xlsx", "成绩.xlsx", "notes.md"}


async def test_named_ledger_lookup_failure_propagates(monkeypatch):
    from pico_orchestrator.true_pi import runner

    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={}))
    monkeypatch.setattr(runner, "land_outputs", AsyncMock(return_value=[]))
    transport = FakeTransport(scripted=_turn("已完成"), bash_outputs=[json.dumps(_report())])
    transport.runner = SimpleNamespace(key="input-workspace")
    store = SimpleNamespace(read=AsyncMock(side_effect=OSError("ledger unavailable")))
    result = await run_true_pi_agent(
        prompt="交 brief.html", principal=_Principal(), emit=AsyncMock(),
        is_cancelled=_not_cancelled, transport=transport, artifact_store=store,
        caps=RunCaps(max_seconds=5),
    )
    assert result.status == "failed"


@pytest.mark.parametrize("names", [("data.xlsx", "summary.docx"), ("brief.html",)])
async def test_real_files_land_in_ledger_and_pass_api_summary(monkeypatch, tmp_path, names):
    import asyncio
    import base64
    import subprocess
    import sys

    import docx
    import openpyxl
    from app.artifact_store import LedgerArtifactStore
    from app.db import Base, EventRow, RunRow, TaskRow, append_event
    from app.delivery_gate import apply_delivery_gate, mark_turn_writers
    from pico_orchestrator.true_pi import runner
    from pico_orchestrator.true_pi.self_check import _BOX_SCRIPT
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    out = tmp_path / "outputs"
    out.mkdir()
    ask = "开始之前请确认：用哪个模板？"
    corrected = _turn("已生成 " + "、".join(names))
    corrected.insert(2, {"type": "tool_execution_start", "toolName": "write"})

    class FilePi(FakeTransport):
        async def send(self, command):
            if command["type"] == "prompt" and any(c["type"] == "prompt" for c in self.sent):
                for name in names:
                    if name.endswith(".docx"):
                        document = docx.Document()
                        document.add_paragraph("采用合理默认格式，完整说明统计结果。" * 30)
                        document.save(out / name)
                    elif name.endswith(".xlsx"):
                        book = openpyxl.Workbook()
                        book.active.append(["人数", 10])
                        book.save(out / name)
                    else:
                        (out / name).write_text("<html><body>完整简报</body></html>")
            if command["type"] == "bash" and "python3 -" in command["command"]:
                report = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-", base64.b64encode(b"{}").decode(), str(tmp_path)],
                    input=_BOX_SCRIPT, text=True, capture_output=True, check=True,
                )
                self.bash_outputs.insert(0, report.stdout)
            await super().send(command)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory.begin() as session:
            session.add(TaskRow(id="task", school_id="school-a", membership_id="member-a"))
            session.add(RunRow(id="run", task_id="task", status="running"))
        store = LedgerArtifactStore(factory, run_id="run")

        async def land(**kwargs):
            return [("workspace_output", await store.write(
                _Principal(), title=name, content=(out / name).read_bytes(),
                kind=name.rsplit(".", 1)[1],
            )) for name in names]

        async def emit(kind, payload):
            async with factory.begin() as session:
                await append_event(session, "run", kind, payload, commit=False)

        monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={}))
        monkeypatch.setattr(runner, "land_outputs", land)
        transport = FilePi(scripted=_turn(ask), scripted_after_prompt=[corrected], assistant_text="")
        transport.runner = SimpleNamespace(key="real-file-workspace")
        prompt = "交 " + "、".join(names)
        result = await run_true_pi_agent(
            prompt=prompt, principal=_Principal(), emit=emit, is_cancelled=_not_cancelled,
            transport=transport, artifact_store=store, run_id="run", caps=RunCaps(max_seconds=5),
        )
        assert result.status == "succeeded", result.error
        assert set(await store.list_run_titles(_Principal(), run_id="run")) == set(names)
        async with factory.begin() as session:
            run = await session.get(RunRow, "run")
            run.status = result.status
            mark_turn_writers(True)
            await apply_delivery_gate(session, run, final_text=result.final_text, user_prompt=prompt)
            summary = (await session.execute(select(EventRow).where(
                EventRow.run_id == "run", EventRow.type == "delivery.summary"
            ))).scalar_one().payload
            assert run.status == "succeeded" and summary["ok"]
            assert summary["min_required"] == len(names) == summary["artifact_count"]
    finally:
        await engine.dispose()
