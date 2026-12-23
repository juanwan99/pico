"""#1979: 「存到初二数学组」 — files go to the field the teacher named, as drafts; each outcome is told."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import pytest
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.save_to_field import _make_save_to_field, match_field
from test_edu_auto_land import EDU_ID, FIELD, _events, _land, _seed, client  # noqa: F401

OTHER = FIELD.replace("a", "9")
NAMES = {FIELD: "八年级数学备课组", OTHER: "九年级数学备课组", "f-me": "个人工作台"}


@pytest.fixture()
def edu(client, monkeypatch):  # noqa: F811
    """edu's two mouths: the person's fields, and a land that keeps what it was sent (讲义 is a taken name)."""
    sent: list[dict] = []

    async def fields(*_a, **_k):
        return {"fields": [{"id": k, "name": v} for k, v in NAMES.items()]}

    async def land(*_a, body=None, **_k):
        sent.append(body)
        title = body["filename"].replace("讲义", "讲义（2）")
        return {"ok": True, "landed": True, "kind": body["kind"], "id": EDU_ID, "title": title}

    monkeypatch.setenv("PICO_EDU_BASE_URL", "https://edu.example/api")
    monkeypatch.setattr("pico_orchestrator.save_to_field.edu_request", fields)
    monkeypatch.setattr("app.edu_school._edu_call", land)
    return sent


def _save(run_id: str, field: str, filenames: list[str], *, make: tuple[str, ...] = (), convo: str = "c-land"):
    from app.artifact_store import LedgerArtifactStore
    from app.db import session_factory

    person = SimpleNamespace(school_id="school-a", membership_id="m-edu")
    store = LedgerArtifactStore(session_factory(), run_id=run_id, conversation_id=convo)

    async def _go():
        for name in make:
            await store.write(person, title=name, content=name.encode(), kind=name.rsplit(".", 1)[-1])
        return await _make_save_to_field(store)(person, {"field": field, "filenames": filenames})

    return asyncio.run(_go())


def test_every_kind_is_saved_once_with_a_link(edu) -> None:
    _, run_id = _seed(bound=False)
    made = ("教案.docx", "名单.xlsx", "课件.pptx", "讲义.pdf", "照片.jpg", "图.png")
    out = _save(run_id, "八年级数学", [*made, "通知.html"], make=made)
    kept = [*made[:3], "讲义（2）.pdf", *made[4:], "通知.html"]
    assert [row["file"] for row in out["saved"]] == kept and out["not_saved"] == []
    assert out["saved"][0]["link"] == f"https://edu.example/app?tab=fields&id={FIELD}&mode=work&material={EDU_ID}"
    assert out["saved"][-1]["link"].endswith(f"&display_page={EDU_ID}")
    assert [base64.b64decode(b["content_b64"]).decode() for b in edu[:-1]] == list(made)
    assert all(b["field_id"] == FIELD == out["field"]["id"] and "item_id" not in b for b in edu)
    _save(run_id, FIELD, ["通知.html"])  # asked again, then the run ends: nothing goes twice
    _land(run_id)
    assert len(edu) == 7


@pytest.mark.parametrize(("bound", "stopped"), [(False, False), (True, False), (False, True)])
def test_this_run_ends_as_it_began_and_the_named_field_serves_the_next(edu, bound, stopped) -> None:
    run_id = _seed(bound=bound)[1]
    _save(run_id, "九年级数学", ["教案.docx"], make=("教案.docx", "课件.pptx"))
    if not stopped:  # a stopped or overtaken run never gets to its end
        _land(run_id)
    rest = [(FIELD, "通知.html"), (FIELD, "课件.pptx")] if bound else []
    assert [(b["field_id"], b["filename"]) for b in edu] == [(OTHER, "教案.docx"), *rest]
    _land(_seed(bound=False)[1])  # the next turn's page goes there unasked
    assert (edu[-1]["field_id"], edu[-1]["filename"]) == (OTHER, "通知.html")


def test_a_file_still_in_the_box_is_saved(edu, monkeypatch) -> None:
    from pico_orchestrator.true_pi import runner

    async def fetch(_key, path):
        return f"box:{path}".encode()

    monkeypatch.setattr(runner, "proxy_entry", lambda _run: SimpleNamespace(workspace_key="box"))
    monkeypatch.setattr(runner, "fetch_output", fetch)
    out = _save(_seed(bound=False)[1], FIELD, ["/workspace/outputs/课件.pptx"])
    assert [row["file"] for row in out["saved"]] == ["课件.pptx"]
    assert base64.b64decode(edu[0]["content_b64"]).decode() == "box:outputs/课件.pptx"


@pytest.mark.parametrize(
    ("said", "files", "code", "told"),
    [
        ("数学备课组", ["通知.html"], "field.ambiguous", "九年级数学备课组"),
        ("初二数学组", ["通知.html"], "field.not_found", "个人工作台"),
        (FIELD, [], "tool.invalid_arguments", "通知.html"),
        (FIELD, ["没做过.docx"], "edu.not_saved", "没找到这份"),
    ],
)
def test_unclear_asks_save_nothing_and_list_what_there_is(edu, said, files, code, told) -> None:
    run_id = _seed(bound=False)[1]
    with pytest.raises(ToolError) as err:
        _save(run_id, said, files)
    assert err.value.code == code and told in err.value.message
    assert edu == [] and _events(run_id) == []
    with pytest.raises(ToolError, match="还没有做好的文件"):
        _save(_seed(bound=False, convo="c-other")[1], FIELD, [], convo="c-empty")


def test_full_name_wins_over_names_containing_it() -> None:
    assert match_field([{"id": "1", "name": "八年级数学组"}, {"id": "2", "name": "数学组"}], "数学组")["id"] == "2"


def test_the_twenty_first_file_is_named_not_dropped(edu) -> None:
    made = tuple(f"第{i}份.docx" for i in range(21))
    out = _save(_seed(bound=False)[1], FIELD, list(made), make=made)
    assert len(out["saved"]) == 20 and [row["file"] for row in out["not_saved"]] == ["第20份.docx"]


def test_no_write_right_is_said_and_the_field_is_not_kept(edu, monkeypatch) -> None:
    async def refuse(*_a, **_k):
        return {"ok": False, "landed": False, "error": "这个部门没有写权", "configured": True}

    monkeypatch.setattr("app.edu_school._edu_call", refuse)
    _, run_id = _seed(bound=False)
    with pytest.raises(ToolError, match="这个部门没有写权.*我的文件"):
        _save(run_id, FIELD, ["通知.html"])
    _land(run_id)
    assert [t for t, _ in _events(run_id)] == ["artifact.land_failed", "artifact.land_skipped"]
