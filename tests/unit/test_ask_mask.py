"""edu-core#11313: a password the AI typed into a page becomes *** in the stored ask."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from pico_orchestrator.delivery_policy import delivery_basis_of
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.usage_hook import bind_usage_context, reset_usage_context
from sqlalchemy import select
from test_finalize_delivery_semantics import _boot_db
from test_sandbox_ai_hands import P, _gw, hands_runtime, http_sidecar  # noqa: F401

PASSWORD = 'k7"Pw9'
ASK = f"登录 https://example.com/，账号 zhang，密码 {PASSWORD}，再把第 7 行填好"
CLEAN = "登录 https://example.com/，账号 zhang，密码 ***，再把第 7 行填好"
OWNER = P("school-a", "member-a", ["ai:run"])


@pytest.fixture
async def ledger(tmp_path, monkeypatch):
    """Turn 1 gave the password, turn 2 is running; two more turns are not this conversation."""
    from app import ask_mask
    from app.db import EventRow, RunRow, TaskRow
    from app.openai_compat import _finalize_run

    monkeypatch.setattr(ask_mask, "_typed", {})
    monkeypatch.setattr(ask_mask, "_chats", {})
    factory = await _boot_db(tmp_path, monkeypatch, "ask-mask.db")
    async with factory() as session:
        for key, member, conv, prompt in (
            ("one", "member-a", "conv", ASK),
            ("two", "member-a", "conv", "继续"),
            ("elsewhere", "member-a", "other", ASK),
            ("colleague", "member-b", "conv", ASK),
        ):
            session.add(
                TaskRow(
                    id=f"t-{key}", school_id="school-a", membership_id=member,
                    conversation_id=conv, title=prompt[:80], source="sidebar",
                )
            )
            basis = {"delivery_basis": {"teacher_prompt": prompt, "input_files": []}}
            session.add(
                RunRow(
                    id=f"r-{key}", task_id=f"t-{key}", status="running", prompt=prompt,
                    token_usage_json=json.dumps(basis, ensure_ascii=False),
                )
            )
        # The password sits across the title's 80th character.
        long_ask = "一" * 77 + PASSWORD
        session.add(
            TaskRow(
                id="t-long", school_id="school-a", membership_id="member-a",
                conversation_id="conv", title=long_ask[:80],
            )
        )
        session.add(RunRow(id="r-long", task_id="t-long", status="succeeded", prompt=long_ask))
        for seq, (kind, payload) in enumerate(
            (
                ("ui.prompt.end", {"answer": PASSWORD, "text": "已选"}),
                ("run.steer", {"text": ASK, "ask_event_id": PASSWORD}),
                ("message.delta", {"text": PASSWORD}),
            )
        ):
            session.add(
                EventRow(
                    run_id="r-one", seq=seq, type=kind,
                    payload_json=json.dumps(payload, ensure_ascii=False),
                )
            )
        await session.commit()

    monkeypatch.setattr("app.edu_auto_land.schedule_auto_land", lambda _: None)
    await _finalize_run("r-one", status="succeeded", final_text="已收到")

    async def stored():
        async with factory() as session:
            rows = await session.execute(select(RunRow, TaskRow).join(TaskRow))
            asks = {
                run.id: (run.prompt, task.title, (delivery_basis_of(run) or {}).get("teacher_prompt"))
                for run, task in rows.all()
            }
            events = {(e.run_id, e.type): e.payload for e in await session.scalars(select(EventRow))}
            return asks, events

    token = bind_usage_context(
        school_id="school-a", membership_id="member-a", run_id="r-two", conversation_id="conv"
    )
    yield SimpleNamespace(stored=stored, path=tmp_path / "ask-mask.db")
    reset_usage_context(token)


def _box(monkeypatch) -> list[set[str]]:
    """This run is in a box: what its runner is told to mask."""
    from pico_orchestrator.true_pi import runner

    told: list[set[str]] = []

    async def mask(values: set[str]) -> None:
        told.append(values)

    entry = runner.ProxyEntry(
        run_id="r-two", llm_token="", llm_upstream="", llm_key="", tool_url="", tool_token="", mask=mask
    )
    monkeypatch.setitem(runner._REGISTRY, "r-two", entry)
    return told


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["type", "form", "form-cut-halfway"])
async def test_typed_password_is_masked_in_the_stored_ask(http_sidecar, ledger, how, monkeypatch) -> None:  # noqa: F811
    from app import ask_mask
    from app.openai_compat import _finalize_run

    told = _box(monkeypatch)
    gw = _gw()
    await gw.invoke(OWNER, "sandbox_browser_open", {"url": "https://example.com/"})
    fields = [{"ref": "e1", "value": "zhang"}, {"ref": "e2", "value": PASSWORD}]
    if how == "type":
        await gw.invoke(OWNER, "sandbox_browser_type", {"ref": "e1", "text": "zhang"})
        result = await gw.invoke(OWNER, "sandbox_browser_type", {"ref": "e2", "text": PASSWORD})
        assert "password_refs" not in result
    elif how == "form":
        result = await gw.invoke(OWNER, "sandbox_browser_fill_form", {"fields": fields})
        assert "password_refs" not in result
    else:
        # The AI retries only the fields left, so this failure is the one chance to know.
        with pytest.raises(ToolError) as exc:
            await gw.invoke(
                OWNER, "sandbox_browser_fill_form",
                {"fields": [*fields, {"ref": "e999", "value": "x"}]},
            )
        assert exc.value.code == "sandbox.ref_stale"

    assert told == [{PASSWORD}]
    asks, events = await ledger.stored()
    assert asks["r-one"] == (CLEAN, CLEAN, CLEAN)
    assert asks["r-two"] == ("继续", "继续", "继续")
    assert asks["r-long"] == ("一" * 77 + "***", "一" * 77 + "***", None)
    assert asks["r-elsewhere"] == asks["r-colleague"] == (ASK, ASK, ASK)
    assert events["r-one", "ui.prompt.end"] == {"answer": "***", "text": "已选"}
    assert events["r-one", "run.steer"] == {"text": CLEAN, "ask_event_id": PASSWORD}
    assert events["r-one", "message.delta"] == {"text": PASSWORD}

    # The shown ask is written when the turn ends, from the live text.
    await _finalize_run("r-two", status="succeeded", final_text="登录好了", display_prompt=ASK)
    _, events = await ledger.stored()
    assert events["r-two", "message.final"] == {"text": "登录好了", "prompt": CLEAN}
    assert not ask_mask._typed


@pytest.mark.asyncio
async def test_other_boxes_leave_the_stored_ask_alone(http_sidecar, ledger, monkeypatch) -> None:  # noqa: F811
    told = _box(monkeypatch)
    gw = _gw()
    await gw.invoke(OWNER, "sandbox_browser_open", {"url": "https://example.com/"})
    before = await ledger.stored()
    await gw.invoke(
        OWNER, "sandbox_browser_fill_form",
        {"fields": [{"ref": "e1", "value": "zhang"}, {"ref": "e3", "value": "677294"}]},
    )
    await gw.invoke(OWNER, "sandbox_browser_type", {"ref": "e2", "text": ""})
    assert await ledger.stored() == before
    assert not any(told)


@pytest.mark.asyncio
async def test_both_troubles_are_logged_and_the_turn_goes_on(http_sidecar, ledger, monkeypatch, caplog) -> None:  # noqa: F811
    def broken():
        raise RuntimeError("ledger is busy")

    async def box_gone(run_id, values):
        await asyncio.sleep(0)  # fails after the ledger did
        told.append(values)
        raise RuntimeError("box is gone")

    told: list[set[str]] = []
    monkeypatch.setattr("app.ask_mask.session_factory", broken)
    monkeypatch.setattr("pico_orchestrator.true_pi.runner.mask_box_session", box_gone)
    gw = _gw()
    await gw.invoke(OWNER, "sandbox_browser_open", {"url": "https://example.com/"})
    result = await gw.invoke(OWNER, "sandbox_browser_type", {"ref": "e2", "text": PASSWORD})
    assert result["ok"] is True
    assert "mask ask failed run_id=r-two" in caplog.text
    assert "mask box session failed run_id=r-two" in caplog.text
    assert "ledger is busy" in caplog.text and "box is gone" in caplog.text
    assert PASSWORD not in caplog.text
    assert told == [{PASSWORD}]


@pytest.mark.asyncio
async def test_nobody_writes_between_the_read_and_the_mask(ledger, monkeypatch) -> None:
    from app import ask_mask

    real, tried = ask_mask.mask_values, []

    def with_a_neighbour(text, values):
        with (
            closing(sqlite3.connect(ledger.path, timeout=0)) as other,
            pytest.raises(sqlite3.OperationalError, match="locked"),
        ):
            other.execute("UPDATE runs SET token_usage_json = '{}' WHERE id = 'r-one'")
        tried.append(text)
        return real(text, values)

    monkeypatch.setattr(ask_mask, "mask_values", with_a_neighbour)
    await ask_mask.mask_ask("r-two", [PASSWORD])
    assert tried and (await ledger.stored())[0]["r-one"] == (CLEAN, CLEAN, CLEAN)


@pytest.mark.asyncio
async def test_a_reply_that_repeats_it_is_masked_in_a_mobile_run(ledger, monkeypatch) -> None:
    from app import ask_mask
    from app.run_service import run_to_end
    from pico_orchestrator.run_types import RunCaps, RunResult

    async def turn(**kw):
        await ask_mask.mask_ask("r-two", [PASSWORD])
        return RunResult(status="succeeded", final_text=f"用 {PASSWORD} 登录好了")

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", turn)
    await run_to_end(
        "r-two", OWNER, prompt="继续", caps=RunCaps(), task_id="t-two", conversation_id="conv", is_mobile=True
    )
    assert (await ledger.stored())[1]["r-two", "message.final"] == {"text": "用 *** 登录好了"}


@pytest.mark.asyncio
async def test_a_crash_after_typing_leaves_nothing_to_the_next_box(http_sidecar, ledger, monkeypatch) -> None:  # noqa: F811
    _, pages = http_sidecar
    gw = _gw()
    await gw.invoke(OWNER, "sandbox_browser_open", {"url": "https://example.com/"})

    async def broken():
        raise RuntimeError("page is gone")

    with monkeypatch.context() as patch:
        patch.setattr(pages[0], "snapshot", broken)
        with pytest.raises((RuntimeError, ToolError)):
            await gw.invoke(OWNER, "sandbox_browser_type", {"ref": "e2", "text": PASSWORD})
    assert pages[0].password_refs == []
