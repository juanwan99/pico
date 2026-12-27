"""exam-answer-extract: prompt source, JSON repair, page merge, HTTP adapter (edu-core#1496)."""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))
sys.path.insert(0, str(ROOT / "packages" / "exam-answer-extract"))

import extract as ex
from app.auth import issue_test_token
from app.main import app
from app.settings import get_settings

GOLD_SINGLE = ["C", "D", "C", "B", "D", "A", "C", "D", "C", "D", "C", "A"]
GOLD_MULTI = ["ACD", "AC", "ABC", "BC"]


def _gold_items(page: int | None = None, *, rubric: bool = False) -> list[dict]:
    items = []
    for i, letter in enumerate(GOLD_SINGLE, start=1):
        items.append({"number": i, "type": "single_choice", "answer": letter, "score": 2})
    for i, letters in enumerate(GOLD_MULTI, start=13):
        items.append({"number": i, "type": "multi_choice", "answer": letters, "score": 4})
    for i in range(17, 22):
        items.append(
            {
                "number": i,
                "type": "short_answer",
                "answer": f"(1) 要点甲{i} (2) 要点乙{i}",
                "rubric": f"评分标准 {i}：每点 3 分" if rubric else "",
                "score": None,
                "sub_count": 2,
            }
        )
    return items


# ---------------------------------------------------------------- prompts / json


def test_prompts_come_from_skill_md():
    prompts = ex.load_prompts()
    assert "只返回 JSON 数组" in prompts["system"]
    assert "禁止默认填 1" in prompts["system"]
    assert "rubric" in prompts["system"]
    assert "{{text}}" in prompts["user_text"]
    assert "{{subject}}" in prompts["user_page"]
    assert "```" not in prompts["system"]
    struct = ex.load_prompts(task="structure")
    assert "禁止默认 4" in struct["system"]
    assert "不要做题" in struct["user_text"]
    solve = ex.load_prompts(task="solve")
    assert "不许改" in solve["system"]
    assert "{{roster}}" in solve["user_text"]
    filled = ex._fill_user_template(
        solve["user_text"], subject="（科目 英语）", text="卷", roster="1 single_choice options=3"
    )
    assert "1 single_choice options=3" in filled
    assert "禁止跳号" in filled or "题号表" in filled
    # 逐页做题：页面只做看得见题干的题。「每一题都必须答」会让第 1 页替后几页的题瞎写
    # 「本题不在当前页」当解析、空着小问，合并时先到的页又赢（edu-core#3157 现网数学 3 页拍照卷）
    assert "必须给题号表里的每一题" not in solve["system"]
    assert "看不见题干的题" in solve["system"] and "不要输出" in solve["system"]
    assert "只做本页看得见题干的题" in solve["user_page"]
    assert "必须按表逐题作答" not in solve["user_page"]
    paper = ex.load_prompts(task="paper")
    assert "（共两节…）」）只放 section" in paper["user_page"]


def test_structure_keeps_items_without_answers():
    raw = json.dumps(
        [{"number": 1, "type": "single_choice", "options_count": 3, "answer": None}]
    )
    items = ex.items_from_model_text(raw, page=None, task="structure")
    assert len(items) == 1
    assert items[0]["options_count"] == 3
    assert items[0]["answer"] == ""
    kept_empty = ex.items_from_model_text(raw, page=None, task="answers")
    assert kept_empty and kept_empty[0]["number"] == 1


def test_prompt_missing_block_is_explicit():
    with pytest.raises(ex.ExtractError) as caught:
        ex.load_prompts("# nothing here")
    assert caught.value.code == "skill.invalid"


def test_parse_json_array_variants():
    fenced = '```json\n[{"number": 1, "answer": "C"}]\n```'
    assert ex.parse_json_array(fenced) == [{"number": 1, "answer": "C"}]
    wrapped = json.dumps({"questions": [{"number": 2, "answer": "D"}]})
    assert ex.parse_json_array(wrapped)[0]["number"] == 2
    ndjson = '{"number": 1, "answer": "C"}\n{"number": 2, "answer": "D"}'
    assert [q["number"] for q in ex.parse_json_array(ndjson)] == [1, 2]
    truncated = '[{"number": 1, "answer": "C"}, {"number": 2, "ans'
    cut = '[ { "number": 56, "type": "fill_in_blank", "section": "第二节", "answer": "", "rubr'
    got = ex.parse_json_array(cut)
    assert got and got[0]["number"] == 56
    kept = ex.items_from_model_text(cut, page=None, task="answers")
    assert kept and kept[0]["number"] == 56
    assert kept[0]["type"] == "fill_in_blank"
    repaired = ex.parse_json_array(truncated)
    assert repaired == [{"number": 1, "answer": "C"}]
    assert ex.parse_json_array("模型不可用") is None
    assert ex.parse_json_array("") is None


def test_normalize_keeps_null_score_and_splits_letters():
    item = ex.normalize_item({"number": "13", "type": "选择题", "answer": "A C D"}, page=2)
    assert item["type"] == "multi_choice"
    assert item["answer"] == "ACD"
    assert item["score"] is None
    assert item["options_count"] == 4
    assert item["source"] == {"page": 2, "quote": ""}
    essay = ex.normalize_item(
        {
            "number": 18,
            "type": "short_answer",
            "answer": "(1) 甲 (2) 乙",
            "score": "12",
            "quote": "x",
        },
        page=None,
    )
    assert essay["score"] == 12
    assert essay["sub_count"] == 2
    assert essay["options_count"] is None
    assert essay["blanks"] == []
    # number 0 = page-top continuation (pico#1185); attach_continued drops it with no predecessor
    assert ex.normalize_item({"number": 0, "answer": "A"}, page=1)["number"] == 0
    assert ex.normalize_item({"answer": "A"}, page=1) is None


def test_normalize_keeps_blank_flex_and_does_not_guess():
    essay = ex.normalize_item(
        {
            "number": 17,
            "type": "short_answer",
            "answer": "(1) 叶绿体基质 (2) A",
            "blanks": [
                {"sub": 1, "text": "叶绿体基质", "flex": "open"},
                {"sub": 2, "text": "A", "flex": "fixed"},
                {"sub": 2, "text": "?", "flex": "maybe"},
            ],
        },
        page=1,
    )
    assert essay["blanks"] == [
        {"sub": 1, "text": "叶绿体基质", "flex": "open"},
        {"sub": 2, "text": "A", "flex": "fixed"},
    ]
    choice = ex.normalize_item(
        {"number": 1, "type": "single_choice", "answer": "A", "blanks": [{"flex": "fixed", "text": "A"}]},
        page=1,
    )
    assert choice["blanks"] == []


def test_prompt_asks_for_blank_flex():
    system = ex.load_prompts()["system"]
    assert '"flex": "fixed" | "open"' in system or "flex" in system
    assert "fixed" in system and "open" in system
    assert "死空" in system or "活空" in system


def test_vision_miss_items_are_dropped_not_kept():
    text = json.dumps(
        [{"number": 1, "answer": "未收到第4/4页的图片"}, {"number": 2, "answer": "B"}]
    )
    items = ex.items_from_model_text(text, page=4)
    assert [q["number"] for q in items] == [2]


def test_flatten_section_envelope():
    text = json.dumps(
        [
            {
                "type": "单项选择题",
                "questionNumbers": [1, 2],
                "answers": ["C", "D"],
                "scorePerQuestion": 2,
            }
        ]
    )
    items = ex.items_from_model_text(text, page=1)
    assert [(q["number"], q["answer"], q["score"]) for q in items] == [(1, "C", 2), (2, "D", 2)]


def test_merge_keeps_first_answer_and_longest_rubric():
    p1 = ex.items_from_model_text(json.dumps(_gold_items()[:16]), page=1)
    p2 = ex.items_from_model_text(json.dumps(_gold_items(rubric=True)[12:]), page=2)
    merged = ex.merge_items([p1, p2])
    assert [q["number"] for q in merged] == list(range(1, 22))
    assert [q["answer"] for q in merged[:12]] == GOLD_SINGLE
    assert [q["answer"] for q in merged[12:16]] == GOLD_MULTI
    assert merged[12]["source"]["page"] == 1
    assert merged[16]["rubric"].startswith("评分标准 17")
    assert merged[16]["source"]["page"] == 2


def test_chunk_text_splits_on_lines():
    text = "\n".join(f"{i}. 答案{i}" for i in range(1, 400))
    chunks = ex.chunk_text(text, limit=500)
    assert len(chunks) > 1
    assert "\n".join(chunks) == text


# ---------------------------------------------------------------- pipeline (stub model)


def _stub(responses: dict[int | None, str] | str, calls: list | None = None):
    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        if calls is not None:
            calls.append(messages)
        if model_out is not None:
            model_out["model"] = "stub-model"
        if usage_out is not None:
            usage_out.update({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
        if isinstance(responses, str):
            return responses
        content = messages[-1]["content"]
        page = None
        if isinstance(content, list):
            # page number is not in the message; tests encode it in the image payload
            img = next(p for p in content if p["type"] == "image")
            page = int(base64.b64decode(img["data_b64"]).decode())
        out = responses.get(page)
        if isinstance(out, BaseException):
            raise out
        return out or "[]"

    return complete


@pytest.fixture(autouse=True)
def _short_reread_pause(monkeypatch):
    # the re-read of a lost page waits for the upstream burst to pass; tests don't wait 20 s
    monkeypatch.setattr(ex, "_PAGE_REASK_PAUSE_S", 0)



def _page(n: int) -> dict:
    return {"page": n, "mime": "image/jpeg", "data_b64": base64.b64encode(str(n).encode()).decode()}


def _page_in(n: int, mime: str = "image/jpeg") -> dict:
    return {"page": n, "mime": mime, "content_b64": base64.b64encode(str(n).encode()).decode()}


@pytest.mark.asyncio
async def test_extract_text_one_shot_gold():
    calls: list = []
    result = await ex.extract_text(
        "1. C\n2. D", subject_name="生物", complete=_stub(json.dumps(_gold_items()), calls)
    )
    assert result["mode"] == "text"
    assert result["model"] == "stub-model"
    assert len(calls) == 1
    system, user = calls[0]
    assert system["role"] == "system" and "只返回 JSON 数组" in system["content"]
    assert "（科目 生物）" in user["content"] and "1. C\n2. D" in user["content"]
    assert [q["answer"] for q in result["questions"][:12]] == GOLD_SINGLE
    assert result["questions"][16]["score"] is None
    assert any("null" in w for w in result["warnings"])
    assert result["usage"]["total_tokens"] == 15


@pytest.mark.asyncio
async def test_extract_pages_merges_and_tolerates_one_failed_page():
    responses = {
        1: json.dumps(_gold_items()[:12]),
        2: json.dumps(_gold_items()[12:16]),
        3: RuntimeError("upstream 502"),
        4: json.dumps(_gold_items(rubric=True)[16:]),
    }
    calls: list = []
    result = await ex.extract_pages(
        [_page(1), _page(2), _page(3), _page(4)], complete=_stub(responses, calls), concurrency=2
    )
    assert result["mode"] == "pages"
    assert [q["number"] for q in result["questions"]] == list(range(1, 22))
    assert result["questions"][0]["source"]["page"] == 1
    assert result["questions"][20]["rubric"]
    reports = {r["page"]: r for r in result["pages"]}
    assert reports[3]["ok"] is False and "502" in reports[3]["error"]
    assert reports[1]["count"] == 12
    assert any("没读成" in w for w in result["warnings"])
    for messages in calls:
        content = messages[-1]["content"]
        assert sum(1 for p in content if p["type"] == "image") == 1, "one page = one image"


@pytest.mark.asyncio
async def test_extract_pages_all_failed_is_model_failed():
    calls: list = []
    with pytest.raises(ex.ExtractError) as caught:
        await ex.extract_pages([_page(1)], complete=_stub({1: RuntimeError("boom")}, calls))
    assert caught.value.code == "model.failed"
    # Resending is the relay door's (model_complete → provider.call_once, 3 at most);
    # this layer asks once unless ops set PICO_EXAM_EXTRACT_ATTEMPTS (pico#1283), and a lost
    # page gets one more read after a pause (edu-core#3164: a 429 burst outlasted the door).
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_page_retry_recovers_from_transient_relay_reset():
    """Live relay: 'upstream error: do request failed' on the first try, fine on the next."""
    attempts: list[int] = []
    slept: list[float] = []

    async def flaky(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("Error code: 500 - upstream error: do request failed")
        return json.dumps(_gold_items()[:12])

    async def fake_sleep(seconds):
        slept.append(seconds)

    out = await ex._complete_with_retry(
        flaky,
        [{"role": "user", "content": "x"}],
        thinking=None,
        usage={},
        model_out={},
        attempts=2,  # the ops knob; the default is one ask, the door resends
        sleep=fake_sleep,
    )
    assert json.loads(out)[0]["number"] == 1
    assert len(attempts) == 2 and slept == [0.0]


@pytest.mark.asyncio
async def test_retry_never_repeats_configuration_errors():
    calls: list = []

    async def unconfigured(messages, **_):
        calls.append(1)
        raise ex.ExtractError("model.unconfigured", "no brain")

    with pytest.raises(ex.ExtractError) as caught:
        await ex._complete_with_retry(
            unconfigured, [{"role": "user", "content": "x"}], thinking=False, usage={}, model_out={}
        )
    assert caught.value.code == "model.unconfigured" and len(calls) == 1


def _peak_tracker():
    state = {"active": 0, "peak": 0, "release": asyncio.Event()}

    async def slow(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await state["release"].wait()
        state["active"] -= 1
        img = next(p for p in messages[-1]["content"] if p["type"] == "image")
        page = int(base64.b64decode(img["data_b64"]).decode())
        return json.dumps([_gold_items()[page - 1]])

    return state, slow


async def _run_pages_with_peak(pages, **kwargs):
    state, slow = _peak_tracker()
    task = asyncio.create_task(ex.extract_pages(pages, complete=slow, **kwargs))
    for _ in range(20):  # let every page coroutine reach the semaphore
        await asyncio.sleep(0)
    state["release"].set()
    return await task, state["peak"]


@pytest.mark.asyncio
async def test_pages_default_to_one_wave_for_a_four_page_scan(monkeypatch):
    """edu-core#1506: a 4-page scan must not be read page after page; default concurrency 4."""
    monkeypatch.delenv("PICO_EXAM_EXTRACT_CONCURRENCY", raising=False)
    result, peak = await _run_pages_with_peak([_page(1), _page(2), _page(3), _page(4)])
    assert peak == 4
    assert [q["number"] for q in result["questions"]] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_pages_concurrency_is_bounded_by_default(monkeypatch):
    monkeypatch.delenv("PICO_EXAM_EXTRACT_CONCURRENCY", raising=False)
    _, peak = await _run_pages_with_peak([_page(n) for n in range(1, 7)])
    assert peak == ex._DEFAULT_CONCURRENCY == 4, "more pages than the cap still wait their turn"


@pytest.mark.asyncio
async def test_pages_read_at_low_effort_by_default_medium_by_env(monkeypatch):
    """edu-core#1506: page images go out with thinking=False (low); env flips to medium (True)."""
    seen: list = []

    async def spy(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        seen.append(thinking)
        return json.dumps(_gold_items()[:1])

    monkeypatch.delenv("PICO_EXAM_EXTRACT_PAGE_EFFORT", raising=False)
    await ex.extract_pages([_page(1)], complete=spy)
    assert seen == [False]
    monkeypatch.setenv("PICO_EXAM_EXTRACT_PAGE_EFFORT", "medium")
    await ex.extract_pages([_page(1)], complete=spy)
    assert seen == [False, True], "flash defaults to thinking off (#1183); medium must ask for it"
    monkeypatch.setenv("PICO_EXAM_EXTRACT_PAGE_EFFORT", "nonsense")
    assert ex.page_thinking() is False, "unknown values fall back to low, never to a slower default"


@pytest.mark.asyncio
async def test_pages_concurrency_env_can_force_serial(monkeypatch):
    monkeypatch.setenv("PICO_EXAM_EXTRACT_CONCURRENCY", "1")
    result, peak = await _run_pages_with_peak([_page(1), _page(2), _page(3)])
    assert peak == 1
    assert [q["number"] for q in result["questions"]] == [1, 2, 3]


@pytest.mark.asyncio
async def test_extract_text_continues_until_roster_complete():
    calls: list[str] = []
    first = json.dumps(
        [{"number": i, "type": "single_choice", "answer": "A"} for i in range(1, 71)]
    )
    second = json.dumps(
        [{"number": i, "type": "fill_in_blank", "answer": "word"} for i in range(71, 86)]
    )
    roster = "\n".join(f"{i} single_choice" for i in range(1, 71)) + "\n" + "\n".join(
        f"{i} fill_in_blank" for i in range(71, 86)
    )

    async def complete(messages, **_):
        text = messages[-1]["content"]
        calls.append(text if isinstance(text, str) else "")
        return first if len(calls) == 1 else second

    result = await ex.extract_text("卷", complete=complete, roster=roster)
    nums = [q["number"] for q in result["questions"]]
    assert nums[0] == 1
    assert 85 in nums
    assert len(calls) >= 2
    assert "71" in calls[1]


@pytest.mark.asyncio
async def test_extract_empty_array_is_failure_not_guess():
    with pytest.raises(ex.ExtractError) as caught:
        await ex.extract_text("1. C", complete=_stub("[]"))
    assert caught.value.code == "extract.empty"
    with pytest.raises(ex.ExtractError) as caught2:
        await ex.extract_text("1. C", complete=_stub("【错误】模型不可用：gpt-x"))
    assert caught2.value.code == "extract.empty"
    assert "模型不可用" in str(caught2.value)


def test_message_conversion_for_both_backends():
    messages = [
        {"role": "system", "content": "sys"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image", "mime": "image/jpeg", "data_b64": "AAAA"},
            ],
        },
    ]
    chat = ex._to_chat_messages(messages)
    assert chat[1]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,AAAA"},
    }
    responses = ex._to_responses_messages(messages)
    assert responses[1]["content"][0] == {"type": "input_text", "text": "看图"}
    assert responses[1]["content"][1]["type"] == "input_image"
    assert responses[1]["content"][1]["image_url"] == "data:image/jpeg;base64,AAAA"
    assert ex._has_images(messages) is True
    assert ex._has_images([{"role": "user", "content": "x"}]) is False


# ---------------------------------------------------------------- HTTP adapter


@pytest.fixture()
def client(tmp_path, monkeypatch):
    database = tmp_path / "exam-extract.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    with TestClient(app) as test_client:
        yield test_client


def _headers(scopes=None) -> dict[str, str]:
    token = issue_test_token(
        school_id="school-a",
        membership_id="m-edu",
        scopes=scopes if scopes is not None else ["ai:run"],
        settings=get_settings(),
    )
    return {"authorization": f"Bearer {token}"}


def _usage_rows(tmp_path):
    with sqlite3.connect(tmp_path / "exam-extract.db") as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM usage_events")]


def test_route_requires_bearer_and_run_scope(client: TestClient):
    assert client.post("/v1/exam/answer-extract", json={"text": "1. C"}).status_code == 401
    res = client.post(
        "/v1/exam/answer-extract", json={"text": "1. C"}, headers=_headers(["ai:read"])
    )
    assert res.status_code == 403


def test_route_text_xor_pages(client: TestClient):
    res = client.post("/v1/exam/answer-extract", json={}, headers=_headers())
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "extract.invalid"
    res = client.post(
        "/v1/exam/answer-extract",
        json={"text": "1. C", "pages": [{"page": 1, "content_b64": "AAAA"}]},
        headers=_headers(),
    )
    assert res.status_code == 400


def test_route_text_ok_records_usage_with_tokens(client: TestClient, monkeypatch, tmp_path):
    monkeypatch.setattr(ex, "model_complete", _stub(json.dumps(_gold_items())))
    res = client.post(
        "/v1/exam/answer-extract",
        json={
            "text": "1. C\n2. D",
            "subject_code": "SW",
            "subject_name": "生物",
            "item_id": "sk-1",
        },
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["engine"] == ex.ENGINE and body["mode"] == "text"
    assert len(body["questions"]) == 21
    assert body["questions"][12]["answer"] == "ACD"
    assert "usage" not in body
    rows = _usage_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["source"] == "exam_answer_extract"
    assert rows[0]["total_tokens"] == 15
    assert rows[0]["tokens_unknown"] == 0
    assert rows[0]["idempotency_key"].startswith("exam_answer_extract:school-a:")
    extra = json.loads(rows[0]["extra_json"])
    assert extra["item_id"] == "sk-1"


def test_route_pages_ok(client: TestClient, monkeypatch):
    responses = {1: json.dumps(_gold_items()[:16]), 2: json.dumps(_gold_items()[16:])}
    monkeypatch.setattr(ex, "model_complete", _stub(responses))
    res = client.post(
        "/v1/exam/answer-extract",
        json={"pages": [_page_in(2), _page_in(1)]},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["mode"] == "pages"
    assert [p["page"] for p in body["pages"]] == [1, 2]
    assert len(body["questions"]) == 21


def test_route_passes_concurrency_and_bounds_it(client: TestClient, monkeypatch):
    seen: dict = {}

    async def fake(pages, **kw):
        seen.update(kw)
        return {"ok": True, "questions": [], "materials": [], "pages": [], "warnings": [], "usage": None}

    monkeypatch.setattr(ex, "extract_pages", fake)
    body = {"pages": [_page_in(1)], "concurrency": 3}
    assert client.post("/v1/exam/answer-extract", json=body, headers=_headers()).status_code == 200
    assert seen["concurrency"] == 3
    body["concurrency"] = 9
    assert client.post("/v1/exam/answer-extract", json=body, headers=_headers()).status_code == 422


def test_route_page_validation(client: TestClient):
    res = client.post(
        "/v1/exam/answer-extract",
        json={"pages": [_page_in(1, "image/gif")]},
        headers=_headers(),
    )
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "page.invalid"
    res = client.post(
        "/v1/exam/answer-extract",
        json={"pages": [_page_in(1), _page_in(1)]},
        headers=_headers(),
    )
    assert res.status_code == 400


def test_route_empty_and_failed_codes(client: TestClient, monkeypatch, tmp_path):
    monkeypatch.setattr(ex, "model_complete", _stub("[]"))
    res = client.post("/v1/exam/answer-extract", json={"text": "1. C"}, headers=_headers())
    assert res.status_code == 422
    assert res.json()["detail"]["code"] == "extract.empty"

    monkeypatch.setattr(ex, "model_complete", _stub({1: RuntimeError("boom")}))
    res = client.post("/v1/exam/answer-extract", json={"pages": [_page_in(1)]}, headers=_headers())
    assert res.status_code == 502
    assert res.json()["detail"]["code"] == "model.failed"

    async def unconfigured(*_, **__):
        raise ex.ExtractError("model.unconfigured", "no brain")

    monkeypatch.setattr(ex, "model_complete", unconfigured)
    res = client.post("/v1/exam/answer-extract", json={"text": "1. C"}, headers=_headers())
    assert res.status_code == 503
    rows = _usage_rows(tmp_path)
    # one row per request (edu-core#4331): the empty read and the failed page read still spent 15 tokens
    # each (the stub bills before it raises); only the unconfigured one never reached a model
    assert len(rows) == 3
    assert [r["total_tokens"] for r in rows] == [15, 15, None]
    assert [r["tokens_unknown"] for r in rows] == [0, 0, 1]


def test_prompt_counts_sub_questions_not_circled_blanks():
    """edu-core#1515: sub_count is the (1)(2) level; ①② are blanks inside one 小问 and must stay in answer."""
    prompts = ex.load_prompts()
    system = prompts["system"]
    assert "只数 (1)（1）1) 这一层" in system
    assert "①②③ 是同一小问里的多个空，不是小问" in system
    assert "保留原卷的小问号 (1)(2) 和空号 ①②" in system


# ---------------------------------------------------------------- subs (pico#1126)

BIO17_FLAT = "叶绿体；抑制；氧气（或O2）；上升（或升高）；不变；栅藻光合作用增强"


def test_sub_count_ignores_circled_blanks_and_stray_parens():
    assert ex.count_sub_marks("（1）①叶绿体 ②基质（2）抑制") == 2
    assert ex.count_sub_marks("①甲 ②乙 ③丙") == 1
    assert ex.count_sub_marks("f(5)=3") == 1
    assert ex.count_sub_marks("(1) 甲 (1) 乙") == 1
    item = ex.normalize_item(
        {"number": 17, "type": "short_answer", "answer": "（1）①叶绿体 ②基质 ③NADPH", "sub_count": 1},
        page=None,
    )
    assert item["sub_count"] == 1
    assert item["subs"] == []


def test_subs_rebuild_answer_with_marks_and_sum_score():
    item = ex.normalize_item(
        {
            "number": 17,
            "type": "short_answer",
            "answer": BIO17_FLAT,
            "sub_count": 9,
            "has_figure": True,
            "subs": [
                {"sub": 1, "answer": "叶绿体", "score": 2},
                {"sub": 2, "answer": "抑制", "score": "2"},
                {"sub": 3, "answer": "氧气（或O2）", "score": 1},
                {"sub": 4, "answer": "上升（或升高）", "score": 2},
                {"sub": 5, "answer": "不变", "score": 2},
                {"sub": 6, "answer": "栅藻光合作用增强", "score": 3},
            ],
        },
        page=None,
    )
    assert item["sub_count"] == 6
    assert item["score"] == 12
    assert item["answer"].startswith("（1）叶绿体\n（2）抑制\n（3）")
    assert ex.count_sub_marks(item["answer"]) == 6
    assert [s["score"] for s in item["subs"]] == [2, 2, 1, 2, 2, 3]


def test_subs_keep_marked_answer_and_null_scores_never_spread():
    item = ex.normalize_item(
        {
            "number": 11,
            "type": "fill_in_blank",
            "answer": "（1）1.700（2）0.20",
            "score": 9,
            "subs": [
                {"sub": 2, "answer": "0.20", "score": 3.0},
                {"sub": 1, "answer": "1.700", "score": None},
                {"sub": 3, "answer": "减小", "score": 2.67},
                {"sub": 4, "answer": "x", "score": 1.5},
            ],
        },
        page=None,
    )
    assert [s["sub"] for s in item["subs"]] == [1, 2, 3, 4]
    assert [s["score"] for s in item["subs"]] == [None, 3, None, 1.5]
    assert item["score"] == 9
    assert item["sub_count"] == 4
    # model answer lacked (3)(4) → rebuilt so edu can cut every 小问
    assert "（3）减小" in item["answer"] and "（4）x" in item["answer"]
    choice = ex.normalize_item(
        {"number": 1, "type": "single_choice", "answer": "A", "subs": [{"sub": 1, "answer": "A"}]},
        page=1,
    )
    assert choice["subs"] == []


def test_merge_fills_sub_scores_from_rubric_page_and_warns_on_mismatch():
    answers = ex.items_from_model_text(
        json.dumps(
            [
                {
                    "number": 18,
                    "type": "short_answer",
                    "answer": "（1）绿色（2）替换",
                    "subs": [{"sub": 1, "answer": "绿色"}, {"sub": 2, "answer": "替换"}],
                }
            ]
        ),
        page=1,
    )
    rubric = ex.items_from_model_text(
        json.dumps(
            [
                {
                    "number": 18,
                    "type": "short_answer",
                    "answer": "",
                    "rubric": "（1）2 分（2）3 分",
                    "score": 6,
                    "subs": [{"sub": 1, "answer": "", "score": 2}, {"sub": 2, "answer": "", "score": 3}],
                }
            ]
        ),
        page=2,
    )
    merged = ex.merge_items([answers, rubric])
    assert merged[0]["subs"] == [
        {"sub": 1, "answer": "绿色", "score": 2},
        {"sub": 2, "answer": "替换", "score": 3},
    ]
    assert merged[0]["sub_count"] == 2
    out = ex._finish("pages", [answers, rubric], [], [], "", {}, {})
    assert any("第 18 题小问分合计 5 ≠ 题分 6" in w for w in out["warnings"])


def test_prompts_ask_for_subs_per_sub_question():
    for task in ex.TASKS:
        system = ex.load_prompts(task=task)["system"]
        assert '"subs"' in system, task
    system = ex.load_prompts()["system"]
    assert "一问一段" in system
    assert "禁止把题分平摊到小问" in system


# ---------------------------------------------------------------- verbatim / continued / writing (pico#1184 #1185 #1187)


def test_prompts_copy_verbatim_and_flag_uncertain_chars():
    system = ex.load_prompts()["system"]
    assert "逐字照抄卷面" in system and "禁止按语义「改正」" in system
    assert "左右两边一样，说明你把左边改正了" in system
    assert '"uncertain"' in system


def test_prompts_keep_writing_points_out_of_sub_questions():
    for task in ("answers", "structure"):
        system = ex.load_prompts(task=task)["system"]
        assert "写作题" in system and "sub_count = 1" in system, task
        assert "不是小问" in system, task


def test_page_prompts_mark_page_top_continuation_and_read_answer_sheets_for_structure():
    for task in ("answers", "structure"):
        page = ex.load_prompts(task=task)["user_page"]
        assert "number 写 0、continued 写 true" in page, task
    system = ex.load_prompts(task="structure")["system"]
    assert "老师有时只有答案卷" in system
    assert "不要把答案卷当结构真源" not in system


def _geo_page2() -> str:
    return json.dumps(
        [
            {"number": 16, "type": "single_choice", "answer": "A", "score": 3},
            {
                "number": 17,
                "type": "short_answer",
                "answer": "（1）地形平缓（2）向西、向南",
                "rubric": "（1）2 分一点",
                "score": 22,
                "subs": [
                    {"sub": 1, "answer": "地形平缓", "score": 6},
                    {"sub": 2, "answer": "向西、向南", "score": 4},
                ],
                "blanks": [{"sub": 1, "text": "", "flex": "open"}],
            },
        ]
    )


def _geo_page3() -> str:
    return json.dumps(
        [
            {
                "number": 0,
                "continued": True,
                "type": "short_answer",
                "answer": "（3）灌溉水源（4）威胁与措施",
                "rubric": "（3）2 分一点（4）2 分一点",
                "subs": [
                    {"sub": 3, "answer": "灌溉水源", "score": 4},
                    {"sub": 4, "answer": "威胁与措施", "score": 8},
                ],
                "blanks": [{"sub": 3, "text": "", "flex": "open"}],
            },
            {
                "number": 18,
                "type": "short_answer",
                "answer": "（1）时间分布不均",
                "score": 4,
                "subs": [{"sub": 1, "answer": "时间分布不均", "score": 4}],
            },
        ]
    )


@pytest.mark.asyncio
async def test_page_top_continuation_lands_in_last_question_subs_not_rubric():
    """pico#1185: 17 (1)(2) on page 2, (3)(4) on page 3 top → one 22-point question, 4 subs."""
    result = await ex.extract_pages(
        [_page(2), _page(3)], complete=_stub({2: _geo_page2(), 3: _geo_page3()})
    )
    by_no = {q["number"]: q for q in result["questions"]}
    assert sorted(by_no) == [16, 17, 18]
    q17 = by_no[17]
    assert q17["score"] == 22 and q17["sub_count"] == 4
    assert [s["answer"] for s in q17["subs"]] == ["地形平缓", "向西、向南", "灌溉水源", "威胁与措施"]
    assert "（3）灌溉水源" in q17["answer"] and "（4）威胁与措施" in q17["answer"]
    assert [b["sub"] for b in q17["blanks"]] == [1, 3]
    assert not any("17 题小问分合计" in w for w in result["warnings"])
    assert by_no[18]["sub_count"] == 1


@pytest.mark.asyncio
async def test_continuation_after_a_failed_page_goes_to_the_question_before_the_next_one():
    """A failed page only hides itself (edu-core#3164): page 3's (3)(4) sit before 18, so they are
    17's (started on the unread page 2) — never hung on the older 14. Nothing read before → dropped."""
    result = await ex.extract_pages(
        [_page(1), _page(2), _page(3)],
        complete=_stub(
            {1: json.dumps([{"number": 14, "type": "single_choice", "answer": "C"}]),
             2: RuntimeError("SAFETY"),
             3: _geo_page3()}
        ),
    )
    by_no = {q["number"]: q for q in result["questions"]}
    assert sorted(by_no) == [14, 17, 18]
    assert by_no[14]["subs"] == [] and by_no[14]["answer"] == "C"
    assert [s["sub"] for s in by_no[17]["subs"]] == [3, 4]

    alone = await ex.extract_pages([_page(3)], complete=_stub({3: _geo_page3()}))
    assert [q["number"] for q in alone["questions"]] == [18]


def test_gap_owner_follows_the_roster_order_and_drops_when_unknown():
    p1 = ex.items_from_model_text(json.dumps([{"number": 14, "type": "single_choice", "answer": "C"}]), page=1)
    cont = ex.items_from_model_text(json.dumps([{"number": 0, "type": "short_answer", "answer": "续"}]), page=3)
    p4 = ex.items_from_model_text(json.dumps([{"number": 22, "type": "short_answer", "answer": "x"}]), page=4)
    # 语文 numbering skips: the roster says 20 comes before 22, not 21
    got = ex.attach_continued([p1, [], cont, p4], [True, False, True, True], [14, 20, 22])
    assert [i["number"] for i in got[2]] == [20]
    # nothing read after it: the roster's last question; no roster → unknown, dropped
    assert [i["number"] for i in ex.attach_continued([p1, [], cont], [True, False, True], [14, 15])[2]] == [15]
    assert ex.attach_continued([p1, [], cont], [True, False, True])[2] == []
    # a page read fine keeps the old rule: the last question read so far
    assert [i["number"] for i in ex.attach_continued([p1, cont, p4], [True, True, True], [14, 20, 22])[1]] == [14]


def test_continuation_page_numbering_its_subs_from_one_again_lands_under_its_own_marks():
    """Live probe (edu-core#3164 讲评 PDF 29–33): every continuation page wrote its 小问 as sub 1 —
    「（2）…」 on 30, 「（3）…」 on 33 — and the merge kept the real (1), dropping the rest."""
    p29 = _paper_page(29, [{"number": 17, "type": "short_answer", "stem": "镁、锌……回答下列问题：（1）已知 Mg",
                            "answer": "叶绿体基质（1分）", "subs": [{"sub": 1, "answer": "叶绿体基质"}]}])
    p30 = _paper_page(30, [{"number": 0, "type": "fill_in_blank", "stem": "（2）研究者开展实验",
                            "answer": "9\nM3Z3", "subs": [{"sub": 1, "answer": "9\nM3Z3"}]}])
    p31 = _paper_page(31, [{"number": 0, "type": "short_answer", "stem": "②在实验设计前", "answer": "假设一成立"}])
    p33 = _paper_page(33, [{"number": 0, "type": "short_answer", "stem": "（3）进一步测得",
                            "answer": "①非气孔因素", "subs": [{"sub": 1, "answer": "①非气孔因素"}]}])
    p34 = _paper_page(34, [{"number": 0, "type": "short_answer", "stem": "（4）最后", "answer": "合理施肥"},
                           {"number": 18, "type": "short_answer", "stem": "（1）系谱", "subs": [{"sub": 1, "answer": "基因突变"}]}])
    (q17, q18) = ex.merge_items(ex.attach_continued([p29, p30, p31, p33, p34]))
    assert [(s["sub"], s["answer"]) for s in q17["subs"]] == [
        (1, "叶绿体基质"), (2, "9\nM3Z3\n②假设一成立"), (3, "①非气孔因素"), (4, "合理施肥")
    ]
    assert q17["on_pages"] == [29, 30, 31, 33, 34] and "_tail_sub" not in q17
    assert q18["subs"][0]["answer"] == "基因突变"


def test_continuation_subs_already_on_the_page_marks_stay_as_they_are():
    p2 = ex.items_from_model_text(_geo_page2(), page=2)
    p3 = ex.items_from_model_text(_geo_page3(), page=3)
    q17 = ex.merge_items(ex.attach_continued([p2, p3]))[1]
    assert [(s["sub"], s["answer"]) for s in q17["subs"]] == [(1, "地形平缓"), (2, "向西、向南"), (3, "灌溉水源"), (4, "威胁与措施")]


def test_paper_page_prompt_numbers_continued_subs_by_the_paper():
    assert "不要从 1 重新数" in ex.load_prompts(task="paper")["user_page"]


@pytest.mark.asyncio
async def test_page_whose_text_prints_answers_but_read_back_none_is_read_again_then_named():
    """Text layer has 【解析】 yet the read came back bare: one more read; still bare → teacher told."""
    bare = json.dumps([{"number": 5, "type": "short_answer", "stem": "（1）求"}])
    full = json.dumps([{"number": 5, "type": "short_answer", "stem": "（1）求", "answer": "x=1"}])
    seq = {1: [bare, full], 2: [bare, bare]}

    async def complete(messages, **_):
        img = next(p for p in messages[-1]["content"] if p["type"] == "image")
        page = int(base64.b64decode(img["data_b64"]).decode())
        return seq[page].pop(0) if page == 1 else seq[page].pop(0).replace('"number": 5', '"number": 6')

    pages = [{**_page(1), "text": "5．（1）求\n【解析】x=1"}, {**_page(2), "text": "6．（1）求\n【答案】y"}]
    result = await ex.extract_pages(pages, task="paper", complete=complete)
    by_no = {q["number"]: q for q in result["questions"]}
    assert by_no[5]["answer"] == "x=1"
    assert seq == {1: [], 2: []}
    assert any(w.startswith("第 2 页文字层里印着答案或解析，读回来没有（第 6 题）") for w in result["warnings"])
    assert not any(w.startswith("第 1 页文字层") for w in result["warnings"])


def test_number_zero_is_continuation_even_without_the_flag():
    """Live: the model wrote number 0 but dropped "continued": true on 1 of 3 reads."""
    assert ex.normalize_item({"number": 0, "answer": "x"}, page=1)["number"] == 0
    assert ex.normalize_item({"continued": True, "answer": "x"}, page=1)["number"] == 0
    assert ex.normalize_item({"answer": "x"}, page=1) is None
    assert ex.normalize_item({"number": -1, "answer": "x"}, page=1) is None
    page2 = ex.items_from_model_text(_geo_page2(), page=2)
    page3 = ex.items_from_model_text(
        json.dumps([{"number": 0, "type": "short_answer", "subs": [{"sub": 3, "answer": "灌溉水源"}]}]), page=3
    )
    merged = ex.merge_items(ex.attach_continued([page2, page3]))
    assert merged[-1]["number"] == 17 and merged[-1]["sub_count"] == 3
    assert ex.merge_items(ex.attach_continued([page3])) == []


def test_uncertain_passes_through_and_survives_merge():
    a = ex.items_from_model_text(json.dumps([{"number": 17, "answer": "甲", "uncertain": True}]), page=1)
    b = ex.items_from_model_text(json.dumps([{"number": 17, "answer": "", "rubric": "细则"}]), page=2)
    assert a[0]["uncertain"] is True and b[0]["uncertain"] is False
    assert ex.merge_items([a, b])[0]["uncertain"] is True


def test_fix_pair_read_as_same_word_is_flagged_not_rewritten():
    """pico#1184: 「“X”改为“X”」 means the printed wrong word was read as the right one."""
    assert ex.self_corrected_fix("（2）“救赎”改为“救赎”")
    assert ex.self_corrected_fix("「概而言之」改为「概而言之」")
    assert not ex.self_corrected_fix("（1）“偕调”改为“谐调”/“协调”（2）“救椟”改为“救赎”")
    assert not ex.self_corrected_fix("（4）\"反应\"改为\"反映\"")
    items = ex.items_from_model_text(
        json.dumps([{"number": 20, "type": "fill_in_blank", "answer": "（1）“救赎”改为“救赎”", "score": 4}]),
        page=3,
    )
    out = ex._finish("pages", [items], [{"page": 3, "ok": True}], [], "", {}, {})
    q = out["questions"][0]
    assert q["answer"] == "（1）“救赎”改为“救赎”", "flag only, never guess the wrong word"
    assert q["uncertain"] is True
    assert any("第 20 题改错答案左右读成同一个词" in w for w in out["warnings"])


# --------------------------------------------------------------------------- pico#1193

_BLOCKED = "prompt_blocked: Error code: 400 - request blocked by Gemini API: SAFETY"


def _ink_page(bands: list[tuple[int, int]], height: int = 300) -> dict:
    """White page with black text bands; the stub tells full page / halves apart by height."""
    import io

    from PIL import Image, ImageDraw

    img = Image.new("RGB", (100, height), "white")
    draw = ImageDraw.Draw(img)
    for top, bottom in bands:
        draw.rectangle((5, top, 95, bottom), fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return {"page": 2, "mime": "image/png", "data_b64": base64.b64encode(buf.getvalue()).decode()}


def _halves_stub(top, bottom, calls: list, extra: dict | None = None, whole: tuple[int, str] | None = None):
    """Full 300-px page is blocked; a 150-px half with ink at row 100 is the bottom one.
    ``whole=(k, text)``: the full page is blocked k times, then reads as ``text``."""
    import io

    from PIL import Image

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        img = next(p for p in messages[-1]["content"] if p["type"] == "image")
        pic = Image.open(io.BytesIO(base64.b64decode(img["data_b64"]))).convert("L")
        height = pic.size[1]
        if height == 300:
            calls.append(300)
            out = RuntimeError(_BLOCKED)
            if whole and calls.count(300) > whole[0]:
                out = whole[1]
        elif height == 150:
            name = "bottom" if pic.getpixel((50, 100)) < 128 else "top"
            calls.append(name)
            out = bottom if name == "bottom" else top
        else:
            calls.append(height)
            out = (extra or {})[height]
        if isinstance(out, BaseException):
            raise out
        return out

    return complete


_BANDS = [(20, 40), (110, 148), (152, 190), (250, 270)]


def test_split_cuts_on_the_blank_row_nearest_the_middle():
    halves = ex.split_page_image("image/png", _ink_page(_BANDS)["data_b64"])
    import io

    from PIL import Image

    sizes = [Image.open(io.BytesIO(base64.b64decode(h["data_b64"]))).size for h in halves]
    assert sizes == [(100, 150), (100, 150)]
    assert [h["mime"] for h in halves] == ["image/png", "image/png"]
    assert ex.split_page_image("image/jpeg", base64.b64encode(b"2").decode()) is None


@pytest.mark.asyncio
async def test_safety_block_comes_and_goes_so_the_whole_page_is_asked_again():
    """edu-core#3164: the same biology page was blocked in 1 of 6 identical reads."""
    calls: list = []
    page = json.dumps([{"number": 17, "type": "short_answer", "score": 11, "stem": "光合细胞器"}])
    result = await ex.extract_pages([_ink_page(_BANDS)], complete=_halves_stub("[]", "[]", calls, whole=(1, page)))
    assert calls == [300, 300], "asked once more, read whole, no halves"
    assert [q["number"] for q in result["questions"]] == [17]
    assert result["pages"] == [{"page": 2, "ok": True, "count": 1, "error": None, "safety": True}]


@pytest.mark.asyncio
async def test_safety_blocked_page_still_blocked_is_read_as_two_halves():
    """pico#1193: Gemini blocks the whole chemistry key page at any safetySettings; halves pass."""
    calls: list = []
    top = json.dumps([
        {"number": 8, "type": "single_choice", "answer": "C", "score": 3},
        {"number": 15, "type": "short_answer", "answer": "（1）氧化 Fe2+", "score": 15,
         "subs": [{"sub": 1, "answer": "氧化 Fe2+", "score": 2}]},
    ])
    bottom = json.dumps([
        {"number": 0, "continued": True, "type": "short_answer",
         "subs": [{"sub": 2, "answer": "bc", "score": 2}]},
        {"number": 16, "type": "short_answer", "answer": "略", "score": 14},
    ])
    result = await ex.extract_pages(
        [_ink_page(_BANDS)],
        complete=_halves_stub(top, bottom, calls),
    )
    assert calls == [300, 300, 300, "top", "bottom"], "whole page asked twice more, then halves"
    by_no = {q["number"]: q for q in result["questions"]}
    assert sorted(by_no) == [8, 15, 16]
    assert [s["sub"] for s in by_no[15]["subs"]] == [1, 2]
    assert result["pages"] == [{"page": 2, "ok": True, "count": 4, "error": None, "safety": True}]
    assert not any("没读" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_half_still_blocked_keeps_the_other_half_and_tells_the_teacher():
    calls: list = []
    top = json.dumps([{"number": 8, "type": "single_choice", "answer": "C", "score": 3}])
    next_page = json.dumps([{"number": 0, "continued": True, "answer": "续", "subs": [{"sub": 3, "answer": "续"}]}])
    result = await ex.extract_pages(
        [_ink_page(_BANDS), {**_ink_page([(10, 20)], height=200), "page": 3}],
        complete=_halves_stub(top, RuntimeError(_BLOCKED), calls, extra={200: next_page}),
        concurrency=1,
    )
    assert [q["number"] for q in result["questions"]] == [8], "page 3 continuation: page 2 tail unknown"
    assert result["pages"][0]["ok"] is False and "下半页" in result["pages"][0]["error"]
    assert result["warnings"] == [
        "第 2 页被安全审查拦下，切成两半重读仍没读全：这页的题请老师按卷面手动录入答案"
    ]


# --------------------------------------------------------------------------- paper (edu-core#3157)


def test_paper_prompts_load():
    p = ex.load_prompts(task="paper")
    assert "试卷录入员" in p["system"] and "figures" in p["system"]
    assert "{{text}}" in p["user_text"]
    assert "continued" in p["user_page"]


def test_escape_latex_keeps_json_escapes_and_fixes_bare_commands():
    raw = r'[{"number":1,"stem":"$\frac{1}{2}$ $\times$ $a\neq b$ $\perp$ $\{x\}$ $\\sqrt{2}$\nA．x\tB 中 $\right)$"}]'
    stem = ex.parse_json_array(raw)[0]["stem"]
    assert stem == "$\\frac{1}{2}$ $\\times$ $a\\neq b$ $\\perp$ $\\{x\\}$ $\\sqrt{2}$\nA．x\tB 中 $\\right)$"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("well\\ni think", "well\ni think"),
        ("see below\\ne.g.", "see below\ne.g."),
        ("a\\not valid", "a\not valid"),
        ("line\\nu turn", "line\nu turn"),
        ("a\\neg sample", "a\neg sample"),
        ("x\\tan apple", "x\tan apple"),
        ("x\\to go", "x\to go"),
        ("$\\tan x$\\nB", "$\\tan x$\nB"),
        ("$a\\to b$ \\to", "$a\\to b$ \to"),
        ("$$\\neg p$$\\nq", "$$\\neg p$$\nq"),
        ("\\perp 与 $\\beta$", "\\perp 与 $\\beta$"),
        # \b \f never mean backspace / form feed in a paper: LaTeX outside $…$ too
        ("面积 \\frac{1}{2}ab", "面积 \\frac{1}{2}ab"),
        ("角 \\beta 的", "角 \\beta 的"),
        ("\\bar{x} 均值", "\\bar{x} 均值"),
    ],
)
def test_escape_latex_ambiguous_escapes_are_latex_only_inside_math(text, want):
    # text is the raw JSON string body the model wrote; want is the decoded value
    assert ex.parse_json_array('[{"number":1,"stem":"' + text + '"}]')[0]["stem"] == want


def test_paper_item_keeps_stem_and_figures():
    raw = json.dumps(
        [
            {
                "number": 6,
                "type": "single_choice",
                "score": 3,
                "options_count": 4,
                "stem": "下列说法正确的是（ ）\nA．甲\nB．乙\nC．丙\nD．丁",
                "figures": [
                    {"box_2d": [80, 700, 170, 900]},
                    {"box_2d": [1, 1, 5, 5]},
                    {"box": [-20, 900, 1200, 1100]},
                ],
                "answer": "",
            }
        ],
        ensure_ascii=False,
    )
    (item,) = ex.items_from_model_text(raw, page=2, task="paper")
    assert item["stem"].startswith("下列说法") and item["material_id"] is None
    # box_2d is [ymin, xmin, ymax, xmax]; box is [x0, y0, x1, y1]; tiny boxes dropped, clamped to 0–1000
    assert item["figures"] == [
        {"page": 2, "box": [700, 80, 900, 170]},
        {"page": 2, "box": [0, 900, 1000, 1000]},
    ]
    assert item["options_count"] == 4 and item["answer"] == "" and item["sub_count"] == 1


def _paper_page(page: int, items: list[dict]) -> list[dict]:
    return ex.items_from_model_text(json.dumps(items, ensure_ascii=False), page=page, task="paper")


def test_paper_material_spans_pages_and_tags_its_questions():
    p1 = _paper_page(1, [{"kind": "material", "material_for": [1, 2, 3], "material": "访谈上半"}])
    p2 = _paper_page(
        2,
        [
            {"kind": "material", "continued": True, "material": "访谈下半"},
            {"number": 1, "type": "single_choice", "stem": "下列理解正确的一项是"},
            {"number": 2, "type": "single_choice", "stem": "下列说法不正确的一项是"},
        ],
    )
    p3 = _paper_page(
        3,
        [
            {"number": 3, "type": "short_answer", "stem": "请简要分析"},
            {"kind": "material", "material": "文言文", "figures": [{"box_2d": [500, 100, 600, 900]}]},
            {"number": 4, "type": "single_choice", "stem": "下列解说不正确的一项是"},
            {"number": 5, "type": "short_answer", "stem": "翻译"},
        ],
    )
    result = ex._finish("pages", [p1, p2, p3], [{"ok": True}] * 3, [], "", {}, {})
    mats = result["materials"]
    assert [m["id"] for m in mats] == ["M1", "M2"]
    assert mats[0]["material"] == "访谈上半\n访谈下半" and mats[0]["material_for"] == [1, 2, 3]
    assert mats[1]["material_for"] == [4, 5] and mats[1]["figures"][0]["page"] == 3
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no == {1: "M1", 2: "M1", 3: "M1", 4: "M2", 5: "M2"}


def test_paper_material_reread_on_two_pages_is_one_material():
    p1 = _paper_page(1, [{"kind": "material", "material_for": [6, 7], "material": "驯鹿之语（上）"}])
    p2 = _paper_page(
        2,
        [
            {"kind": "material", "material_for": [6, 7], "material": "驯鹿之语（下）"},
            {"number": 6, "type": "single_choice", "stem": "甲"},
            {"number": 7, "type": "short_answer", "stem": "乙"},
        ],
    )
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {})
    assert len(result["materials"]) == 1
    assert result["materials"][0]["material"] == "驯鹿之语（上）\n驯鹿之语（下）"


def test_paper_material_open_for_cross_page_reading_questions():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [24], "material": "阅读 B 篇", "section": "阅读理解"},
            {"number": 24, "section": "阅读理解", "type": "single_choice", "stem": "甲"},
        ],
    )
    p2 = _paper_page(
        2,
        [
            *[
                {"number": n, "section": "阅读理解", "type": "single_choice", "stem": str(n)}
                for n in (25, 26, 27)
            ],
            {"kind": "material", "material_for": [28], "material": "阅读 C 篇", "section": "阅读理解"},
            {"number": 28, "section": "阅读理解", "type": "single_choice", "stem": "戊"},
        ],
    )
    p3 = _paper_page(
        3,
        [
            *[
                {"number": n, "section": "阅读理解", "type": "single_choice", "stem": str(n)}
                for n in (29, 30, 31)
            ]
        ],
    )
    result = ex._finish("pages", [p1, p2, p3], [{"ok": True}] * 3, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no == {24: "M1", 25: "M1", 26: "M1", 27: "M1", 28: "M2", 29: "M2", 30: "M2", 31: "M2"}


def test_paper_closed_material_range_does_not_continue_to_next_question():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [1, 2, 3], "material": "阅读下面的文字，完成 1~3 题。", "section": "阅读"},
            *[{"number": n, "section": "阅读", "type": "single_choice", "stem": str(n)} for n in (1, 2, 3)],
        ],
    )
    p2 = _paper_page(2, [{"number": 4, "section": "阅读", "type": "single_choice", "stem": "4"}])
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no[1] == by_no[2] == by_no[3] == "M1" and by_no[4] is None


def test_paper_closed_range_survives_reread_without_range_text():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [1, 2, 3], "material": "阅读下面的文字，完成 1~3 题。", "section": "阅读"},
            *[{"number": n, "section": "阅读", "type": "single_choice", "stem": str(n)} for n in (1, 2, 3)],
        ],
    )
    p2 = _paper_page(
        2,
        [
            {"kind": "material", "material_for": [1, 2, 3], "material": "材料续页", "section": "阅读"},
            {"number": 3, "section": "阅读", "type": "single_choice", "stem": "3"},
        ],
    )
    p3 = _paper_page(3, [{"number": 4, "section": "阅读", "type": "single_choice", "stem": "4"}])
    result = ex._finish("pages", [p1, p2, p3], [{"ok": True}] * 3, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no[1] == by_no[2] == by_no[3] == "M1" and by_no[4] is None


def test_paper_closed_range_with_empty_material_for_does_not_cross_limit():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [], "material": "阅读下面的文字，完成 1~3 题。", "section": "阅读"},
            *[{"number": n, "section": "阅读", "type": "single_choice", "stem": str(n)} for n in (1, 2, 3)],
        ],
    )
    p2 = _paper_page(2, [{"number": 4, "section": "阅读", "type": "single_choice", "stem": "4"}])
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no[1] == by_no[2] == by_no[3] == "M1" and by_no[4] is None


def test_paper_closed_range_partial_declaration_continues_to_range_end_only():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [1, 2], "material": "阅读下面的文字，完成 1~3 题。", "section": "阅读"},
            *[{"number": n, "section": "阅读", "type": "single_choice", "stem": str(n)} for n in (1, 2)],
        ],
    )
    p2 = _paper_page(
        2,
        [
            {"number": 3, "section": "阅读", "type": "single_choice", "stem": "3"},
            {"number": 4, "section": "阅读", "type": "single_choice", "stem": "4"},
        ],
    )
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no[1] == by_no[2] == by_no[3] == "M1" and by_no[4] is None


def test_paper_material_at_page_tail_continues_when_first_declared_question_is_next_page():
    p1 = _paper_page(
        1,
        [
            *[{"number": n, "section": "阅读理解", "type": "single_choice", "stem": str(n)} for n in (21, 22, 23)],
            {"kind": "material", "material_for": [24], "material": "阅读 B 篇", "section": "阅读理解"},
        ],
    )
    p2 = _paper_page(
        2,
        [
            *[{"number": n, "section": "阅读理解", "type": "single_choice", "stem": str(n)} for n in (24, 25, 26, 27)],
            {"kind": "material", "material_for": [28], "material": "阅读 C 篇", "section": "阅读理解"},
            {"number": 28, "section": "阅读理解", "type": "single_choice", "stem": "28"},
        ],
    )
    p3 = _paper_page(3, [{"number": n, "section": "阅读理解", "type": "single_choice", "stem": str(n)} for n in (29, 30, 31)])
    result = ex._finish("pages", [p1, p2, p3], [{"ok": True}] * 3, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert all(by_no[n] == "M1" for n in (24, 25, 26, 27))
    assert all(by_no[n] == "M2" for n in (28, 29, 30, 31))


def test_paper_section_instruction_filter_handles_multiline_and_keeps_poem_material():
    raw = [
        {"kind": "material", "material": "第二部分 阅读（共两节，满分 50 分）\n第一节（共 15 小题，每小题 2 分）\n阅读下列短文，从每题所给的 A、B、C、D 四个选项中选出最佳选项。"},
        {"kind": "material", "material": "三、解答题（本题共 4 小题，共 32 分。解答应写出文字说明、证明过程或演算步骤。）"},
        {"kind": "material", "material": "二、古代诗歌阅读（本题共 2 小题，9 分）阅读下面这首唐诗，完成 15~16 题：春眠不觉晓，处处闻啼鸟。夜来风雨声，花落知多少。"},
    ]
    items = ex.items_from_model_text(json.dumps(raw, ensure_ascii=False), page=1, task="paper")
    assert len(items) == 1
    assert "春眠不觉晓" in items[0]["material"]


def test_paper_material_open_stops_when_section_changes():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [35], "material": "阅读文章", "section": "阅读理解"},
            {"number": 35, "section": "阅读理解", "type": "single_choice", "stem": "35"},
        ],
    )
    p2 = _paper_page(2, [{"number": 36, "section": "七选五", "type": "single_choice", "stem": "36"}])
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {}, task="paper")
    assert result["questions"][0]["material_id"] == "M1"
    assert result["questions"][1]["material_id"] is None


def test_paper_material_open_stops_on_question_number_gap():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [24], "material": "阅读文章", "section": "阅读"},
            {"number": 24, "section": "阅读", "type": "single_choice", "stem": "24"},
        ],
    )
    p2 = _paper_page(2, [{"number": 26, "section": "阅读", "type": "single_choice", "stem": "26"}])
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {}, task="paper")
    assert result["questions"][1]["material_id"] is None


def test_paper_explicit_material_for_corrects_open_material_claim():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material_for": [24], "material": "旧材料", "section": "阅读"},
            {"number": 24, "section": "阅读", "type": "single_choice", "stem": "24"},
        ],
    )
    p2 = _paper_page(
        2,
        [
            {"number": 25, "section": "阅读", "type": "single_choice", "stem": "25"},
            {"kind": "material", "material_for": [25, 26], "material": "新材料", "section": "阅读"},
            {"number": 26, "section": "阅读", "type": "single_choice", "stem": "26"},
        ],
    )
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {}, task="paper")
    by_no = {q["number"]: q["material_id"] for q in result["questions"]}
    assert by_no[24] == "M1" and by_no[25] == by_no[26] == "M2"
    assert result["materials"][0]["material_for"] == [24]


def test_paper_filters_section_instructions_but_keeps_real_materials():
    raw = [
        {"kind": "material", "material": "二、多选题（本题共 3 小题，每小题 6 分，共 18 分。在每小题给出的选项中，有多项符合题目要求。）"},
        {"kind": "material", "material": "第二部分 阅读（共两节，满分 50 分）第一节（共 15 小题）阅读下列短文，从每题所给的 A、B、C、D 四个选项中选出最佳选项。"},
        {"kind": "material", "material": "阅读下面的文字，完成 1~3 题。\n材料一：春天来了，河水开始解冻，村庄里传来鸟鸣。"},
        {"kind": "material", "material": "二、多选题（本题共 3 小题）[图]" , "figures": [{"box_2d": [100, 100, 300, 300]}]},
    ]
    items = ex.items_from_model_text(json.dumps(raw, ensure_ascii=False), page=1, task="paper")
    assert len(items) == 2
    assert items[0]["material"].startswith("阅读下面的文字")
    assert items[1]["figures"]


def test_paper_material_continuation_after_unread_page_is_dropped():
    p1 = _paper_page(1, [{"kind": "material", "material_for": [1], "material": "甲"}])
    p3 = _paper_page(
        3,
        [
            {"kind": "material", "continued": True, "material": "不知道接谁"},
            {"number": 2, "type": "single_choice", "stem": "乙"},
        ],
    )
    result = ex._finish("pages", [p1, [], p3], [{"ok": True}, {"ok": False}, {"ok": True}], [], "", {}, {})
    assert [m["material"] for m in result["materials"]] == ["甲"]


def test_question_tail_marked_as_continued_material_lands_in_that_question():
    # edu-core#3627 枫溪物理 7：页顶「在机翼材料中的波速为…是（ ）」和 A–D 被标成续写的材料，3 次读 3 次，原来整段丢掉
    p2 = _paper_page(
        2,
        [
            {"kind": "material", "continued": True, "material": "A．动量守恒\nB．动量不守恒"},
            {"number": 6, "type": "single_choice", "stem": "流量大小可能为（ ）"},
            {"number": 7, "type": "single_choice", "stem": "已知超声波", "figures": [{"box_2d": [740, 520, 830, 720]}]},
        ],
    )
    p3 = _paper_page(
        3,
        [
            {"kind": "material", "continued": True, "material": "在机翼材料中的波速为 6300 m/s，下列选项正确的是（ ）\nA．振动减弱\nB．振动加强"},
            {"number": 8, "type": "multi_choice", "stem": "每一级台阶"},
        ],
    )
    p1 = _paper_page(1, [{"number": 4, "type": "single_choice", "stem": "此系统（ ）"}])
    result = ex._finish("pages", [p1, p2, p3], [{"ok": True}] * 3, [], "", {}, {})
    by_no = {q["number"]: q for q in result["questions"]}
    assert by_no[4]["stem"] == "此系统（ ）\nA．动量守恒\nB．动量不守恒" and by_no[4]["on_pages"] == [1, 2]
    assert by_no[7]["stem"].startswith("已知超声波\n在机翼材料中的波速为 6300 m/s")
    assert by_no[7]["stem"].endswith("B．振动加强") and by_no[7]["on_pages"] == [2, 3]
    assert by_no[7]["type"] == "single_choice" and by_no[8]["stem"] == "每一级台阶"
    assert result["materials"] == []


def test_continued_material_after_a_question_goes_to_the_question_not_the_older_material():
    p1 = _paper_page(
        1,
        [
            {"kind": "material", "material": "阅读材料"},
            {"number": 1, "type": "single_choice", "stem": "下列说法正确的是（ ）"},
        ],
    )
    p2 = _paper_page(2, [{"kind": "material", "continued": True, "material": "A．甲\nB．乙"}])
    result = ex._finish("pages", [p1, p2], [{"ok": True}] * 2, [], "", {}, {})
    assert [m["material"] for m in result["materials"]] == ["阅读材料"]
    assert result["questions"][0]["stem"] == "下列说法正确的是（ ）\nA．甲\nB．乙"


def test_paper_text_read_has_no_figure_boxes_and_no_default_options():
    raw = '[{"number": 3, "type": "single_choice", "stem": "[图1] 如图", "figures": [{"box": [1,2,300,400]}]}]'
    (item,) = ex.items_from_model_text(raw, page=None, task="paper")
    assert item["figures"] == [] and item["options_count"] is None
    assert item["stem"] == "[图1] 如图"


def test_paper_page_top_continuation_appends_stem_and_figures():
    p1 = ex.items_from_model_text(
        '[{"number": 15, "type": "short_answer", "stem": "如图，在三棱锥中", "figures": [{"box": [600,700,900,950]}]}]',
        page=1,
        task="paper",
    )
    p2 = ex.items_from_model_text(
        '[{"number": 0, "continued": true, "stem": "(2)求距离", "figures": [{"box": [100,0,400,200]}]},'
        ' {"number": 16, "type": "short_answer", "stem": "某公司"}]',
        page=2,
        task="paper",
    )
    merged = ex.merge_items(ex.attach_continued([p1, p2]))
    q15 = merged[0]
    assert q15["stem"] == "如图，在三棱锥中\n(2)求距离"
    assert [f["page"] for f in q15["figures"]] == [1, 2]
    assert merged[1]["number"] == 16


def test_answers_keep_analysis_apart_from_rubric():
    raw = '[{"number": 17, "type": "short_answer", "answer": "(1)略", "analysis": "由题意……", "rubric": "写出公式 2 分"}]'
    (item,) = ex.items_from_model_text(raw, page=None, task="answers")
    assert item["analysis"] == "由题意……" and item["rubric"] == "写出公式 2 分"
    assert item["stem"] == "" and item["figures"] == [] and item["material_id"] is None


def test_route_reads_a_16_page_paper(client: TestClient, monkeypatch):
    calls: list = []
    responses = {
        n: json.dumps([{"number": n, "type": "short_answer", "score": 5, "stem": f"第{n}题"}])
        for n in range(1, 17)
    }
    monkeypatch.setattr(ex, "model_complete", _stub(responses, calls))
    res = client.post(
        "/v1/exam/answer-extract",
        json={"task": "paper", "pages": [_page_in(n) for n in range(1, 17)]},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert [p["page"] for p in body["pages"]] == list(range(1, 17))
    assert [q["stem"] for q in body["questions"]] == [f"第{n}题" for n in range(1, 17)]
    # one model call per page: a 16-page paper costs 16 calls
    assert len(calls) == 16


def test_route_takes_a_54_page_lecture_deck_and_stops_at_60(client: TestClient, monkeypatch):
    """edu-core#3164：讲评课件 PDF 54 页、第 21 题在第 48 页；24 页上限只读到选择题。"""
    calls: list = []
    monkeypatch.setattr(ex, "model_complete", _stub({48: json.dumps([{"number": 21, "type": "short_answer", "score": 12}])}, calls))
    res = client.post(
        "/v1/exam/answer-extract",
        json={"task": "paper", "pages": [_page_in(n) for n in range(1, 55)]},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    assert [q["number"] for q in res.json()["questions"]] == [21]
    res = client.post(
        "/v1/exam/answer-extract",
        json={"task": "paper", "pages": [_page_in(n) for n in range(1, 62)]},
        headers=_headers(),
    )
    assert res.status_code == 422


def _solve_item(n: int, answer: str, analysis: str = "") -> dict:
    return {"number": n, "type": "single_choice", "options_count": 4, "answer": answer, "analysis": analysis}


@pytest.mark.asyncio
async def test_solve_answers_each_question_only_on_its_own_page():
    """edu-core#3157 现网：第 1 页先到、替第 9 题瞎答（解析写「不在本页」），第 3 页才是真答案。
    题号表带 pages= 时，第 1 页的第 9 题直接丢掉，最后用第 3 页的；只在别页的题不进本页题号表。"""
    responses = {
        1: json.dumps([_solve_item(1, "A", "由题意"), _solve_item(9, "D", "本题不在当前试卷页面中显示。")]),
        2: json.dumps([_solve_item(9, "C", "也不在本页")]),
        3: json.dumps([_solve_item(9, "B", "由正弦定理")]),
    }
    calls: list = []
    roster = "1 single_choice options=4 pages=1\n9 single_choice options=4 pages=3"
    result = await ex.extract_pages(
        [_page(1), _page(2), _page(3)], task="solve", roster=roster, complete=_stub(responses, calls)
    )
    by_no = {q["number"]: q for q in result["questions"]}
    assert by_no[9]["answer"] == "B"
    assert "不在" not in by_no[9]["analysis"] and by_no[9]["analysis"] == "由正弦定理"
    assert by_no[1]["answer"] == "A"
    assert len(calls) == 2, "第 2 页没有题，不调模型"
    asked = {int(base64.b64decode(next(p for p in m[-1]["content"] if p["type"] == "image")["data_b64"]).decode()): m[-1]["content"][0]["text"] for m in calls}
    assert "1 single_choice options=4" in asked[1] and "9 single_choice" not in asked[1]
    assert "9 single_choice options=4" in asked[3] and "1 single_choice" not in asked[3]
    assert "pages=" not in asked[1] + asked[3], "页号标记不发给模型"
    assert {r["page"]: r.get("skipped") for r in result["pages"]}[2] is True


@pytest.mark.asyncio
async def test_solve_roster_without_pages_asks_every_page_as_before():
    calls: list = []
    result = await ex.extract_pages(
        [_page(1), _page(2)],
        task="solve",
        roster="1 single_choice options=4\n2 single_choice options=4",
        complete=_stub({1: json.dumps([_solve_item(1, "A")]), 2: json.dumps([_solve_item(2, "B")])}, calls),
    )
    assert len(calls) == 2
    assert [q["answer"] for q in result["questions"]] == ["A", "B"]


@pytest.mark.asyncio
async def test_paper_read_reports_every_page_a_question_sits_on():
    page1 = [{"number": 17, "type": "short_answer", "answer": "", "stem": "如图……(1) 求", "sub_count": 1}]
    page2 = [{"number": 0, "type": "short_answer", "answer": "", "stem": "(2) 求", "continued": True}]
    result = await ex.extract_pages(
        [_page(1), _page(2)], task="paper", complete=_stub({1: json.dumps(page1), 2: json.dumps(page2)})
    )
    assert result["questions"][0]["on_pages"] == [1, 2]


def test_roster_page_helpers():
    roster = "1 single_choice options=4 pages=1\n14 short_answer 小问=(1)(2) pages=2,3\n20 fill_blank"
    assert ex.roster_pages(roster) == {1: {1}, 14: {2, 3}}
    assert ex.roster_for_page(roster, 3) == "14 short_answer 小问=(1)(2)\n20 fill_blank"
    assert ex.roster_for_page(roster, 1) == "1 single_choice options=4\n20 fill_blank"


def test_route_bills_each_task_on_the_same_pages(client: TestClient, monkeypatch, tmp_path):
    """同一份页图先 paper 再 solve：两次各记一笔，不能共用一个幂等键（edu-core#3157 现网只记了 paper）。"""
    monkeypatch.setattr(ex, "model_complete", _stub(json.dumps([_solve_item(1, "A")])))
    for task, roster in (("paper", ""), ("solve", "1 single_choice options=4")):
        res = client.post(
            "/v1/exam/answer-extract",
            json={"pages": [_page_in(1)], "task": task, "roster": roster},
            headers=_headers(),
        )
        assert res.status_code == 200, res.text
    again = client.post(
        "/v1/exam/answer-extract",
        json={"pages": [_page_in(1)], "task": "solve", "roster": "1 single_choice options=4"},
        headers=_headers(),
    )
    assert again.status_code == 200
    rows = _usage_rows(tmp_path)
    assert len({r["idempotency_key"] for r in rows}) == 3, "每次请求各记一笔：同一请求重发也是又花了一次（edu-core#4331）"


@pytest.mark.asyncio
async def test_text_read_strips_roster_page_tags() -> None:
    calls: list = []
    complete = _stub('[{"number": 9, "type": "short_answer", "answer": "x"}]', calls)
    await ex.extract_text("9. 求证", task="solve", roster="9 short_answer pages=3", complete=complete)
    sent = calls[0][-1]["content"]
    assert "pages=" not in sent
    assert "9 short_answer" in sent


@pytest.mark.asyncio
async def test_solve_warns_when_a_paged_question_comes_back_empty() -> None:
    # paper read put 9 on page 2 but its stem is on page 3: page 2 does not answer it,
    # page 3's answer is filtered off → no answer, and the teacher is told
    pages = [_page(1), _page(2), _page(3)]
    complete = _stub(
        {
            1: json.dumps([_solve_item(1, "A", "由题意")]),
            2: "[]",
            3: json.dumps([_solve_item(1, "A"), _solve_item(9, "B", "由正弦定理")]),
        }
    )
    roster = "1 single_choice options=4 pages=1,3\n9 single_choice options=4 pages=2"
    result = await ex.extract_pages(pages, task="solve", roster=roster, complete=complete)
    assert [q["number"] for q in result["questions"]] == [1]
    assert "第 9 题按所在页没做出答案，请老师核对或手动填" in result["warnings"]

    # nothing answered at all: an empty result with the line, not a failed read
    only = await ex.extract_pages(pages, task="solve", roster="9 single_choice options=4 pages=2", complete=complete)
    assert only["questions"] == []
    assert only["warnings"] == ["第 9 题按所在页没做出答案，请老师核对或手动填"]


# --------------------------------------------------------------------------- structure whole paper (edu-core#3164)


def _whole_stub(whole, per_page: dict | None = None, calls: list | None = None):
    """Whole-paper call = several images in one message; per-page calls answer from per_page[page]."""

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None):
        parts = messages[-1]["content"]
        images = [p for p in parts if p.get("type") == "image"]
        if model_out is not None:
            model_out["model"] = "stub-model"
        if len(images) > 1:
            calls.append(("whole", [p["text"] for p in parts if p.get("type") == "text"]))
            if isinstance(whole, BaseException):
                raise whole
            return whole
        page = int(base64.b64decode(images[0]["data_b64"]).decode())
        calls.append(("page", page))
        return (per_page or {}).get(page, "[]")

    return complete


@pytest.mark.asyncio
async def test_structure_reads_whole_paper_in_one_call_so_section_rules_cross_pages():
    calls: list = []
    whole = json.dumps(
        [{"number": n, "type": "single_choice", "options_count": 4, "score": 2, "page": 1 + n // 7} for n in range(1, 13)]
        + [{"number": n, "type": "multi_choice", "options_count": 4, "score": 4, "page": 2} for n in range(13, 16)]
        + [{"number": 16, "type": "multi_choice", "options_count": 4, "score": 4, "pages": [2, 3]}]
    )
    result = await ex.extract_pages(
        [_page(1), _page(2), _page(3)], task="structure", complete=_whole_stub(whole, calls=calls)
    )
    assert [c[0] for c in calls] == ["whole"], "one call for the whole paper"
    texts = calls[0][1]
    assert "大题标题里写的规则管到下一个大题标题为止" in texts[0]
    assert texts[1:] == ["第 1 页", "第 2 页", "第 3 页"]
    by_no = {q["number"]: q for q in result["questions"]}
    assert sorted(by_no) == list(range(1, 17))
    assert by_no[14]["type"] == "multi_choice" and by_no[14]["score"] == 4
    assert [p["ok"] for p in result["pages"]] == [True, True, True]
    assert result["mode"] == "pages"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "whole",
    [
        RuntimeError("upstream 503"),
        RuntimeError("prompt_blocked: SAFETY"),
        "[]",
        "不是 JSON",
        # partial: 1–12 back, 大题 13–21 lost (16:3x live) → per page
        json.dumps([{"number": n, "type": "single_choice", "score": 2, "page": 1} for n in range(1, 13)]),
        # a gap in the middle
        json.dumps([{"number": n, "type": "single_choice", "score": 2, "page": 2} for n in (1, 2, 4)]),
        # numbers run through but nothing on the last page
        json.dumps([{"number": n, "type": "single_choice", "score": 2, "page": 1} for n in (1, 2)]),
    ],
)
async def test_structure_whole_read_failure_falls_back_to_per_page(whole):
    calls: list = []
    per_page = {
        1: json.dumps([{"number": 1, "type": "single_choice", "options_count": 4, "score": 2}]),
        2: json.dumps([{"number": 2, "type": "short_answer", "score": 10}]),
    }
    result = await ex.extract_pages(
        [_page(1), _page(2)], task="structure", complete=_whole_stub(whole, per_page, calls), concurrency=1
    )
    kinds = [c[0] for c in calls]
    assert kinds[-2:] == ["page", "page"] and kinds.count("whole") >= 1
    assert [q["number"] for q in result["questions"]] == [1, 2]


@pytest.mark.asyncio
async def test_only_structure_reads_whole_paper():
    calls: list = []
    per_page = {1: json.dumps([{"number": 1, "type": "single_choice", "answer": "C"}]), 2: "[]"}
    await ex.extract_pages([_page(1), _page(2)], task="answers", complete=_whole_stub("[]", per_page, calls))
    assert sorted(c[0] for c in calls) == ["page", "page"]
    calls.clear()
    await ex.extract_pages([_page(1)], task="structure", complete=_whole_stub("[]", per_page, calls))
    assert calls == [("page", 1)], "a one-page paper is one call either way"


@pytest.mark.asyncio
async def test_solve_page_sees_the_next_page_for_a_question_that_runs_over() -> None:
    # 一模定稿 5: stem + A/B at the foot of page 1, C/D on page 2 — page 1 is asked with
    # page 2 riding along; the last page has no next page; structure / paper stay one image
    calls: list = []

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        content = messages[-1]["content"]
        imgs = [int(base64.b64decode(p["data_b64"]).decode()) for p in content if p["type"] == "image"]
        calls.append((imgs, content[0]["text"]))
        if imgs[0] == 1:
            return json.dumps([_solve_item(5, "C", "连下一页读全选项")])
        return json.dumps([_solve_item(9, "B")])

    pages = [_page(1), _page(2), _page(3)]
    roster = "5 single_choice options=4 pages=1\n9 single_choice options=4 pages=3"
    result = await ex.extract_pages(pages, task="solve", roster=roster, complete=complete)
    assert {q["number"]: q["answer"] for q in result["questions"]} == {5: "C", 9: "B"}
    assert sorted(c[0] for c in calls) == [[1, 2], [3]], "第 2 页没题不调；第 3 页是最后一页"
    assert "下一页起头的新题不要做" in calls[0][1]

    calls.clear()
    await ex.extract_pages(pages, task="paper", complete=complete)
    assert all(len(c[0]) == 1 for c in calls)


async def test_page_lost_to_an_upstream_burst_is_read_once_more_after_a_pause() -> None:
    # edu-core#3164: Vertex 429 outlasted the door's sends on page 3 of a solve and three answers
    # were lost; the page gets one more go after a pause, a page failing twice stays reported
    seen: list = []
    pauses: list = []

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        content = messages[-1]["content"]
        number = int(base64.b64decode(content[1]["data_b64"]).decode())
        seen.append(number)
        if number == 3 or (number == 2 and seen.count(2) == 1):
            raise RuntimeError("upstream 429 Resource exhausted")
        return json.dumps([_solve_item(number, "A")])

    async def pause(seconds):
        pauses.append(seconds)

    pages = [_page(1), _page(2), _page(3)]
    result = await ex.extract_pages(pages, task="paper", complete=complete, sleep=pause)
    assert sorted(seen) == [1, 2, 2, 3, 3]
    assert len(pauses) == 1
    assert [r["ok"] for r in result["pages"]] == [True, True, False]

    seen.clear()
    pauses.clear()

    async def fine(messages, **_):
        number = int(base64.b64decode(messages[-1]["content"][1]["data_b64"]).decode())
        seen.append(number)
        return json.dumps([_solve_item(number, "A")])

    await ex.extract_pages(pages, task="paper", complete=fine, sleep=pause)
    assert pauses == [] and sorted(seen) == [1, 2, 3]


# ---------------------------------------------------------------- structure vote (edu-core#3164)


def _structure_rows(q18_subs: int) -> str:
    rows = [{"number": i, "type": "single_choice", "options_count": 4, "score": 2} for i in range(1, 17)]
    rows.append(
        {
            "number": 18,
            "type": "short_answer",
            "score": 11,
            "sub_count": q18_subs,
            "subs": [{"sub": f"({k})", "score": None} for k in range(1, q18_subs + 1)],
        }
    )
    return json.dumps(rows)


def _seq_stub(responses: list[str], calls: list):
    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        calls.append(messages)
        if model_out is not None:
            model_out["model"] = "stub-model"
        if usage_out is not None:
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                usage_out[k] = usage_out.get(k, 0) + {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}[k]
        return responses[min(len(calls), len(responses)) - 1]

    return complete


def _q(result, number):
    return next(q for q in result["questions"] if q["number"] == number)


@pytest.mark.asyncio
async def test_structure_from_text_is_read_twice_and_agreeing_reads_go_out_as_they_are():
    calls: list = []
    result = await ex.extract_text(
        "18.（1）…（2）①②③", task="structure", complete=_seq_stub([_structure_rows(2)], calls)
    )
    assert len(calls) == 2
    assert _q(result, 18)["sub_count"] == 2
    assert result["votes"] == 2
    assert result["usage"]["total_tokens"] == 30  # both reads billed
    assert not any("几次读得不一样" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_structure_reads_that_disagree_get_a_third_and_the_majority_wins():
    # 一模定稿 18 题：（2）里的①②③ 是填空不是小问，同一文本有一次读成 3 问
    calls: list = []
    result = await ex.extract_text(
        "卷",
        task="structure",
        complete=_seq_stub([_structure_rows(3), _structure_rows(2), _structure_rows(2)], calls),
    )
    assert len(calls) == 3
    assert _q(result, 18)["sub_count"] == 2
    assert len(result["questions"]) == 17
    assert result["votes"] == 3
    assert not any("几次读得不一样" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_structure_with_no_majority_keeps_the_first_read_and_asks_the_teacher():
    calls: list = []
    result = await ex.extract_text(
        "卷",
        task="structure",
        complete=_seq_stub([_structure_rows(2), _structure_rows(3), _structure_rows(4)], calls),
    )
    assert _q(result, 18)["sub_count"] == 2
    assert any(w.startswith("第 18 题结构几次读得不一样") for w in result["warnings"])


@pytest.mark.asyncio
async def test_structure_question_seen_by_one_read_of_three_is_dropped():
    extra = json.loads(_structure_rows(2)) + [{"number": 19, "type": "short_answer", "score": 12, "sub_count": 2}]
    calls: list = []
    result = await ex.extract_text(
        "卷",
        task="structure",
        complete=_seq_stub([json.dumps(extra), _structure_rows(2), _structure_rows(2)], calls),
    )
    assert [q["number"] for q in result["questions"]][-1] == 18
    assert "第 19 题只有一次读到，没排进卡，请老师核对卷上有没有这题" in result["warnings"]


@pytest.mark.asyncio
async def test_structure_one_failed_read_uses_the_other(monkeypatch):
    calls: list = []
    result = await ex.extract_text(
        "卷", task="structure", complete=_seq_stub(["【错误】模型不可用：x", _structure_rows(2)], calls)
    )
    assert _q(result, 18)["sub_count"] == 2
    monkeypatch.setenv("PICO_EXAM_STRUCTURE_VOTES", "1")
    calls2: list = []
    await ex.extract_text("卷", task="structure", complete=_seq_stub([_structure_rows(2)], calls2))
    assert len(calls2) == 1


@pytest.mark.asyncio
async def test_answers_task_from_text_is_still_read_once():
    calls: list = []
    await ex.extract_text("1. C", complete=_seq_stub([json.dumps(_gold_items())], calls))
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_structure_stray_sub_count_on_a_choice_question_is_not_a_disagreement():
    # 现网 10-15 20:50：一遍给 2、10、13 题（带图的选择题）写了 sub_count 3，卡上照样是 ABCD
    stray = json.loads(_structure_rows(2))
    stray[1]["sub_count"] = 3
    calls: list = []
    result = await ex.extract_text(
        "卷", task="structure", complete=_seq_stub([json.dumps(stray), _structure_rows(2)], calls)
    )
    assert len(calls) == 2
    assert result["votes"] == 2


# --------------------------------------------------------------------------- edu-core#3164 一次修完


def test_route_page_text_reaches_the_read(client: TestClient, monkeypatch):
    seen: list = []

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        seen.append([p.get("text", "") for p in messages[-1]["content"] if p["type"] == "text"])
        return json.dumps(_gold_items()[:1])

    monkeypatch.setattr(ex, "model_complete", complete)
    res = client.post(
        "/v1/exam/answer-extract",
        json={"pages": [{**_page_in(1), "text": "1．下列叙述正确的是"}, _page_in(2)]},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text
    texts = sorted(seen, key=len)
    assert len(texts[0]) == 1, "没有文字层的页只有提示一段"
    assert texts[1][1].startswith(ex.PAGE_TEXT_HEAD) and texts[1][1].endswith("1．下列叙述正确的是")


def test_split_halves_carry_their_span_on_the_page():
    halves = ex.split_page_image("image/png", _ink_page(_BANDS)["data_b64"])
    assert [(h["y0"], h["y1"]) for h in halves] == [(0, 500), (500, 1000)]


@pytest.mark.asyncio
async def test_blocked_half_falls_back_to_the_page_text_layer():
    """一模 5：整页、下半页都被拦，16–18 题干全丢；文字层读出来补上，图框按整页换算。"""
    calls: list = []
    texts: list = []
    top = json.dumps([
        {"number": 16, "type": "multi_choice", "stem": "脆性X综合征…表型", "options_count": 4,
         "figures": [{"box_2d": [100, 10, 500, 90]}]},
    ])
    inner = _halves_stub(top, RuntimeError(_BLOCKED), calls)
    from_text = json.dumps([
        {"number": 16, "type": "multi_choice", "stem": "（不该覆盖）", "answer": "BC", "options_count": 4},
        {"number": 17, "type": "short_answer", "stem": "我国科学家将ATP合成酶…", "score": 11,
         "figures": [{"box_2d": [1, 1, 900, 900]}]},
    ])

    async def complete(messages, **kw):
        content = messages[-1]["content"]
        texts.append([p["text"] for p in content if p["type"] == "text"])
        if not any(p["type"] == "image" for p in content):
            calls.append("text")
            return from_text
        return await inner(messages, **kw)

    page = {**_ink_page(_BANDS), "text": "16．脆性X综合征……\n17．（11分）我国科学家将ATP合成酶……"}
    result = await ex.extract_pages([page], task="paper", complete=complete)
    assert calls == [300, 300, 300, "top", "bottom", "text"]
    assert texts[0][-1].startswith(ex.PAGE_TEXT_HEAD), "整页读带文字层"
    assert not any(t.startswith(ex.PAGE_TEXT_HEAD) for t in texts[3] + texts[4]), "半页不带整页的字"
    assert texts[5][-1].startswith(ex.PAGE_TEXT_ONLY_HEAD)
    by_no = {q["number"]: q for q in result["questions"]}
    assert by_no[16]["stem"] == "脆性X综合征…表型" and by_no[16]["answer"] == "BC"
    assert by_no[16]["figures"] == [{"page": 2, "box": [10, 50, 90, 250]}], "上半页框按整页换算"
    assert by_no[17]["stem"].startswith("我国科学家") and by_no[17]["figures"] == []
    assert result["pages"] == [
        {"page": 2, "ok": True, "count": 2, "error": None, "safety": True, "text_only": True}
    ]
    assert not any("切成两半" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_bottom_half_figure_boxes_map_back_to_the_page():
    calls: list = []
    bottom = json.dumps([{"number": 18, "type": "short_answer", "figures": [{"box_2d": [100, 10, 500, 90]}]}])
    result = await ex.extract_pages([_ink_page(_BANDS)], task="paper", complete=_halves_stub("[]", bottom, calls))
    assert result["questions"][0]["figures"] == [{"page": 2, "box": [10, 550, 90, 750]}]


def test_solve_merge_keeps_one_solution_per_question():
    def item(n, subs, analysis, rubric):
        return {
            "number": n, "type": "short_answer", "answer": "", "rubric": rubric, "analysis": analysis,
            "stem": "", "score": None, "options_count": None, "sub_count": 1, "section": None,
            "subs": [{"sub": k, "answer": a, "score": None} for k, a in subs], "has_figure": False,
            "blanks": [], "figures": [], "uncertain": False, "source": {"page": 1, "quote": ""},
        }

    page4 = [item(10, [], "从图中可以看出…C项错误", ""), item(17, [(1, "甲"), (2, "乙")], "（1）（2）解析", "（1）2分")]
    page5 = [item(10, [], "由题图可知…C项错误", ""), item(17, [(1, "甲"), (2, "乙"), (3, "丙")], "（3）解析", "（3）2分")]
    for n, p in ((4, page4), (5, page5)):
        for i in p:
            i["source"]["page"] = n
    merged = {q["number"]: q for q in ex.merge_items([page4, page5], solve=True)}
    assert merged[10]["analysis"] == "从图中可以看出…C项错误", "同一题第二份解答不再接上"
    assert merged[17]["analysis"] == "（1）（2）解析\n（3）解析", "后页答了新小问才接上"
    assert merged[17]["rubric"] == "（1）2分\n（3）2分"
    plain = {q["number"]: q for q in ex.merge_items([page4, page5])}
    assert plain[10]["analysis"].count("C项错误") == 2, "读卷（续页）照旧接上"


def test_whole_answer_fills_blank_subs():
    q = ex.normalize_item(
        {"number": 18, "type": "short_answer", "answer": "（1）河虾 （2）①耐受性高②循环、整体",
         "subs": [{"sub": 1, "answer": ""}, {"sub": 2, "answer": ""}]},
        page=6, task="solve",
    )
    assert [s["answer"] for s in q["subs"]] == ["河虾", "①耐受性高②循环、整体"]
    assert ex.split_by_sub_marks("f(5) 无小问") == {}


@pytest.mark.asyncio
async def test_solve_thinks_and_flags_analysis_that_picks_other_letters(monkeypatch):
    monkeypatch.delenv("PICO_EXAM_EXTRACT_SOLVE_EFFORT", raising=False)
    thinking: list = []

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        thinking_seen.append(thinking)
        return json.dumps([
            {"number": 12, "type": "single_choice", "options_count": 4, "answer": "D",
             "analysis": "……因此G基因导入的位置是细胞质中，故选A"},
            {"number": 14, "type": "multi_choice", "options_count": 4, "answer": "CB", "analysis": "……故选 B、C"},
        ])

    thinking_seen = thinking
    result = await ex.extract_pages([_page(1)], task="solve", roster="12 single_choice\n14 multi_choice", complete=complete)
    assert thinking == [True], "做题开推理"
    by_no = {q["number"]: q for q in result["questions"]}
    assert by_no[12]["uncertain"] is True and by_no[14]["uncertain"] is False
    assert "第 12 题解析结论是 A、答案写的是 D，请老师核对" in result["warnings"]
    assert not any("第 14 题" in w for w in result["warnings"])

    thinking.clear()
    await ex.extract_pages([_page(1)], task="paper", complete=complete)
    assert thinking == [False], "读卷不开推理"
    assert ex.task_thinking("structure", False) is False


def test_page_text_over_cap_is_truncated_not_rejected() -> None:
    from app.exam_answer_extract import MAX_PAGE_TEXT_CHARS, PageIn

    page = PageIn(**{**_page_in(1), "text": "字" * (MAX_PAGE_TEXT_CHARS + 500)})
    assert len(page.text) == MAX_PAGE_TEXT_CHARS
    assert PageIn(**_page_in(1)).text is None


@pytest.mark.asyncio
async def test_solve_page_reads_again_without_thinking_when_thinking_runs_out(monkeypatch) -> None:
    # 推理不封顶：一页推爆输出上限（答案截断）或超时，这页不推理再读一次，不丢题（edu-core#3164 一模 20、21）
    monkeypatch.delenv("PICO_EXAM_EXTRACT_SOLVE_EFFORT", raising=False)
    seen: list = []
    full = json.dumps([_solve_item(20, "aBm"), _solve_item(21, "两条带")], ensure_ascii=False)

    def stub(first):
        async def complete(messages, *, thinking=None, usage_out=None, model_out=None):
            image = next(p for p in messages[-1]["content"] if p.get("type") == "image")
            page = int(base64.b64decode(image["data_b64"]).decode())
            seen.append((page, thinking))
            if thinking:
                if isinstance(first, BaseException):
                    raise first
                return first
            return full

        return complete

    roster = "20 short_answer pages=1\n21 short_answer pages=1"
    cut = '[{"number": 20, "type": "short_answer", "answer": "aB'
    result = await ex.extract_pages([_page(1)], task="solve", roster=roster, complete=stub(cut))
    assert seen == [(1, True), (1, False)]
    assert [q["number"] for q in result["questions"]] == [20, 21]
    assert "第 1 页没用推理做题，AI 答案请重点核对" in result["warnings"]

    seen.clear()
    result = await ex.extract_pages([_page(1)], task="solve", roster=roster, complete=stub(TimeoutError()))
    assert seen == [(1, True), (1, False)], "超时只推一次，不按 3 次重试推"
    assert [q["number"] for q in result["questions"]] == [20, 21]

    # 推理把思路写进正文、没有 JSON：同样退回
    seen.clear()
    result = await ex.extract_pages([_page(1)], task="solve", roster=roster, complete=stub("注意看：PSY 变成了上游基因！"))
    assert seen == [(1, True), (1, False)]

    # 推成了就不再读，也不提示
    seen.clear()
    result = await ex.extract_pages([_page(1)], task="solve", roster=roster, complete=stub(full))
    assert seen == [(1, True)]
    assert not any("没用推理" in w for w in result["warnings"])


def test_thinking_adds_output_headroom(monkeypatch) -> None:
    monkeypatch.delenv("PICO_EXAM_EXTRACT_THINK_TOKENS", raising=False)
    assert ex.think_tokens() == 16_000
    monkeypatch.setenv("PICO_EXAM_EXTRACT_THINK_TOKENS", "24000")
    assert ex.think_tokens() == 24_000


@pytest.mark.asyncio
async def test_hedged_sends_a_copy_when_the_first_call_stalls_and_takes_the_first_answer():
    """edu-core#3164: a 489-token page sat 236 s at the relay; the same page re-sent took 7 s."""
    calls: list[int] = []

    async def make() -> str:
        calls.append(len(calls))
        if len(calls) == 1:
            await asyncio.sleep(5)
            return "slow"
        return "fast"

    assert await ex.hedged(make, after=0.05) == "fast"
    assert calls == [0, 1]

    calls.clear()

    async def quick() -> str:
        calls.append(len(calls))
        return "once"

    assert await ex.hedged(quick, after=1) == "once"
    assert calls == [0]


@pytest.mark.asyncio
async def test_hedged_copy_waits_for_its_slot_and_both_failing_raises_the_first_error():
    slot = asyncio.Semaphore(1)
    await slot.acquire()
    n = [0]

    async def make() -> str:
        n[0] += 1
        if n[0] == 1:
            await asyncio.sleep(0.2)
            raise RuntimeError("first")
        raise RuntimeError("second")

    with pytest.raises(RuntimeError, match="first"):
        await ex.hedged(make, after=0.05, slot=slot)
    assert n[0] == 1  # the copy never got a slot


@pytest.mark.asyncio
async def test_stalled_page_read_is_hedged_inside_extract_pages(monkeypatch):
    monkeypatch.setenv("PICO_EXAM_EXTRACT_HEDGE_SECONDS", "0.05")
    sent: dict[int, int] = {}

    async def complete(messages, **_):
        img = next(p for p in messages[-1]["content"] if p["type"] == "image")
        page = int(base64.b64decode(img["data_b64"]).decode())
        sent[page] = sent.get(page, 0) + 1
        if page == 2 and sent[page] == 1:
            await asyncio.sleep(30)
        return json.dumps([{"number": page, "type": "single_choice", "answer": "A"}])

    result = await asyncio.wait_for(ex.extract_pages([_page(1), _page(2)], complete=complete), timeout=5)
    assert [q["number"] for q in result["questions"]] == [1, 2]
    assert sent == {1: 1, 2: 2}


def _fake_brain(finish_reason: str, usage: dict, content: str = "[]"):
    from types import SimpleNamespace

    sent: list[dict] = []

    class _Completions:
        async def create(self, **kwargs):
            sent.append(kwargs)
            return SimpleNamespace(
                usage=usage,
                choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(content=content))],
            )

    async def call_once(_cfg, _purpose, fn, budget=None):
        return await fn()

    P = SimpleNamespace(
        uses_openai_responses_brain=lambda _cfg: False,
        _llm_client=lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
        thinking_extra_body=lambda _mid, thinking=None: {"reasoning_effort": "low"},
        call_once=call_once,
    )
    return P, sent


@pytest.mark.asyncio
async def test_thinking_that_eats_the_output_is_a_failed_read():
    """edu-core#3508: 15358 of 16000 spent thinking, JSON cut after question 4 — not a read to build on."""
    from dataclasses import dataclass

    @dataclass
    class _Cfg:
        model: str = "gemini-3.8-flash"

    cfg = _Cfg()
    P, _ = _fake_brain("length", {"completion_tokens": 15996, "completion_tokens_details": {"reasoning_tokens": 15358}}, '[{"number": 1')
    usage: dict = {}
    with pytest.raises(ex.ThinkingRanOut):
        await ex._complete_once(P, cfg, "gemini-3.8-flash", [], [0], budget=3, max_tokens=16000,
                                thinking=False, usage_out=usage)
    assert usage["reasoning_tokens"] == 15358, "spent tokens still billed"
    assert usage["calls"] == 1, "every upstream call is counted (edu-core#4331)"
    # a long answer that hits the cap without thinking is the continue loop's job, not a failure
    P, _ = _fake_brain("length", {"completion_tokens": 16000, "completion_tokens_details": {"reasoning_tokens": 0}}, '[{"number": 1')
    assert await ex._complete_once(P, cfg, "gemini-3.8-flash", [], [0], budget=3, max_tokens=16000,
                                   thinking=False, usage_out={}) == '[{"number": 1'
    P, _ = _fake_brain("stop", {"completion_tokens": 9000, "completion_tokens_details": {"reasoning_tokens": 8000}})
    assert await ex._complete_once(P, cfg, "gemini-3.8-flash", [], [0], budget=3, max_tokens=32000,
                                   thinking=True, usage_out={}) == "[]"


@pytest.mark.asyncio
async def test_structure_reads_that_ran_out_fail_instead_of_guessing():
    async def ran_out(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        raise ex.ThinkingRanOut("模型思考用完了输出上限")

    with pytest.raises(ex.ExtractError) as caught:
        await ex.extract_text("1. 题\n17.（24分）大题\n（1）……", task="structure", complete=ran_out)
    assert caught.value.code == "model.failed"


def test_thought_out_rule():
    assert ex.thought_out("length", {"reasoning_tokens": 8000, "completion_tokens": 16000}, 16000)
    assert not ex.thought_out("length", {"reasoning_tokens": 7999, "completion_tokens": 16000}, 16000)
    assert not ex.thought_out("stop", {"reasoning_tokens": 15000, "completion_tokens": 15500}, 16000)
    assert ex.thought_out("length", {"reasoning_tokens": 9000}, 16000), "no completion count → the cap"
    assert not ex.thought_out("length", {}, 16000)


@pytest.mark.asyncio
async def test_text_solve_that_ran_out_thinking_reads_again_without():
    seen: list = []

    async def complete(messages, *, thinking=None, usage_out=None, model_out=None, **_):
        seen.append(thinking)
        if thinking:
            raise ex.ThinkingRanOut("模型思考用完了输出上限")
        return json.dumps([_solve_item(1, "A")])

    result = await ex.extract_text("1. 题 A. 甲 B. 乙", task="solve", complete=complete)
    assert seen == [True, False]
    assert result["questions"][0]["answer"] == "A"


@pytest.mark.asyncio
@pytest.mark.parametrize("read_model", [None, "deepseek-flash"])
async def test_exam_read_body_on_the_wire_to_new_api(
    monkeypatch: pytest.MonkeyPatch, read_model: str | None
):
    """edu-core#3508: the exact JSON New API gets. New API drops reasoning_effort for gemini-3 and
    forwards only extra_body.google.thinking_config. Google's own OpenAI-compatible endpoint refuses
    both at once, and Gemini 2.5 has no thinking_level: a brain that skips New API or a 2.5 model
    must change thinking_extra_body (send only one of them) — this test says where."""
    import httpx
    from openai import AsyncOpenAI
    from pico_orchestrator import provider as P

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    if read_model is None:
        monkeypatch.delenv("PICO_EXAM_READ_MODEL", raising=False)
    else:
        monkeypatch.setenv("PICO_EXAM_READ_MODEL", read_model)
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": bodies[-1]["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "[]"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    client = AsyncOpenAI(api_key="sk-test", base_url="http://127.0.0.1:3000/v1",
                         http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(P, "_llm_client", lambda _cfg: client)

    async def call_once(_cfg, _purpose, fn, budget=None):
        return await fn()

    monkeypatch.setattr(P, "call_once", call_once)

    cfg = P.resolve_provider_for_model("pico-fast")
    assert cfg is not None
    assert P.resolve_model_id("pico-fast", cfg) == "gemini-3.8-flash"
    for thinking, level in ((False, "low"), (True, "high")):
        model_out: dict = {}
        await ex.model_complete(
            [{"role": "user", "content": "x"}], thinking=thinking, model_out=model_out
        )
        body = bodies[-1]
        assert body["model"] == model_out["model"] == (read_model or "gemini-3.8-flash")
        if read_model is None:
            assert body["reasoning_effort"] == level
            assert body["extra_body"] == {"google": {"thinking_config": {"thinking_level": level}}}
            assert "thinking" not in body and "google" not in body
        else:
            assert body["thinking"] == {"type": "enabled" if thinking else "disabled"}
            assert "reasoning_effort" not in body and "extra_body" not in body


# ---------------------------------------------------------------- edu-core#10720


def test_paper_new_material_blocks_continued_attach_and_backward_hang():
    """edu-core#10720: page 9 has Q66; page 10 starts a new non-continued material
    (no material_for) followed by number 0 continued=true -> never merge into Q66
    and never hang the new material onto the earlier Q66."""
    p9 = _paper_page(9, [{"number": 66, "type": "short_answer", "score": 15, "stem": "第一节 应用文"}])
    p10 = _paper_page(
        10,
        [
            {"kind": "material", "material": "第二节 续写故事正文"},
            {"number": 0, "continued": True, "type": "short_answer", "stem": "Paragraph 1: ...\nParagraph 2: ..."},
        ],
    )
    result = ex._finish("pages", [p9, p10], [{"ok": True}, {"ok": True}], [], "", {}, {}, task="paper")
    by_no = {q["number"]: q for q in result["questions"]}
    assert sorted(by_no) == [66]
    assert by_no[66]["stem"] == "第一节 应用文"
    assert by_no[66]["material_id"] is None
    assert len(result["materials"]) == 1
    assert result["materials"][0]["material_for"] == []
    assert "Paragraph 1" in result["materials"][0]["material"]

    # Cross-page: page 9 ends on a new material, page 10 starts with number 0 -> merged into that material
    p9_mat = _paper_page(
        9,
        [
            {"number": 66, "type": "short_answer", "score": 15, "stem": "第一节 应用文"},
            {"kind": "material", "material": "第二节 续写故事"},
        ],
    )
    p10_zero = _paper_page(10, [{"number": 0, "continued": True, "type": "short_answer", "stem": "Paragraph 1"}])
    cross = ex._finish("pages", [p9_mat, p10_zero], [{"ok": True}, {"ok": True}], [], "", {}, {}, task="paper")
    assert cross["questions"][0]["stem"] == "第一节 应用文"
    assert cross["questions"][0]["material_id"] is None
    assert cross["materials"][0]["material_for"] == []
    assert "Paragraph 1" in cross["materials"][0]["material"]

    # Multi-question passage split across pages where model mislabels page-top tail as number 0
    p3 = _paper_page(
        3,
        [
            {"number": 15, "type": "single_choice", "stem": "第15题"},
            {"kind": "material", "material": "阅读文章前半段"},
        ],
    )
    p4 = _paper_page(
        4,
        [
            {"number": 0, "continued": True, "type": "short_answer", "stem": "阅读文章后半段"},
            {"number": 16, "type": "single_choice", "stem": "第16题"},
        ],
    )
    passage = ex._finish("pages", [p3, p4], [{"ok": True}, {"ok": True}], [], "", {}, {}, task="paper")
    by_p = {q["number"]: q for q in passage["questions"]}
    assert by_p[15]["stem"] == "第15题" and by_p[15]["material_id"] is None
    assert by_p[16]["material_id"] == "M1"
    assert "阅读文章前半段" in passage["materials"][0]["material"]
    assert "阅读文章后半段" in passage["materials"][0]["material"]


def test_collect_materials_never_hangs_open_material_onto_prior_question():
    """Even if a later page mislabels an item with an earlier question number, an open
    material without material_for must only claim questions first seen after it."""
    p9 = _paper_page(9, [{"number": 66, "type": "short_answer", "stem": "第一节"}])
    p10 = _paper_page(
        10,
        [
            {"kind": "material", "material": "新材料"},
            {"number": 66, "type": "short_answer", "stem": "误标成 66"},
            {"number": 67, "type": "short_answer", "stem": "新题 67"},
        ],
    )
    questions = ex.merge_items([p9, p10])
    mats = ex.collect_materials([p9, p10], questions)
    by_no = {q["number"]: q for q in questions}
    assert mats[0]["material_for"] == [67]
    assert by_no[66]["material_id"] is None
    assert by_no[67]["material_id"] == "M1"


def test_gap_owner_survives_prior_material_but_not_same_page_new_material():
    """An unread page clears last_kind so _gap_owner still works after a page ending on material,
    but a new non-continued material on the current page still blocks number 0 after it."""
    p1 = _paper_page(1, [{"kind": "material", "material": "阅读甲"}, {"number": 14, "type": "single_choice", "stem": "A"}])
    p1_mat = _paper_page(1, [{"number": 14, "type": "single_choice", "stem": "A"}, {"kind": "material", "material": "阅读乙"}])
    p3_top = _paper_page(
        3,
        [
            {"number": 0, "continued": True, "type": "short_answer", "stem": "（3）续"},
            {"number": 18, "type": "short_answer", "stem": "（1）新题"},
        ],
    )
    got = ex.attach_continued([p1_mat, [], p3_top], [True, False, True], [14, 17, 18])
    assert [i["number"] for i in got[2]] == [17, 18]

    p3_after_mat = _paper_page(
        3,
        [
            {"kind": "material", "material": "新材料"},
            {"number": 0, "continued": True, "type": "short_answer", "stem": "不该挂 17"},
            {"number": 18, "type": "short_answer", "stem": "新题 18"},
        ],
    )
    blocked = ex.attach_continued([p1, [], p3_after_mat], [True, False, True], [14, 17, 18])
    assert [i["number"] for i in blocked[2] if not ex.is_material(i)] == [18]


@pytest.mark.asyncio
async def test_read_halves_blocks_number_zero_after_material():
    """Safety split: if the top half ends on a new material, a leading number 0 on the
    bottom half must not merge into the top half's earlier question."""
    calls: list = []
    top = json.dumps([
        {"number": 66, "type": "short_answer", "stem": "第一节"},
        {"kind": "material", "material": "第二节材料"},
    ])
    bottom = json.dumps([
        {"number": 0, "continued": True, "type": "short_answer", "stem": "Paragraph 1"},
    ])
    result = await ex.extract_pages([_ink_page(_BANDS)], task="paper", complete=_halves_stub(top, bottom, calls))
    by_no = {q["number"]: q for q in result["questions"]}
    assert by_no[66]["stem"] == "第一节"
    assert by_no[66]["material_id"] is None
    assert "Paragraph 1" in result["materials"][0]["material"]


@pytest.mark.asyncio
async def test_read_halves_keeps_number_zero_after_continued_top_material():
    """Safety split on page 2: top half holds a continued page-top question tail (material continued=true,
    edu-core#3627), bottom half starts with number 0 (remaining options) -> both continue page 1's Q7."""
    calls: list = []
    p1 = _page(1)
    p2 = {**_ink_page(_BANDS), "page": 2}
    top = json.dumps([{"kind": "material", "continued": True, "material": "A. 选项A\nB. 选项B"}])
    bottom = json.dumps([
        {"number": 0, "continued": True, "type": "single_choice", "stem": "C. 选项C\nD. 选项D"},
        {"number": 8, "type": "single_choice", "stem": "物理第8题"},
    ])
    halves = _halves_stub(top, bottom, calls)

    async def complete(messages, **kw):
        img = next(p for p in messages[-1]["content"] if p["type"] == "image")
        if base64.b64decode(img["data_b64"]) == b"1":
            return json.dumps([{"number": 7, "type": "single_choice", "stem": "物理第7题前半"}])
        return await halves(messages, **kw)

    result = await ex.extract_pages([p1, p2], task="paper", complete=complete)
    by_no = {q["number"]: q for q in result["questions"]}
    assert "A. 选项A" in by_no[7]["stem"] and "C. 选项C" in by_no[7]["stem"] and "D. 选项D" in by_no[7]["stem"]
    assert by_no[8]["stem"] == "物理第8题"


@pytest.mark.asyncio
async def test_paper_page_prompt_carries_roster_and_handles_empty_roster():
    p = ex.load_prompts(task="paper")
    assert "{{roster}}" in p["user_page"]
    assert "{{roster}}" in p["user_text"]
    assert "单道题" in p["system"] or "多道题共用" in p["system"]

    roster = (
        "66 short_answer score=15 section=第四部分 写作 第一节\n"
        "67 short_answer score=25 section=第四部分 写作 第二节"
    )
    calls: list = []
    responses = {
        9: json.dumps([{"number": 66, "type": "short_answer", "score": 15, "stem": "第一节 应用文"}]),
        10: json.dumps([{"number": 67, "type": "short_answer", "score": 25, "stem": "第二节 读后续写"}]),
    }
    res = await ex.extract_pages(
        [_page(9), _page(10)], task="paper", roster=roster, complete=_stub(responses, calls)
    )
    assert [q["number"] for q in res["questions"]] == [66, 67]
    for msg in calls:
        text = msg[-1]["content"][0]["text"]
        assert "66 short_answer score=15 section=第四部分 写作 第一节" in text
        assert "67 short_answer score=25 section=第四部分 写作 第二节" in text

    empty_calls: list = []
    single = await ex.extract_pages(
        [_page(1)], task="paper", roster="", complete=_stub({1: responses[9]}, empty_calls)
    )
    assert [q["number"] for q in single["questions"]] == [66]
    sent = empty_calls[0][-1]["content"][0]["text"]
    assert "按试卷全部作答" not in sent
    assert "{{roster}}" not in sent
