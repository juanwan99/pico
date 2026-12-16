from __future__ import annotations

import asyncio
import base64
import io
import json
from datetime import UTC, datetime

import pytest
from app import db, openai_compat, run_service
from app.auth import Principal, issue_test_token
from app.db import EventRow, RunRow, TaskRow, append_event, init_db, session_factory
from app.main import app
from app.settings import get_settings
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import event, select
from sse_starlette.sse import AppStatus


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "bridge.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    get_settings.cache_clear()
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    monkeypatch.setattr(AppStatus, "should_exit", False)

    async def no_background(*_args):
        pass

    monkeypatch.setattr(run_service, "start_run_background", no_background)
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _headers(school="school-a", member="teacher-a", entry="sidebar.test", scopes=None):
    token = issue_test_token(school_id=school, membership_id=member, entry=entry, scopes=scopes)
    return {"Authorization": f"Bearer {token}"}


def _principal(school="school-a", member="teacher-a", entry="sidebar.test") -> Principal:
    return Principal(
        school_id=school, membership_id=member, scopes=["ai:run", "ai:read"],
        iss="test", aud="pico", exp=9999999999, raw={"entry": entry},
    )


def _ts(hour: int, minute: int = 0, day: int = 8) -> datetime:
    return datetime(2026, 12, day, hour, minute, 0, tzinfo=UTC).replace(tzinfo=None)


def _task(tid: str, *, school="school-a", member="teacher-a", title="t", **kw) -> TaskRow:
    return TaskRow(id=tid, school_id=school, membership_id=member, title=title, **kw)


def _upload_photo(client: TestClient, headers: dict, name: str = "p.png") -> str:
    buf = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode()
    res = client.post("/v1/files", headers=headers, json={"filename": name, "content_b64": b64})
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _parse_sse(raw: str) -> list[dict[str, str]]:
    out = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        item = {}
        for line in block.split("\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                item[k.strip()] = v.lstrip()
        if item:
            out.append(item)
    return out


def test_events_and_stream_after_seq_cursor(client):
    owner, other, other_school = _headers(), _headers(member="teacher-b"), _headers(school="school-b")

    async def seed():
        await init_db()
        async with session_factory()() as s:
            s.add_all([_task("t-1", source="mobile"), RunRow(id="r-1", task_id="t-1", status="succeeded", prompt="p")])
            await s.commit()
            await append_event(s, "r-1", "run.status", {"status": "running"})
            await append_event(s, "r-1", "step.note", {"text": "二"})
            await append_event(s, "r-1", "message.final", {"text": "完成"})

    asyncio.run(seed())
    assert client.get("/v1/runs/r-1/events", headers=other).status_code == 404
    assert client.get("/v1/runs/r-1/events", headers=other_school).status_code == 404
    assert client.get("/v1/runs/r-1/events?after_seq=-1", headers=owner).status_code == 422
    assert [e["seq"] for e in client.get("/v1/runs/r-1/events", headers=owner).json()["events"]] == [1, 2, 3]
    assert [e["seq"] for e in client.get("/v1/runs/r-1/events?after_seq=1", headers=owner).json()["events"]] == [2, 3]
    assert client.get("/v1/runs/r-1/events?after_seq=3", headers=owner).json()["events"] == []

    sse1 = _parse_sse(client.get("/v1/runs/r-1/stream?after_seq=1", headers=owner).text)
    assert [(e.get("event"), e.get("id")) for e in sse1] == [
        ("step.note", "2"), ("message.final", "3"), ("stream.end", None),
    ]
    sse2 = _parse_sse(client.get("/v1/runs/r-1/stream", headers={**owner, "Last-Event-ID": "2"}).text)
    assert [(e.get("event"), e.get("id")) for e in sse2] == [("message.final", "3"), ("stream.end", None)]
    # Non-numeric and raw latin-1 0xb2 ("²") Last-Event-ID must not crash int().
    sse3 = _parse_sse(
        client.get("/v1/runs/r-1/stream?after_seq=3", headers={**owner, "Last-Event-ID": "bad"}).text
    )
    assert [e.get("event") for e in sse3] == ["stream.end"]
    assert json.loads(sse3[0]["data"]) == {"status": "succeeded"}
    latin1 = [(k.encode(), v.encode()) for k, v in owner.items()] + [(b"last-event-id", b"\xb2")]
    assert [e.get("event") for e in _parse_sse(client.get("/v1/runs/r-1/stream?after_seq=3", headers=latin1).text)] == ["stream.end"]


def test_tasks_pagination_same_timestamp_and_cursor_isolation(client):
    owner = _headers()
    same_ts, older_ts = _ts(10), _ts(9)

    async def seed():
        await init_db()
        async with session_factory()() as s:
            s.add_all([
                _task("t-c", source="mobile", created_at=same_ts),
                _task("t-b", source="mobile", created_at=same_ts),
                _task("t-a", source="sidebar", created_at=older_ts),
                _task("t-other", member="teacher-b", source="mobile", created_at=same_ts),
                _task("t-school-b", school="school-b", source="mobile", created_at=same_ts),
            ])
            await s.commit()

    asyncio.run(seed())
    p1 = client.get("/v1/tasks", params={"limit": 2}, headers=owner).json()
    assert [t["id"] for t in p1["tasks"]] == ["t-c", "t-b"] and p1["has_more"] is True
    assert p1["next_before"] == "t-b"
    p2 = client.get("/v1/tasks", params={"limit": 2, "before": p1["next_before"]}, headers=owner).json()
    assert [t["id"] for t in p2["tasks"]] == ["t-a"] and p2["has_more"] is False
    assert p2["next_before"] is None

    assert [t["id"] for t in client.get("/v1/tasks", params={"source": "mobile"}, headers=owner).json()["tasks"]] == ["t-c", "t-b"]
    assert [t["id"] for t in client.get("/v1/tasks", params={"source": "sidebar"}, headers=owner).json()["tasks"]] == ["t-a"]
    assert client.get("/v1/tasks", params={"source": "bad"}, headers=owner).status_code == 400
    for bad_cursor in ("missing-id", "t-other", "t-school-b"):
        res = client.get("/v1/tasks", params={"before": bad_cursor}, headers=owner)
        assert res.status_code == 400 and res.json()["detail"]["code"] == "task.invalid_cursor"

    async def check_legacy():
        async with session_factory()() as s:
            rows = await run_service.list_tasks(s, _principal())
            assert isinstance(rows, list) and len(rows) == 3

    asyncio.run(check_legacy())


@pytest.mark.parametrize("count", [1, 60])
def test_task_summaries_batch_failure_codes_from_status_events(client, count):
    async def seed():
        async with session_factory()() as s:
            s.add(_task("no-run", source="mobile"))
            for i in range(count):
                s.add_all([
                    _task(f"task-{i}", source="mobile", conversation_id="cuts"),
                    RunRow(id=f"run-{i}", task_id=f"task-{i}", status="failed", prompt="私有问题"),
                ])
            s.add_all([
                _task("other", member="teacher-b", source="mobile"),
                RunRow(id="other-run", task_id="other", status="failed"),
                _task("school-b", school="school-b", source="mobile"),
                RunRow(id="school-run", task_id="school-b", status="failed"),
            ])
            await s.commit()
            for i in range(count):
                await append_event(s, f"run-{i}", "run.status", {"status": "running"})
                await append_event(s, f"run-{i}", "run.status", {
                    "status": "failed", "code": "output.truncated", "user_message": "失败提示",
                })
                await append_event(s, f"run-{i}", "message.final", {"text": "半截正文"})
            for rid in ("other-run", "school-run"):
                await append_event(s, rid, "run.status", {
                    "status": "failed", "code": "true_pi.stream_closed",
                })

    asyncio.run(seed())
    statements = []

    def capture(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(db._engine.sync_engine, "before_cursor_execute", capture)
    try:
        response = client.get("/v1/tasks?source=mobile&limit=100", headers=_headers())
    finally:
        event.remove(db._engine.sync_engine, "before_cursor_execute", capture)
    assert response.status_code == 200
    rows = response.json()["tasks"]
    assert {t["id"] for t in rows} == {"no-run", *(f"task-{i}" for i in range(count))}
    for task in rows:
        summary = task["latest_run"]
        if task["id"] == "no-run":
            assert summary is None
            continue
        assert set(summary) == {
            "id", "status", "cancel_requested", "model", "error", "user_message",
            "created_at", "started_at", "ended_at", "code",
        }
        assert summary["code"] == "output.truncated"
        assert "半截正文" not in json.dumps(summary, ensure_ascii=False)
        assert "私有问题" not in json.dumps(summary, ensure_ascii=False)
    assert len([sql for sql in statements if "FROM events" in sql]) == 1
    for headers, tid, code in (
        (_headers(member="teacher-b"), "other", "true_pi.stream_closed"),
        (_headers(school="school-b"), "school-b", "true_pi.stream_closed"),
    ):
        own_rows = client.get("/v1/tasks?source=mobile", headers=headers).json()["tasks"]
        assert [t["id"] for t in own_rows] == [tid]
        assert own_rows[0]["latest_run"]["code"] == code
    assert client.get("/v1/tasks", headers=_headers(scopes=["ai:run"])).status_code == 403
    assert client.get("/v1/tasks", headers=_headers(scopes=["ai:read"])).status_code == 200


@pytest.mark.parametrize("status,code", [
    ("failed", None), ("failed", "true_pi.stream_closed"), ("succeeded", None),
])
def test_task_summary_code_uses_latest_run_not_old_retry_or_error_text(client, status, code):
    async def seed():
        async with session_factory()() as s:
            s.add_all([
                _task("retry", source="mobile"),
                RunRow(id="old", task_id="retry", status="failed", created_at=_ts(1)),
                RunRow(id="new", task_id="retry", status=status, created_at=_ts(2),
                       error="output.truncated" if status == "failed" else None),
            ])
            await s.commit()
            await append_event(s, "old", "run.status", {
                "status": "failed", "code": "output.truncated",
            })
            if code:
                await append_event(s, "new", "run.status", {"status": status, "code": code})

    asyncio.run(seed())
    summary = client.get("/v1/tasks", headers=_headers()).json()["tasks"][0]["latest_run"]
    assert summary["id"] == "new"
    assert summary["code"] == code


def test_create_task_followup_conversation_and_photo_cap(client, monkeypatch):
    owner, other, other_school = _headers(), _headers(member="teacher-b"), _headers(school="school-b")
    cancelled_asks: list[str] = []
    monkeypatch.setattr("pico_orchestrator.ask_user.cancel", cancelled_asks.append)
    first = client.post(
        "/v1/tasks", headers=owner,
        json={"prompt": "第一轮", "source": "mobile", "upload_ids": [_upload_photo(client, owner)]},
    )
    assert first.status_code == 200, first.text
    cid = first.json()["task"]["conversation_id"]
    first_run_id = first.json()["run"]["id"]

    dup_photo = _upload_photo(client, owner, "dup.png")
    dup = client.post(
        "/v1/tasks", headers=owner,
        json={"prompt": "重复图", "source": "mobile", "upload_ids": [dup_photo, dup_photo]},
    )
    assert dup.status_code == 400 and dup.json()["detail"]["code"] == "upload.invalid"

    follow = client.post(
        "/v1/tasks", headers=owner,
        json={"prompt": "继续追问", "source": "mobile", "conversation_id": cid, "upload_ids": [dup_photo]},
    )
    assert follow.status_code == 200 and follow.json()["task"]["conversation_id"] == cid
    follow_run_id = follow.json()["run"]["id"]
    assert first_run_id in cancelled_asks

    seven = [_upload_photo(client, owner, f"p{i}.png") for i in range(7)]
    cap = client.post(
        "/v1/tasks", headers=owner,
        json={"prompt": "超上限", "source": "mobile", "conversation_id": cid, "upload_ids": seven},
    )
    assert cap.status_code == 400 and cap.json()["detail"]["code"] == "upload.invalid"

    async def check_supersede():
        async with session_factory()() as s:
            r1, r2 = await s.get(RunRow, first_run_id), await s.get(RunRow, follow_run_id)
            assert r1 is not None and r1.status == "cancelled" and r1.cancel_requested == 1
            assert r2 is not None and r2.status == "queued"  # failed 400 upload must not cancel active run
            evs = (
                await s.execute(select(EventRow).where(EventRow.run_id == first_run_id).order_by(EventRow.seq))
            ).scalars().all()
            assert [(e.type, e.payload) for e in evs] == [
                ("run.cancel_requested", {"source": "superseded"}),
                ("run.status", {"status": "cancelled", "reason": "superseded"}),
            ]

    asyncio.run(check_supersede())

    for bad in ("", "   "):
        r = client.post("/v1/tasks", headers=owner, json={"prompt": "坏", "source": "mobile", "conversation_id": bad})
        assert r.status_code == 400 and r.json()["detail"]["code"] == "task.invalid_conversation"

    async def seed_non_followup():
        async with session_factory()() as s:
            s.add_all([
                _task("t-up-only", title="edu-read · img.png", conversation_id="pending_upload_only"),
                _task("t-side-only", title="侧栏", source="sidebar", conversation_id="conv-sidebar-only"),
                _task("t-desk-only", title="工作台", source=None, conversation_id="conv-desk-only"),
                _task("t-mixed-desk", title="桌面续", source=None, conversation_id=cid),
            ])
            await s.commit()

    asyncio.run(seed_non_followup())
    for hdrs, target, src in (
        (other, cid, "mobile"), (other_school, cid, "mobile"), (owner, "no-such", "mobile"),
        (owner, "new", "mobile"), (owner, "search", "mobile"), (owner, "x" * 129, "mobile"),
        (owner, "pending_upload_only", "mobile"), (owner, "conv-sidebar-only", "mobile"),
        (owner, "conv-desk-only", "mobile"), (owner, cid, None), (owner, "conv-sidebar-only", None),
    ):
        body = {"prompt": "越权", "conversation_id": target, **({"source": src} if src else {})}
        r = client.post("/v1/tasks", headers=hdrs, json=body)
        assert r.status_code == 404 and r.json()["detail"]["code"] == "task.conversation_not_found"

    desk_ok = client.post("/v1/tasks", headers=owner, json={"prompt": "续工作台", "conversation_id": "conv-desk-only"})
    assert desk_ok.status_code == 200 and desk_ok.json()["task"]["source"] is None
    mix_ok = client.post("/v1/tasks", headers=owner, json={"prompt": "续混合", "source": "mobile", "conversation_id": cid})
    assert mix_ok.status_code == 200 and mix_ok.json()["task"]["source"] == "mobile"

    # Atomic rollback: create_task failure keeps active run queued and upload_id reusable; multi-run event error stays isolated.
    retry_photo = _upload_photo(client, owner, "atomic.png")
    active_run_id = mix_ok.json()["run"]["id"]
    orig_create = run_service.create_task

    async def boom_create(*_a, **_kw):
        raise RuntimeError("db boom")

    monkeypatch.setattr(run_service, "create_task", boom_create)
    with pytest.raises(RuntimeError, match="db boom"):
        client.post("/v1/tasks", headers=owner, json={"prompt": "失败", "source": "mobile", "conversation_id": cid, "upload_ids": [retry_photo]})
    monkeypatch.setattr(run_service, "create_task", orig_create)

    async def seed_second_active():
        async with session_factory()() as s:
            r_act = await s.get(RunRow, active_run_id)
            assert r_act is not None and r_act.status == "queued"
            s.add_all([_task("t-dup-act", source="mobile", conversation_id=cid), RunRow(id="r-dup-act", task_id="t-dup-act", status="running", prompt="x")])
            await s.commit()

    asyncio.run(seed_second_active())
    from app import task_create as tc_mod
    orig_append, failed_once = tc_mod.append_event, False

    async def flaky_append(sess, rid, etype, payload, **kw):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("seq busy")
        return await orig_append(sess, rid, etype, payload, **kw)

    monkeypatch.setattr(tc_mod, "append_event", flaky_append)
    ok_retry = client.post("/v1/tasks", headers=owner, json={"prompt": "重试", "source": "mobile", "conversation_id": cid, "upload_ids": [retry_photo]})
    assert ok_retry.status_code == 200
    assert {active_run_id, "r-dup-act"} <= set(cancelled_asks)


def test_sidebar_message_final_and_recent_conversations(client):
    owner = _headers(entry="sidebar.propose")
    other = _headers(member="teacher-b", entry="sidebar.propose")
    other_school = _headers(school="school-b", entry="sidebar.propose")
    assert client.get("/v1/conversations/recent", headers=owner).json() == {"conversation_id": None, "turns": []}
    assert client.get("/v1/conversations/recent", params={"source": "evil"}, headers=owner).status_code == 400

    async def seed_and_finalize():
        p_side, p_test = _principal(entry="sidebar.propose"), _principal(entry="sidebar.test")
        t1, r1 = await openai_compat._ledger_task_run(
            principal=p_side, prompt="第一问 [WEB_HITS 检索]", model="m1", conversation_id="conv-1", workspace_id=None,
        )
        await openai_compat._finalize_run(
            r1, status="succeeded", final_text='{"summary":"答复 school-a / teacher-a"}',
            task_id=t1, user_prompt="第一问 [WEB_HITS 检索]", display_prompt="第一问",
        )
        tf, rf = await openai_compat._ledger_task_run(
            principal=p_side, prompt="失败问", model="m1", conversation_id="conv-1", workspace_id=None,
        )
        await openai_compat._finalize_run(rf, status="failed", error="boom", task_id=tf, display_prompt="失败问")
        tb, rb = await openai_compat._ledger_task_run(
            principal=p_side, prompt="空白答", model="m1", conversation_id="conv-1", workspace_id=None,
        )
        await openai_compat._finalize_run(rb, status="succeeded", final_text="  \n", task_id=tb, display_prompt="空白答")
        t2, r2 = await openai_compat._ledger_task_run(
            principal=p_side, prompt="第二问", model="m1", conversation_id="conv-1", workspace_id=None,
        )
        async with session_factory()() as s:
            s.add(RunRow(id="r2-old", task_id=t2, status="succeeded", prompt="第二问", created_at=_ts(8)))
            await s.commit()
            await append_event(s, "r2-old", "message.final", {"text": "旧回复"})
        await openai_compat._finalize_run(
            r2, status="succeeded", final_text="最新回复", task_id=t2, user_prompt="第二问", display_prompt="第二问",
        )
        async with session_factory()() as s:
            r_t1, r_t2 = await s.get(TaskRow, t1), await s.get(TaskRow, t2)
            assert r_t1 is not None and r_t2 is not None
            r_t1.created_at, r_t2.created_at = _ts(10, 0), _ts(10, 1)
            s.add_all([
                _task("t-legacy", source="sidebar", conversation_id="conv-legacy", created_at=_ts(0, day=9)),
                RunRow(id="r-legacy", task_id="t-legacy", status="succeeded", prompt="旧问"),
            ])
            await s.commit()
        td, rd = await openai_compat._ledger_task_run(
            principal=p_test, prompt="测试问", model="m1", conversation_id="conv-test", workspace_id=None,
        )
        await openai_compat._finalize_run(rd, status="succeeded", final_text="测试答", task_id=td)
        async with session_factory()() as s:
            assert (await s.get(TaskRow, t1)).source == "sidebar"
            assert (await s.get(TaskRow, td)).source is None
            for rid in (rd, rb):
                evs = (await s.execute(select(EventRow).where(EventRow.run_id == rid, EventRow.type == "message.final"))).scalars().all()
                assert evs == []

    asyncio.run(seed_and_finalize())
    recent = client.get("/v1/conversations/recent", headers=owner).json()
    assert recent["conversation_id"] == "conv-1"
    assert [t["prompt"] for t in recent["turns"]] == ["第一问", "第二问"]
    assert "school-a" not in recent["turns"][0]["reply"] and "teacher-a" not in recent["turns"][0]["reply"]
    assert recent["turns"][1]["reply"] == "最新回复"
    assert client.get("/v1/conversations/recent", params={"conversation_id": "conv-1"}, headers=other).json() == {
        "conversation_id": "conv-1", "turns": [],
    }
    assert client.get("/v1/conversations/recent", headers=other_school).json() == {"conversation_id": None, "turns": []}


def test_recent_conversations_filters_blank_finals_in_sql(client):
    owner = _headers()

    async def seed():
        await init_db()
        async with session_factory()() as s:
            s.add_all([
                _task("tm-ok", source="mobile", conversation_id="cm-1", created_at=_ts(1, 0)),
                RunRow(id="rm-ok", task_id="tm-ok", status="succeeded", prompt="有效问"),
            ])
            payloads = [{"text": ""}, {"text": " \t\r\n\u3000 "}, {"text": None}, {}]
            for i in range(55):
                tid, rid = f"tm-b-{i:02d}", f"rm-b-{i:02d}"
                s.add_all([
                    _task(tid, source="mobile", conversation_id="cm-1", created_at=_ts(2 + i // 60, i % 60)),
                    RunRow(id=rid, task_id=tid, status="succeeded", prompt=f"空{i}"),
                ])
            await s.commit()
            await append_event(s, "rm-ok", "message.final", {"text": "首轮答复"})
            for i in range(55):
                await append_event(s, f"rm-b-{i:02d}", "message.final", payloads[i % 4])

    asyncio.run(seed())
    for extra in ({}, {"conversation_id": "cm-1"}):
        res = client.get("/v1/conversations/recent", params={"source": "mobile", "limit": 1, **extra}, headers=owner).json()
        assert res["conversation_id"] == "cm-1"
        assert [t["reply"] for t in res["turns"]] == ["首轮答复"]


@pytest.mark.parametrize("source", ["sidebar", "mobile"])
@pytest.mark.parametrize("status,code,payload,recover", [
    ("failed", "output.truncated", {"text": "半截正文"}, True),
    ("succeeded", None, {"text": "正常正文"}, True),
    ("failed", "true_pi.stream_closed", {"text": "中断正文"}, False),
    ("cancelled", "output.truncated", {"text": "停止正文"}, False),
    ("failed", "output.truncated", {"text": " \t\n\u3000"}, False),
    ("failed", "output.truncated", {}, False),
    # Mobile records teacher copy as message.final when final_text was empty.
    ("failed", "output.truncated", {"text": "错误提示", "kind": "error"}, False),
])
def test_recent_recovers_only_truncated_body_and_keeps_identity_isolation(
    client, source, status, code, payload, recover
):
    async def seed():
        async with session_factory()() as s:
            s.add_all([
                _task("cut-task", source=source, conversation_id="cut-conversation"),
                RunRow(id="cut-run", task_id="cut-task", status=status, prompt="长文"),
            ])
            await s.commit()
            await append_event(s, "cut-run", "run.status", {"status": status, "code": code})
            await append_event(s, "cut-run", "message.final", payload)

    asyncio.run(seed())
    for extra in ({}, {"conversation_id": "cut-conversation"}):
        response = client.get(
            "/v1/conversations/recent", params={"source": source, **extra}, headers=_headers()
        )
        assert response.status_code == 200
        result = response.json()
        assert [t["reply"] for t in result["turns"]] == ([payload["text"]] if recover else [])
        assert result["conversation_id"] == (
            "cut-conversation" if extra or recover else None
        )
    for headers in (_headers(member="teacher-b"), _headers(school="school-b")):
        result = client.get(
            "/v1/conversations/recent", params={"source": source}, headers=headers
        ).json()
        assert result == {"conversation_id": None, "turns": []}
        result = client.get(
            "/v1/conversations/recent",
            params={"source": source, "conversation_id": "cut-conversation"}, headers=headers,
        ).json()
        assert result["turns"] == []
    assert client.get(
        "/v1/conversations/recent", headers=_headers(scopes=["ai:run"])
    ).status_code == 403
    assert client.get(
        "/v1/conversations/recent", params={"source": source},
        headers=_headers(scopes=["ai:read"]),
    ).json()["turns"] == response.json()["turns"]


@pytest.mark.parametrize("source", ["sidebar", "mobile"])
@pytest.mark.parametrize("last_status", ["succeeded", "failed"])
def test_recent_picks_one_latest_reply_after_truncation_or_retry(client, source, last_status):
    async def seed():
        async with session_factory()() as s:
            s.add(_task("retry-task", source=source, conversation_id="retry-conversation"))
            for i, status in enumerate(["failed", "succeeded", last_status]):
                s.add(RunRow(
                    id=f"retry-{i}", task_id="retry-task", status=status,
                    prompt="长文", created_at=_ts(i),
                ))
            await s.commit()
            for i, status in enumerate(["failed", "succeeded", last_status]):
                await append_event(s, f"retry-{i}", "run.status", {
                    "status": status, "code": "output.truncated" if status == "failed" else None,
                })
                await append_event(s, f"retry-{i}", "message.final", {"text": f"正文{i}"})

    asyncio.run(seed())
    result = client.get(
        "/v1/conversations/recent", params={"source": source}, headers=_headers()
    ).json()
    assert [t["reply"] for t in result["turns"]] == ["正文2"]


@pytest.mark.parametrize("source", ["sidebar", "mobile"])
def test_recent_filters_empty_truncations_before_limit(client, source):
    async def seed():
        async with session_factory()() as s:
            for i in range(56):
                s.add_all([
                    _task(f"cut-t{i}", source=source, conversation_id="cut-full", created_at=_ts(1, i)),
                    RunRow(id=f"cut-r{i}", task_id=f"cut-t{i}", status="failed", prompt="长文"),
                ])
            await s.commit()
            for i in range(56):
                await append_event(s, f"cut-r{i}", "run.status", {
                    "status": "failed", "code": "output.truncated",
                })
                await append_event(s, f"cut-r{i}", "message.final", {
                    "text": "保留半截" if i == 0 else " \t\n\u3000",
                })

    asyncio.run(seed())
    for extra in ({}, {"conversation_id": "cut-full"}):
        result = client.get(
            "/v1/conversations/recent", params={"source": source, "limit": 1, **extra},
            headers=_headers(),
        ).json()
        assert [t["reply"] for t in result["turns"]] == ["保留半截"]


@pytest.mark.parametrize("stream,direct", [(True, False), (True, True), (False, False)])
def test_chat_request_message_id_in_runs(client, monkeypatch, stream, direct):
    async def answer(**kwargs):
        return openai_compat.RunResult(status="succeeded", final_text="接着做")

    async def stream_chat(*args, **kwargs):
        yield "接着做"

    monkeypatch.setattr(openai_compat, "_use_direct_model", lambda *a, **kw: direct)
    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", answer)
    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", stream_chat)
    owner = _headers(entry="workbench.chat")
    message_id = "3756c88e-e68f-4434-9992-1a3f30c86cf7"
    response = client.post(
        "/v1/chat/completions",
        headers={**owner, "X-Conversation-Id": "chat", "X-Pico-Request-Message-Id": message_id},
        json={"model": "pico-fast", "stream": stream,
              "messages": [{"role": "user", "content": "继续"}]},
    )
    assert response.status_code == 200, response.text
    [task] = client.get("/v1/tasks?conversation_id=chat", headers=owner).json()["tasks"]
    path = f"/v1/tasks/{task['id']}/runs"
    assert client.get(path, headers=_headers(member="teacher-b")).status_code == 404
    [run] = client.get(path, headers=owner).json()["runs"]
    assert run["status"] == "succeeded", run
    assert run["request_message_id"] == message_id
    assert run["created_at"] == task["latest_run"]["created_at"]
    assert client.get(f"/v1/runs/{run['id']}", headers=owner).json()["run"] == run


@pytest.mark.parametrize("marker", ["chat-b", "pending_a"])
def test_continue_does_not_claim_another_draft(client, monkeypatch, marker):
    prompts = []

    async def answer(**kwargs):
        prompts.append(kwargs["prompt"])
        return openai_compat.RunResult(status="succeeded", final_text="接着做")

    monkeypatch.setattr(openai_compat, "_use_direct_model", lambda *a, **kw: False)
    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", answer)
    owner = _headers(entry="workbench.chat")
    other = _headers(member="teacher-b", entry="workbench.chat")
    _upload_photo(client, {**other, "X-Conversation-Id": "pending_a"}, "other.png")
    for pending in ("pending_a", "pending_c"):
        upload = client.post(
            "/v1/files", headers={**owner, "X-Conversation-Id": pending},
            json={"filename": pending + ".txt", "content_b64": base64.b64encode(b"abc").decode()},
        )
        assert upload.status_code == 200, upload.text

    def chat(cid, messages):
        response = client.post(
            "/v1/chat/completions", headers={**owner, "X-Conversation-Id": cid},
            json={"model": "pico-fast", "messages": messages, "stream": False},
        )
        assert response.status_code == 200, response.text

    history = [{"role": "user", "content": "整理"}, {"role": "assistant", "content": "先停"}]
    chat("chat-b", [*history, {"role": "user", "content": f"【Pico-Convo:{marker}】继续"}])
    chat("chat-a", [{"role": "user", "content": "【Pico-Convo:pending_a】整理"}])
    chat("chat-c", [{"role": "user", "content": "【Pico-Convo:pending_c】整理"}])
    assert "pending_c.txt" not in prompts[0] and "pending_a.txt" not in prompts[0]
    assert "pending_a.txt" in prompts[1] and "pending_c.txt" not in prompts[1]
    assert "pending_c.txt" in prompts[2] and "pending_a.txt" not in prompts[2]
    assert all("other.png" not in prompt for prompt in prompts)

    async def bindings():
        async with session_factory()() as session:
            return (await session.execute(
                select(db.ArtifactRow.title, TaskRow.conversation_id)
                .join(TaskRow, TaskRow.id == db.ArtifactRow.task_id)
                .where(db.ArtifactRow.title.in_(["pending_a.txt", "pending_c.txt", "other.png"]))
            )).all()

    assert set(asyncio.run(bindings())) == {
        ("pending_a.txt", "chat-a"), ("pending_c.txt", "chat-c"), ("other.png", "pending_a"),
    }



def test_librechat_request_message_header():
    from pathlib import Path

    import yaml

    config = yaml.safe_load((Path(__file__).parents[2] / "librechat.yaml").read_text())
    headers = config["endpoints"]["openAI"]["headers"]
    assert headers["X-Pico-Request-Message-Id"] == "{{LIBRECHAT_BODY_PARENTMESSAGEID}}"


def test_old_runs_keep_null_request_message_id():
    from sqlalchemy import create_engine

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        db.Base.metadata.create_all(conn)
        conn.execute(TaskRow.__table__.insert(), {"id": "t", "school_id": "s", "membership_id": "m"})
        conn.execute(RunRow.__table__.insert(), {"id": "r", "task_id": "t"})
        if "request_message_id" in RunRow.__table__.columns:
            conn.exec_driver_sql("ALTER TABLE runs DROP COLUMN request_message_id")
        db._migrate_sqlite_sync(conn)
        db._migrate_sqlite_sync(conn)
        assert conn.exec_driver_sql("SELECT request_message_id FROM runs").scalar_one() is None
