"""T-PICO-EDU-AGENT-PROVIDER (#1068): thin edu read-only query tools (catalog / run_pack withdrawn, #1813)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pico_orchestrator.capability_loading import CORE_VISIBLE_TOOLS
from pico_orchestrator.edu_agent_tools import (
    EDU_AGENT_TOOLS,
    MEMBERSHIP_QUERY,
    QUERY_LIST,
    QUERY_RUN,
    STEWARD_CORPUS,
    _mint_steward,
    query_list,
    query_run,
    register_edu_agent_tools,
    steward_public_corpus,
)
from pico_orchestrator.edu_sidebar import EDU_SIDEBAR_DEFAULT_TOOLS
from pico_orchestrator.gateway import AllowlistGateway, ToolError
from pico_orchestrator.page_mutations import PageMutationBook, register_propose_page_mutation
from pico_orchestrator.true_pi.config import ALLOWED_GATEWAY_TOOLS


def test_tools_on_gateway_and_the_sidebar_not_the_workbench():
    assert EDU_AGENT_TOOLS == (QUERY_LIST, QUERY_RUN)
    for name in EDU_AGENT_TOOLS:
        assert name in ALLOWED_GATEWAY_TOOLS
        assert name not in CORE_VISIBLE_TOOLS  # beside a school page only (#1342)
        assert name in EDU_SIDEBAR_DEFAULT_TOOLS
    gw = AllowlistGateway()
    register_edu_agent_tools(gw)
    assert set(EDU_AGENT_TOOLS) <= set(gw.tools)
    assert STEWARD_CORPUS not in ALLOWED_GATEWAY_TOOLS


def test_school_catalog_and_run_pack_withdrawn():
    """#1813: edu's agent runtime is gone; no catalog / run_pack tool anywhere."""
    gone = {"edu_catalog_find", "edu_catalog_describe", "edu_catalog_command", "edu_run_pack"}
    gw = AllowlistGateway()
    register_edu_agent_tools(gw)
    assert not gone & set(gw.tools)
    assert not gone & set(ALLOWED_GATEWAY_TOOLS)
    assert not gone & set(EDU_SIDEBAR_DEFAULT_TOOLS)
    assert not gone & set(CORE_VISIBLE_TOOLS)


@pytest.mark.asyncio
async def test_query_list_and_run_hit_membership_mouth():
    """edu-core #5147: list is edu's registry (live), run posts params as the teacher."""
    principal = SimpleNamespace(school_id="s1", membership_id="m1")
    with patch(
        "pico_orchestrator.edu_agent_tools.edu_request",
        new=AsyncMock(return_value={"queries": [{"id": "lookup.name"}]}),
    ) as req:
        await query_list(principal, {"anything": "ignored"})
        await query_run(principal, {"id": "lookup.name", "params": {"kind": "class", "q": "七年级(1)班"}})
        await query_run(principal, {"id": "timetable.week", "class_id": "c1"})
        await query_run(principal, {"id": "me.whoami"})
    calls = req.await_args_list
    assert [(c.args[1], c.args[2]) for c in calls] == [
        ("GET", MEMBERSHIP_QUERY),
        ("POST", f"{MEMBERSHIP_QUERY}/lookup.name"),
        ("POST", f"{MEMBERSHIP_QUERY}/timetable.week"),
        ("POST", f"{MEMBERSHIP_QUERY}/me.whoami"),
    ]
    assert calls[1].kwargs["body"] == {"kind": "class", "q": "七年级(1)班"}
    assert calls[2].kwargs["body"] == {"class_id": "c1"}  # flattened params still reach edu
    assert calls[3].kwargs["body"] == {}
    assert all("scopes" not in c.kwargs for c in calls)  # default ai:read only, never ai:delegate


@pytest.mark.asyncio
async def test_site_links_get_the_school_address(monkeypatch):
    """edu-core #11555: nav.find answers /?tab=... links; the teacher clicks them in the workbench."""
    monkeypatch.setenv("PICO_EDU_BASE_URL", "https://edu.example/api")
    principal = SimpleNamespace(school_id="s1", membership_id="m1")
    answer = {
        "pages": [{"page": "教研 / 成绩", "link": "/?tab=research&pane=scores&exam_id=e1", "carried": {"考试": "初二期中"}}],
        "near": [{"page": "消息", "link": "/?tab=messages"}],
        "roster": "/app?tab=members&staff=t1",
        "note": "页面地址形如 /?tab=…，正文里的不动",
        "count": 2,
        "none": None,
    }
    with patch("pico_orchestrator.edu_agent_tools.edu_request", new=AsyncMock(return_value=answer)):
        got = await query_run(principal, {"id": "nav.find", "params": {"q": "成绩"}})
    assert got["pages"][0]["link"] == "https://edu.example/?tab=research&pane=scores&exam_id=e1"
    assert got["near"][0]["link"] == "https://edu.example/?tab=messages"
    assert got["roster"] == "https://edu.example/app?tab=members&staff=t1"
    assert (got["pages"][0]["carried"], got["note"], got["count"], got["none"]) == (
        {"考试": "初二期中"},
        answer["note"],
        2,
        None,
    )


@pytest.mark.asyncio
async def test_query_run_bad_id_never_calls_edu():
    principal = SimpleNamespace(school_id="s1", membership_id="m1")
    with patch("pico_orchestrator.edu_agent_tools.edu_request", new=AsyncMock()) as req:
        for bad in ("", "scores", "../admin.x", "lookup.name/../x", "Lookup.Name"):
            with pytest.raises(ToolError) as ei:
                await query_run(principal, {"id": bad})
            assert ei.value.code == "tool.invalid_arguments"
        with pytest.raises(ToolError):
            await query_run(principal, {"id": "me.whoami", "params": ["x"]})
    assert req.await_count == 0


@pytest.mark.asyncio
async def test_query_errors_passed_through():
    principal = SimpleNamespace(school_id="s1", membership_id="m1")
    for code in ("not_found", "forbidden", "pico_query_missing", "edu.error"):

        async def boom(*_a, _code=code, **_k):
            raise ToolError(_code, "学校拒绝了这次调用")

        with (
            patch("pico_orchestrator.edu_agent_tools.edu_request", new=boom),
            pytest.raises(ToolError) as ei,
        ):
            await query_run(principal, {"id": "student.card", "params": {"student_id": "x"}})
        assert ei.value.code == code


@pytest.mark.asyncio
async def test_propose_rejects_catalog_id_without_page():
    """#1175: catalog command ids are not page hands (sidebar-session §3)."""
    gw = AllowlistGateway()
    register_propose_page_mutation(gw, None)
    spec = gw.tools["propose_page_mutation"]
    with pytest.raises(ToolError) as ei:
        await spec.handler(
            SimpleNamespace(school_id="s1", membership_id="m1"),
            {"affordance_id": "home.draft.grey", "params": {"title": "教研组计划"}},
        )
    assert ei.value.code == "page.no_affordances"


def test_propose_book_rejects_catalog_id():
    book = PageMutationBook(affordances=[], page_title="x")
    with pytest.raises(ToolError) as ei:
        book.propose({"affordance_id": "home.draft.grey", "params": {}})
    assert ei.value.code == "page.affordance_unknown"
    assert book.mutations == []


def test_detach_on_disconnect_default():
    import os

    raw = (os.environ.get("PICO_RUN_DETACH_ON_DISCONNECT") or "1").strip().lower()
    assert raw not in {"0", "false", "no"}


def test_mint_steward_has_no_membership(monkeypatch):
    import jwt

    monkeypatch.setenv("PICO_EDU_ISS", "https://edu.example/iss/pico")
    monkeypatch.setenv("PICO_EDU_JWT_SECRET", "edu-secret-at-least-32-bytes-long!!!")
    token = _mint_steward("s1")
    payload = jwt.decode(token, "edu-secret-at-least-32-bytes-long!!!", algorithms=["HS256"], audience="pico-api")
    assert payload["school_id"] == "s1"
    assert payload["scopes"] == ["ai:steward-public"]
    assert "membership_id" not in payload


@pytest.mark.asyncio
async def test_steward_corpus_hits_public_mouth(monkeypatch):
    monkeypatch.setenv("PICO_EDU_ISS", "https://edu.example/iss/pico")
    monkeypatch.setenv("PICO_EDU_JWT_SECRET", "edu-secret-at-least-32-bytes-long!!!")
    monkeypatch.setenv("PICO_EDU_BASE_URL", "https://edu.weiyuji.cn")
    principal = SimpleNamespace(school_id="s1", membership_id="must-not-be-used")

    class FakeResp:
        status_code = 200

        def json(self):
            return {"field": {"name": "全校教职工"}, "files": [], "chats": [], "tables": [], "dumped": False}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            assert url.endswith("/v1/pico/steward/public-corpus")
            import jwt

            payload = jwt.decode(
                headers["Authorization"].split()[1],
                "edu-secret-at-least-32-bytes-long!!!",
                algorithms=["HS256"],
                audience="pico-api",
            )
            assert "membership_id" not in payload
            assert payload["scopes"] == ["ai:steward-public"]
            return FakeResp()

    with patch("pico_orchestrator.edu_agent_tools.httpx.AsyncClient", FakeClient):
        out = await steward_public_corpus(principal, {})
    assert out["field"]["name"] == "全校教职工"
    assert out["dumped"] is False
