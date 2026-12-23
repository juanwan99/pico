"""edu-core#11560: the turn waits for what the teacher's open page really did."""

from __future__ import annotations

import asyncio

import pytest
from app import db as db_mod
from app import openai_compat
from app.auth import issue_test_token
from pico_orchestrator import page_results, runtime
from pico_orchestrator.run_types import RunResult
from sqlalchemy import select
from test_compat_stream_error import _sse_payloads
from test_compat_stream_error import client as _client

client = _client
ACTIONS = [{"command": "page.tune", "object": "size", "summary": "字大一号", "idempotency_key": "k1"}]
ROW = {"idempotency_key": "k1", "done": True, "text": "3 行变 2 行"}
SCREEN = {**ROW, "text": "翻到第 2 屏\n" + "行" * 15_000}


async def test_receipt_comes_back_and_the_picture_stays_out_of_the_ledger() -> None:
    sent = []

    async def emit(kind, payload):
        sent.append((kind, payload))
        if kind == "page.action":
            receipt = {"results": [ROW], "image_png_base64": "cG5n"}
            assert not page_results.answer("other-run", payload["action_id"], receipt)
            assert page_results.answer("r1", payload["action_id"], receipt)
            assert not page_results.answer("r1", payload["action_id"], receipt)

    receipt = await page_results.run_on_page("r1", ACTIONS, emit)
    assert receipt["results"] == [ROW] and receipt["image_png_base64"] == "cG5n"
    action_id = sent[0][1]["action_id"]
    assert sent == [
        ("page.action", {"action_id": action_id, "actions": ACTIONS}),
        ("page.result", {"action_id": action_id, "answered": True, "results": [ROW], "image": True}),
    ]


async def test_silent_page_ends_the_wait_with_no_receipt(monkeypatch) -> None:
    monkeypatch.setattr(page_results, "RESULT_TIMEOUT_SEC", 0.01)
    sent = []

    async def emit(kind, payload):
        sent.append(payload)

    assert await page_results.run_on_page("r1", ACTIONS, emit) == {}
    assert sent[1]["answered"] is False and not page_results._WAITING
    assert not page_results.answer("r1", sent[0]["action_id"], {"results": [ROW]})


async def test_stopping_the_turn_drops_the_wait() -> None:
    async def emit(*_args):
        return None

    task = asyncio.create_task(page_results.run_on_page("r1", ACTIONS, emit))
    await asyncio.sleep(0.01)
    assert len(page_results._WAITING) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not page_results._WAITING


async def test_stream_hands_the_action_out_and_only_its_owner_can_answer(client, monkeypatch) -> None:
    codes = []

    async def turn(*, run_id, emit, **_kwargs):
        async def page(kind, payload):
            await emit(kind, payload)
            if kind != "page.action":
                return
            url = f"/v1/runs/{run_id}/page-result"
            body = {"action_id": payload["action_id"], "results": [SCREEN]}
            too_long = {**SCREEN, "text": "行" * 16_001}
            other = issue_test_token(school_id="school-a", membership_id="m-b")
            for sent, headers in (
                (body, {"Authorization": f"Bearer {other}"}),
                ({**body, "action_id": "gone"}, {}),
                ({**body, "results": [too_long]}, {}),
                (body, {}),
                (body, {}),
            ):
                codes.append((await client.post(url, json=sent, headers=headers)).status_code)

        receipt = await page_results.run_on_page(run_id, ACTIONS, page)
        return RunResult(status="succeeded", final_text=receipt["results"][0]["text"])

    monkeypatch.setattr(runtime, "run_agent_runtime", turn)
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "pico-fast",
            "stream": True,
            "messages": [
                {"role": "system", "content": openai_compat.EDU_SIDEBAR_MARK},
                {"role": "user", "content": "字大一号"},
            ],
        },
    )
    [handed] = [c["pico_page_action"] for c in _sse_payloads(response) if "pico_page_action" in c]
    async with db_mod.session_factory()() as session:
        run_id = await session.scalar(select(db_mod.RunRow.id))
        kinds = (await session.scalars(select(db_mod.EventRow.type))).all()
    assert handed["run_id"] == run_id and handed["actions"] == ACTIONS
    assert codes == [404, 409, 422, 200, 409]
    assert "".join(
        c["choices"][0]["delta"].get("content") or "" for c in _sse_payloads(response) if c.get("choices")
    ).count("行") == SCREEN["text"].count("行")
    assert {"page.action", "page.result"} <= set(kinds)
