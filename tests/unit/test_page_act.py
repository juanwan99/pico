"""edu-core#11560: receipt hands run on the open page and the model reads what really happened."""

from __future__ import annotations

import json

import pytest
from pico_orchestrator import page_mutations, page_results
from pico_orchestrator.page_mutations import NO_RESULT, PageMutationBook, normalize_affordances
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from pico_orchestrator.true_pi.runtime import run_true_pi_agent
from pico_orchestrator.workbench_progress import sidebar_progress_delta
from test_page_mutations import _P

ON_PAGE = {"writable": True, "direct": True, "receipt": True}
HANDS = [
    {"id": "size", "label": "改字号", "command": "page.tune", "params": {"op": "size"}, **ON_PAGE},
    {"id": "fill", "label": "填格子", "command": "ctl.fill", "params": {"object": "form"}, "required": ["cells"], **ON_PAGE},
    {"id": "check", "label": "检查", "command": "ctl.click", "params": {"object": "form", "action": "check"}, **ON_PAGE},
    {"id": "nav:go", "label": "去某页", "command": "shell.nav", "writable": True, "direct": True},
    {"id": "paper", "label": "换纸", "command": "page.tune", "writable": True},
]


def _book() -> PageMutationBook:
    return PageMutationBook(normalize_affordances(HANDS))


def _action(object_id="size", key="k1", command="page.tune", **more) -> dict:
    return {"command": command, "object": object_id, "summary": f"做 {key}", "idempotency_key": key, **more}


def _page(outcomes: dict | None, sent: list, **extra):
    """An open page: answers each streamed action, or stays silent (None)."""

    async def emit(kind: str, payload: dict) -> None:
        sent.append((kind, payload))
        if kind == "page.action" and outcomes is not None:
            rows = [
                {"idempotency_key": a["idempotency_key"], **dict(zip(("done", "text"), outcomes[a["object"]], strict=True))}
                for a in payload["actions"]
            ]
            assert page_results.answer("r1", payload["action_id"], {"results": rows, **extra})
            assert not page_results.answer("r1", payload["action_id"], {"results": rows})

    return emit


async def test_page_outcome_is_the_tool_result_and_leaves_the_final_envelope() -> None:
    book, sent = _book(), []
    out = await book.act(
        {"actions": [_action(params={"op": "size"}), _action("paper", "k2"), _action("nav:go", "k3", "shell.nav")]},
        run_id="r1",
        emit=_page({"size": (True, "3 行变 2 行")}, sent, image_png_base64="cG5n"),
    )
    assert [a["object"] for a in sent[0][1]["actions"]] == ["size"]
    assert out["results"] == [
        {"idempotency_key": "k1", "done": True, "text": "3 行变 2 行"},
        {"idempotency_key": "k2", "staged": True},
        {"idempotency_key": "k3", "staged": True, "direct": True},
    ]
    assert out["staged"] == out["count"] == 2 and out["image_png_base64"] == "cG5n"
    assert [a["object"] for a in book.proposal_call()["actions"]] == ["paper", "nav:go"]
    # 图只给模型看，不进流水
    assert sent[1][0] == "page.result" and sent[1][1]["image"] is True and "cG5n" not in json.dumps(sent[1])


async def test_failed_change_can_be_retried_but_a_done_one_is_not_repeated() -> None:
    book, sent = _book(), []
    args = {"actions": [_action(params={"delta": 1})]}
    failed = await book.act(args, run_id="r1", emit=_page({"size": (False, "没变")}, sent))
    assert failed["results"][0] == {"idempotency_key": "k1", "done": False, "text": "没变"}
    assert book.ran_text() == "没做成：做 k1（没变）。"
    assert (await book.act(args, run_id="r1", emit=_page({"size": (True, "")}, sent)))["results"][0]["done"]
    again = await book.act(args, run_id="r1", emit=_page(None, sent))
    assert again["staged"] == 0 and "不重复做" in again["results"][0]["reason"]
    assert book.ran_text() == "左边这页已办好：做 k1。"
    # 换了内容就是另一处改动，同一个键也照做；前一处没成的不会被后一处做成的盖掉
    await book.act({"actions": [_action(params={"delta": 9})]}, run_id="r1", emit=_page({"size": (False, "已是上限")}, sent))
    other = {"actions": [_action(params={"delta": 2})]}
    assert (await book.act(other, run_id="r1", emit=_page({"size": (True, "")}, sent)))["results"][0]["done"]
    assert book.ran_text() == "左边这页已办好：做 k1；做 k1。没做成：做 k1（已是上限）。"


async def test_silent_page_is_unknown_not_done(monkeypatch) -> None:
    monkeypatch.setattr(page_results, "RESULT_TIMEOUT_SEC", 0.01)
    book, sent = _book(), []
    single = {"affordance_id": "size", "params": {"op": "size", "delta": 1}}
    out = await book.act({"actions": [_action(params=single["params"])]}, run_id="r1", emit=_page(None, sent))
    assert out["results"] == [{"idempotency_key": "k1", "done": None, "text": NO_RESULT}]
    assert sent[1][1]["answered"] is False and not page_results._WAITING
    assert NO_RESULT in book.ran_text() and "已办好" not in book.ran_text() and book.proposal_call() is None
    for args in ({"actions": [_action(key="k2", params=single["params"])]}, single):
        assert "不重复做" in (await book.act(args, run_id="r1", emit=None))["results"][0]["reason"]


@pytest.mark.parametrize(
    ("args", "want"),
    [
        ({"affordance_id": "size", "params": {"op": "size", "delta": 1}, "label": "字大一号"},
         {"command": "page.tune", "object": "size", "summary": "字大一号", "params": {"op": "size", "delta": 1}}),
        ({"affordance_id": "fill", "params": {"object": "form", "cells": [{"row": "1", "field": "a", "value": 2}]}},
         {"command": "ctl.fill", "object": "form", "summary": "填格子", "cells": [{"row": "1", "field": "a", "value": 2}]}),
        ({"affordance_id": "check", "params": {"object": "form", "action": "check", "rows": ["1"]}},
         {"command": "ctl.click", "object": "form", "summary": "检查", "action": "check", "params": {"rows": ["1"]}}),
    ],
)
async def test_single_form_runs_on_the_page_too(args, want) -> None:
    book, sent = _book(), []
    done = {"size": (True, ""), "form": (True, "")}
    out = await book.act(args, run_id="r1", emit=_page(done, sent))
    action = dict(sent[0][1]["actions"][0])
    assert action.pop("idempotency_key") == out["results"][0]["idempotency_key"]
    assert action == want and out["results"][0]["done"] and not book.mutations


async def test_hands_without_receipt_and_refused_items_never_reach_the_page() -> None:
    for args in (
        {"affordance_id": "nav:go", "params": {"tab": "home"}},
        {"actions": [_action("paper")]},
        {"affordance_id": "fill", "params": {}},
    ):
        book, plain, sent = _book(), _book(), []
        out = await book.act(args, run_id="r1", emit=_page({}, sent))
        assert not sent
        if "actions" in args or args["affordance_id"] == "nav:go":
            assert out == plain.propose(args) and book.proposal_call() == plain.proposal_call()
        else:
            assert "cells" in out["results"][0]["reason"]


@pytest.mark.parametrize(("done", "line"), [([True], "左边这页办好了"), ([True, False], "左边这页有没办成的"), ([None], "左边这页有没办成的")])
def test_progress_line_follows_the_page(done, line) -> None:
    result = json.dumps({"staged": 0, "results": [{"idempotency_key": "k", "done": d} for d in done]})
    assert sidebar_progress_delta("tool.result", {"tool": "propose_page_mutation", "ok": True, "result": result}) == line


async def test_wordless_turn_still_says_what_the_page_did(monkeypatch) -> None:
    book = _book()
    book.ran.append(_action())
    monkeypatch.setattr(page_mutations, "PageMutationBook", lambda *_a, **_k: book)

    async def quiet(*_args) -> bool:
        return False

    result = await run_true_pi_agent(
        prompt="字大一号", principal=_P(), emit=quiet, is_cancelled=quiet, run_id="r1",
        caps=RunCaps(max_seconds=30, max_steps=8, page_affordances=book.affordances),
        transport=FakeTransport(scripted=[{"type": "agent_start"}, {"type": "agent_end", "messages": []}], assistant_text=""),
    )
    assert result.status == "succeeded" and result.final_text == "左边这页已办好：做 k1。"
