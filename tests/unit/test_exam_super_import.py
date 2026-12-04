"""Synthetic, anonymized contracts for exam-super-import (#1515)."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest
from app.auth import issue_test_token
from app.exam_super_import import TriageIn, dispatch
from app.main import app
from app.settings import get_settings
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pico_orchestrator import brain_ha
from pico_orchestrator import provider as P

BASE = "/v1/exam/super-import/"
ROLES = ["paper", "answer", "analysis", "paper_with_answer", "scores_total",
         "scores_detail", "scores_mixed", "ignore"]
PATHS = ["语文试卷.docx", "语文答案.pdf", "数学解析.pdf", "数学教师版.pdf",
         "全科总分.xlsx", "物理小题分.xlsx", "全科总分小题.xlsx", "考务说明.txt"]
FILES = [{"file_id": f"f{i}", "path": p, "ext": p.split(".")[-1], "size_bytes": 1}
         for i, p in enumerate(PATHS)]
TRIAGE = {"archive_name": "合成考试.zip", "known_subjects": ["语文", "数学", "物理"], "files": FILES}
def triage_result():
    return {"exam_meta": {"suggested_name": "合成考试", "suggested_date": "2026-12-03",
                          "grade_hint": "高二"}, "items": [
        {"file_id": f["file_id"], "role": r, "subject": s, "subjects": [s, s] if s else [],
         "needs_review": r == "ignore", "reason": "合成文件内容",
         **({"subjects": ["语文", "数学", "物理"]} if r in ("scores_total", "scores_mixed") else {})}
        for f, r, s in zip(FILES, ROLES, ["语文", "语文", "数学", "数学", None, "物理", None, None])]}
def excel_case(kind):
    rows = [["姓名", "班级", "方向", "选科", "数学", None, None, None, "备注"],
            [None, None, None, None, "原始分", "赋分", "等级", "校名次", None],
            ["合成甲", "合成班", "合成方向", "数学", 80, 85, "A", 1, "合成备注", 80, 85, 1, 1, 80, 85, 40, 40]]
    rows[0] += ["全科总分", None, None, None, "物理", None, None, None]
    rows[1] += ["原始分", "赋分", "全体名次", "区域名次", "原始分", "赋分", "客观", "主观"]
    out = {"sheet_kind": kind, "header_rows": [0, 1], "data_start_row": 2,
           "identity_columns": {"name": 0, "class": 1, "track": 2, "combo": 3},
           "total_columns": {"raw": 9, "scaled": 10,
                             "ranks": {"raw": {"all": 11}, "scaled": {"region": 12}}},
           "subject_columns": [{"subject": "数学", "raw": 4, "scaled": 5, "level": 6,
                                "ranks": {"raw": {"school": 7}}}],
           "ignored_columns": [{"col": 8, "header": "备注", "reason": "非成绩"}], "needs_review": False}
    out["subject_columns"] += [{"subject": "物理", "raw": 13, "scaled": 14,
                                "objective": 15, "subjective": 16}]
    if kind != "total":
        rows[1][4:8] = ["1", "2", "3", "满分"]
        rows.insert(2, [None, None, None, None, 2, 4, 6, None, None])
        out.update(full_mark_row=2, data_start_row=3, question_columns=[
            {"col": c, "subject": "数学", "question_no": str(c - 3), "title": "合成题", "type": t,
             "max_score": s} for c, t, s in zip([4, 5, 6], ["single_choice", "objective", "subjective"], [2, 4, 6])])
    if kind == "questions":
        rows, out["subject"] = [row[:9] for row in rows], "数学"
        del out["total_columns"], out["subject_columns"]
    return {"filename": "合成成绩.xlsx", "rows": rows, "total_rows": 100,
            "known_subjects": ["数学"] if kind == "questions" else ["数学", "物理"],
            "merges": [{"r1": 0, "c1": 4, "r2": 0, "c2": 7}]}, out
@pytest.fixture()
def env(tmp_path, monkeypatch):
    from app import db
    from app import exam_super_import as api
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "synthetic-secret-at-least-32-bytes-long")
    monkeypatch.setenv("PICO_ENV", "development")
    get_settings.cache_clear()
    db._engine = db._Session = None
    calls, real_complete = [], api.super_import.ex.model_complete
    def stub(*answers):
        async def complete(messages, *, thinking, usage_out, model_out):
            assert thinking is False
            calls.append(json.loads(json.dumps(messages)))
            usage_out.update(prompt_tokens=10 * len(calls), completion_tokens=5 * len(calls),
                             total_tokens=15 * len(calls), calls=len(calls),
                             cached_tokens=2, cache_write_tokens=1, reasoning_tokens=1)
            model_out["model"] = "synthetic-answer-model"
            answer = answers[min(len(calls) - 1, len(answers) - 1)]
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        monkeypatch.setattr(api.super_import.ex, "model_complete", complete)
    stub(triage_result())
    with TestClient(app) as client:
        yield client, api.super_import, stub, calls, real_complete
    get_settings.cache_clear()
    db._engine = db._Session = None
def headers(member="member-1", scopes=None, bill="school"):
    scopes = (scopes or ["ai:run"]) + (["ai:school-run"] if bill == "school" else [])
    token = issue_test_token(school_id="school-a", membership_id=member,
                             scopes=scopes, bill=bill, settings=get_settings())
    return {"authorization": f"Bearer {token}"}
def post(env, action="triage", body=None, **kw):
    return env[0].post(BASE + action, json=body if body is not None else TRIAGE,
                       headers=kw.pop("headers", headers()), **kw)
def result(env, value, action="triage", body=None, status=200, code=None):
    env[2](value)
    response = post(env, action, body)
    assert response.status_code == status, response.text
    if code:
        assert response.json()["detail"]["code"] == code
    return response.json()
def ledger(tmp_path):
    with sqlite3.connect(tmp_path / "usage.db") as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM usage_events")]
def test_skill(env):
    prompts = env[1].load_prompts()
    assert set(prompts) == {"system_triage", "user_triage", "system_excel_map", "user_excel_map"}
    for action in ("triage", "excel_map"):
        assert "脱敏" in prompts[f"system_{action}"] and "{{payload}}" in prompts[f"user_{action}"]
    assert all(role in prompts["system_triage"] for role in ROLES)
    assert "max_score" in prompts["system_excel_map"] and "禁止猜分" in prompts["system_excel_map"]
    for name in prompts:
        text = env[1].SKILL_PATH.read_text().replace(f"<!-- prompt:{name} -->", "")
        with pytest.raises(env[1].SuperImportError, match="提示块") as caught:
            env[1].load_prompts(text)
        assert caught.value.code == "skill.invalid"
@pytest.mark.parametrize("date,want", [("2026-12", None), ("", None), (None, None),
                                     (" 2026-12-03 ", "2026-12-03"), ("2026-12-03", "2026-12-03")])
def test_triage_all_roles_order_and_single_excel(env, date, want):
    exp = triage_result()
    exp["exam_meta"]["suggested_date"] = date
    exp["items"] = [*reversed(exp["items"]), {**exp["items"][0], "file_id": "invented"}]
    got = result(env, "分拣结果：" + json.dumps(exp) + "\n请核对。")
    assert got["exam_meta"]["suggested_date"] == want and got["action"] == "triage"
    assert got["engine"] == "exam-super-import/1" and [i["role"] for i in got["items"]] == ROLES
    assert [i["file_id"] for i in got["items"]] == [f["file_id"] for f in FILES]
    assert got["items"][0]["subjects"] == ["语文"]
    assert got["items"][4]["subjects"] == TRIAGE["known_subjects"]
    assert "known_subjects" in env[3][0][1]["content"]
    single = {"items": [triage_result()["items"][4]], "exam_meta": {}}
    assert result(env, single, body={"files": [FILES[4]]})["items"][0]["role"] == "scores_total"
@pytest.mark.parametrize("kind", ["total", "questions", "mixed"])
def test_excel_maps_and_no_guessed_score(env, kind):
    body, expected = excel_case(kind)
    got = result(env, "映射结果：" + json.dumps(expected) + "\n请核对。", "excel-map", body)
    assert got["action"] == "excel_map" and got["sheet_kind"] == kind
    assert got["header_rows"] == [0, 1] and got["identity_columns"]["track"] == 2
    if kind == "questions":
        assert got["subject"] == "数学"
    else:
        assert got["subject_columns"][0]["ranks"]["raw"]["school"] == 7
        assert got["total_columns"]["scaled"] == 10
    if kind != "total":
        assert [q["max_score"] for q in got["question_columns"]] == [2, 4, 6]
        body["rows"].pop(2)
        expected.pop("full_mark_row")
        expected["data_start_row"] = 2
        expected["question_columns"] = [{**q, "max_score": None} for q in expected["question_columns"]]
        got = result(env, expected, "excel-map", body)
        assert all(q["max_score"] is None for q in got["question_columns"])
@pytest.mark.parametrize("action,body", [
    ("triage", {"files": []}), ("triage", {"files": FILES * 26}),
    ("triage", {"files": [FILES[0], FILES[0]]}),
    ("triage", {"files": [{**FILES[0], "file_id": ""}]}),
    *[("excel-map", {"filename": "x", "rows": r}) for r in ([], [[0]] * 21, [[0] * 301])]])
def test_invalid_inputs_do_not_call(env, action, body):
    response = post(env, action, body)
    assert response.status_code in (400, 422)
    if body.get("files") == [FILES[0], FILES[0]]:
        assert response.json()["detail"]["code"] == "import.invalid"
    assert env[3] == []
@pytest.mark.parametrize("number", [p + "1" + "38" + "0" * 8 for p in ("", "86", "+86")] + [
    "99000020000101001X", "990000200001010011", 990000200001010000.0, 13800000000.0])
@pytest.mark.parametrize("field", ["rows", "text_preview", "header_preview"])
def test_privacy_rejects_before_model(env, number, field, caplog):
    number = number if field == "rows" or isinstance(number, str) else f"{number:.0f}"
    body = {"filename": "合成.xlsx", "rows": [["合成甲", number]]} if field == "rows" else {
        "files": [{**FILES[0], field:
                   [number] if field == "header_preview" else "字" * 601 + number}]}
    response = post(env, "excel-map" if field == "rows" else "triage", body)
    assert (response.status_code, response.json()["detail"]["code"]) == (422, "privacy.rejected")
    assert env[3] == [] and str(number) not in caplog.text and str(number) not in response.text
@pytest.mark.parametrize("action", ["triage", "excel-map"])
def test_permissions(env, action):
    body = TRIAGE if action == "triage" else excel_case("total")[0]
    assert env[0].post(BASE + action, json=body).status_code == 401
    assert post(env, action, body, headers=headers(scopes=["ai:read"])).status_code == 403
    r = post(env, action, body, headers=headers(member="", scopes=["ai:run", "ai:steward-public"]))
    assert r.status_code == 403 and r.json()["detail"]["code"] == "auth.member_required"
    assert env[3] == []
def test_missing_triage_retries_once_and_never_drops(env):
    full, short = triage_result(), {"items": triage_result()["items"][:-1]}
    env[2](short, full)
    assert len(post(env).json()["items"]) == len(FILES) and len(env[3]) == 2
    env[3].clear()
    env[2](short)
    assert post(env).json()["detail"]["code"] == "import.empty" and len(env[3]) == 2
def test_excel_bounds_and_empty_mapping(env):
    body, out = excel_case("mixed")
    out.update(header_rows=[1, 0, -1, 20], data_start_row=9, full_mark_row=-1, skip_rows=[-1, 2, 9])
    out["subject_columns"][0]["raw"] = out["identity_columns"]["name"] = 300
    out["total_columns"] = {"raw": -1, "ranks": {"scaled": {"class": 300}}}
    out["question_columns"].append({**out["question_columns"][0], "col": 300})
    out["ignored_columns"].append({"col": -1, "header": "x", "reason": "x"})
    got = result(env, out, "excel-map", body)
    assert got["header_rows"] == [0, 1] and got["skip_rows"] == [2] and got["data_start_row"] is None
    assert got["full_mark_row"] is None and got["identity_columns"]["name"] is None and got["total_columns"]["raw"] is None
    assert len(got["question_columns"]) == 3 and len(got["ignored_columns"]) == 1 and len(got["warnings"]) >= 10
    result(env, {"sheet_kind": "total", "identity_columns": {"name": -1}, "total_columns": {"raw": 99}},
           "excel-map", body, 422, "import.empty")
    result(env, {"sheet_kind": "unknown", "needs_review": True}, "excel-map", body)
@pytest.mark.parametrize("action", ["triage", "excel-map"])
def test_school_ledger_actor_and_failure(env, action, tmp_path):
    body, answer = (TRIAGE, triage_result()) if action == "triage" else excel_case("total")
    env[2](answer)
    for m in ("member-1", "member-2"):
        assert post(env, action, {**body, "bill": "member"}, headers=headers(m)).status_code == 200
    env[2](env[1].SuperImportError("model.failed", "gemini upstream failed"))
    failed = post(env, action, body)
    assert failed.status_code == 502 and "gemini" not in failed.text
    rows = ledger(tmp_path)
    assert len(rows) == 3 and len({r["idempotency_key"] for r in rows}) == 3
    assert [r["membership_id"] for r in rows] == ["member-1", "member-2", "member-1"]
    for row in rows:
        extra = json.loads(row["extra_json"])
        assert (row["source"], row["kind"], row["model"]) == ("exam_super_import", "api", "synthetic-answer-model")
        assert extra["bill_to"] == "school" and extra["calls"] >= 1 and len(extra["content_sha"]) == 64
        assert [extra.get(k) for k in ("cached_tokens", "cache_write_tokens", "reasoning_tokens")] == [2, 1, 1]
@pytest.mark.parametrize("action,answer", [
    *[("triage", a) for a in ["not JSON", {}, {"items": []}, {"items": [{"file_id": "invented", "role": "paper"}]},
                              {"items": [{"file_id": "f0", "role": "invented"}]}, {"items": None},
                              {**triage_result(), "warnings": {}}, "结果：{broken}"]],
    *[("excel-map", a) for a in ["结果：{broken}", "not JSON", {}, {"sheet_kind": "questions"}, {"sheet_kind": "mixed"}]]])
def test_invalid_model_contract(env, action, answer, tmp_path):
    body = TRIAGE if action == "triage" else excel_case("total")[0]
    result(env, answer, action, body, 422, "import.empty")
    assert ledger(tmp_path)[0]["total_tokens"] == 15
def test_full_batch_preview_caps_and_json_fences(env):
    files = [{**FILES[0], "file_id": f"synthetic-{i}", "text_preview": "文" * 700,
              "header_preview": ["列" * 150]} for i in range(200)]
    answer = {"items": [{**triage_result()["items"][0], "file_id": f["file_id"]} for f in files]}
    got = result(env, "```json\n" + json.dumps(answer) + "\n```", body={"files": files})
    assert len(got["items"]) == 200
    sent = json.loads(env[3][0][1]["content"].split("\n")[1])["files"][0]
    assert (len(sent["text_preview"]), len(sent["header_preview"][0])) == (600, 120)
@pytest.mark.parametrize("action", ["triage", "excel-map"])
@pytest.mark.parametrize("failure", [None, "stream", "timeout", "correction"])
def test_partial_failure_keeps_spent_and_actor(env, monkeypatch, tmp_path, action, failure):
    from test_exam_answer_extract import _fake_brain
    fake, _ = _fake_brain("length", {"prompt_tokens": 100, "completion_tokens": 15996,
                                    "completion_tokens_details": {"reasoning_tokens": 15358}})
    async def stream(_cfg, _mid, messages, *, usage_out, **kw):
        env[3].append(messages)
        if failure == "correction" and len(env[3]) == 1 and action == "triage":
            usage_out.update(total_tokens=15)
            yield json.dumps({"items": triage_result()["items"][:-1]})
            return
        yield '{"items":'
        if failure == "timeout":
            await asyncio.Future()
        raise RuntimeError("synthetic stream interrupted")
    async def twice(_cfg, _purpose, fn, **kw):
        try:
            return await fn()
        except RuntimeError:
            return await fn()
    if failure:
        fake.__dict__.update(uses_openai_responses_brain=lambda _: True, _iter_openai_responses=stream)
        if failure == "stream":
            fake.call_once = twice
    for name, value in vars(fake).items():
        monkeypatch.setattr(P, name, value)
    cfg = P.ProviderConfig("synthetic", "synthetic", "http://127.0.0.1:3000/v1", "head-model")
    for k, v in [("resolve_provider", lambda: cfg), ("exam_read_model", lambda: "deepseek-flash")]:
        monkeypatch.setattr(P, k, v)
    monkeypatch.setattr(env[1].ex, "model_complete", env[4])
    for k in ("PICO_EXAM_EXTRACT_ATTEMPTS", "PICO_EXAM_EXTRACT_PAGE_SECONDS"):
        monkeypatch.setenv(k, "1")
    assert post(env, action, TRIAGE if action == "triage" else excel_case("total")[0]).status_code == 502
    row, corr = ledger(tmp_path)[0], failure == "correction" and action == "triage"
    assert row["total_tokens"] == (15 if corr else None if failure else 16096)
    assert json.loads(row["extra_json"])["calls"] == (2 if corr or failure == "stream" else 1)
    assert (row["tokens_unknown"], row["membership_id"], row["model"]) == (bool(failure), "member-1", "deepseek-flash")
@pytest.mark.asyncio
async def test_missing_actor_guard_and_body_cannot_raise_bill(env, tmp_path):
    with pytest.raises(HTTPException) as caught:
        await dispatch("triage", TriageIn(**TRIAGE), SimpleNamespace(membership_id=""))
    assert (caught.value.status_code, caught.value.detail["code"]) == (403, "auth.member_required")
    assert env[3] == []
    assert post(env, body={**TRIAGE, "bill": "school"}, headers=headers(bill="member")).status_code == 200
    assert json.loads(ledger(tmp_path)[0]["extra_json"])["bill_to"] == "member"
@pytest.mark.asyncio
@pytest.mark.parametrize("collect_usage", [True, False])
async def test_concurrent_usage_does_not_replace_answer_model(env, monkeypatch, collect_usage):
    cfg = P.ProviderConfig("deepseek", "synthetic", "http://127.0.0.1:3000/v1", "head")
    for k, v in [("resolve_provider", lambda: cfg), ("exam_read_model", lambda: "head"),
                 ("uses_new_api_openai_overlay", lambda _: True)]:
        monkeypatch.setattr(P, k, v)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda _: ["head", "backup"])
    started, answered = asyncio.Event(), asyncio.Event()
    async def once(_p, _cfg, model, messages, sent, *, usage_out, **kw):
        sent[0] += 1
        msg = messages[0]["content"]
        if msg == "B":
            started.set()
            await answered.wait()
            raise TimeoutError("synthetic zero-spend timeout")
        if msg in ("H", "H2"):
            if msg == "H":
                usage_out.update(prompt_tokens=10, completion_tokens=5, total_tokens=15, calls=1)
                try:
                    await asyncio.Future()
                finally:
                    await asyncio.sleep(0)
            usage_out.update(prompt_tokens=20, completion_tokens=10, total_tokens=30, calls=1)
            return "fast"
        if model == "head":
            raise RuntimeError("no available channel")
        usage_out.update(prompt_tokens=10, completion_tokens=5, total_tokens=15, calls=2)
        if msg == "C":
            raise RuntimeError("synthetic broken stream")
        return "synthetic answer"
    monkeypatch.setattr(env[1].ex, "_complete_once", once)
    usage, model = {"content_sha": "synthetic", "calls": 3, "total_tokens": 7}, {}
    kwargs = {"usage_out": usage if collect_usage else None, "model_out": model}
    async def page_a():
        await started.wait()
        try:
            return await env[4]([{"role": "user", "content": "A"}], **kwargs)
        finally:
            answered.set()
    b = env[4]([{"role": "user", "content": "B"}], **kwargs)
    results = await asyncio.wait_for(asyncio.gather(page_a(), b, return_exceptions=True), timeout=2)
    assert results[0] == "synthetic answer" and isinstance(results[1], TimeoutError) and model["model"] == "backup"
    if collect_usage:
        assert usage == {"content_sha": "synthetic", "calls": 7, "total_tokens": 22, "prompt_tokens": 10,
                         "completion_tokens": 5, "tokens_unknown": True, "input_tokens": 10, "output_tokens": 5}
    m2, hu, it = {}, {}, iter(["H", "H2"])
    with pytest.raises(RuntimeError, match="broken stream"):
        await env[4]([{"role": "user", "content": "C"}], usage_out={}, model_out=m2)
    assert m2["model"] == "backup"
    async def make_h():
        return await env[4]([{"role": "user", "content": next(it)}], usage_out=hu)
    assert await env[1].ex.hedged(make_h, after=0.01) == "fast" and hu["total_tokens"] == 45 and hu["calls"] == 2
@pytest.mark.parametrize("action,calls", [(a, c) for a in ("triage", "excel-map")
                         for c in (None, 2)] + [("triage", -1), ("triage", -2)])
def test_missing_tokens_still_counts_call_without_estimate(env, monkeypatch, tmp_path, action, calls):
    body, answer = (TRIAGE, triage_result()) if action == "triage" else excel_case("total")
    async def complete(messages, *, usage_out, model_out, **kw):
        if calls and (calls > 0 or len(messages) == (2 if calls == -1 else 4)):
            usage_out.update(total_tokens=30 if calls > 0 else 15, calls=abs(calls))
        model_out["model"] = "synthetic-answer-model"
        return json.dumps({**answer, "items": answer["items"][:-1]} if calls and calls < 0 and len(messages) == 2 else answer)
    monkeypatch.setattr(env[1].ex, "model_complete", complete)
    assert post(env, action, body).status_code == 200
    row = ledger(tmp_path)[0]
    assert (row["tokens_unknown"], row["total_tokens"]) == ((0, 30) if calls == 2 else (1, 15 if calls else None))
    assert json.loads(row["extra_json"])["calls"] == (2 if calls else 1)
@pytest.mark.parametrize("action", ["triage", "excel-map"])
@pytest.mark.parametrize("code,status", [("model.unconfigured", 503), ("skill.invalid", 500)])
def test_pre_call_failure_has_no_ledger(env, monkeypatch, tmp_path, action, code, status):
    def invalid_skill():
        raise env[1].SuperImportError(code, "synthetic pre-call failure")
    if code == "skill.invalid":
        monkeypatch.setattr(env[1], "load_prompts", invalid_skill)
    else:
        monkeypatch.setattr(P, "resolve_provider", lambda: None)
        monkeypatch.setattr(env[1].ex, "model_complete", env[4])
    response = post(env, action, None if action == "triage" else excel_case("total")[0])
    assert response.status_code == status and response.json()["detail"]["code"] == code
    assert env[3] == [] and ledger(tmp_path) == []
@pytest.mark.parametrize("score", [None, -2, 0, 4])
def test_question_numbers_and_nonpositive_full_marks(env, score):
    body, answer = excel_case("questions")
    answer["question_columns"][0].update(question_no="1" if score is not None and score <= 0 else 1, max_score=score)
    got = result(env, answer, "excel-map", body)
    assert got["question_columns"][0]["question_no"] == "1"
    assert got["question_columns"][0]["max_score"] == (score if score and score > 0 else None)
    assert bool(got["warnings"]) == (score is not None and score <= 0)
