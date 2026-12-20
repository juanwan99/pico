"""#1625: recent history starts at the member's tasks, even with a large ledger."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta

import pytest
from app import conversations_route as route
from app import db
from app.auth import Principal, issue_test_token
from app.settings import get_settings
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

INDEX = "ix_tasks_member_source_created"
RUN_INDEX = "ix_runs_task_id"
EVENT_INDEX = "ix_events_run_type"
START = datetime(2026, 12, 1, tzinfo=UTC).replace(tzinfo=None)
URL = "/v1/conversations/recent"


def _turn(
    conn,
    tid,
    *,
    cid="current",
    school="school-a",
    member="teacher-a",
    source="sidebar",
    at=600,
    title="问",
    status="succeeded",
    payload=None,
):
    stamp = START + timedelta(seconds=at)
    conn.execute(
        db.TaskRow.__table__.insert().values(
            id=tid,
            school_id=school,
            membership_id=member,
            source=source,
            conversation_id=cid,
            title=title,
            created_at=stamp,
        )
    )
    conn.execute(
        db.RunRow.__table__.insert().values(
            id=f"r-{tid}",
            task_id=tid,
            status=status,
            prompt=f"问 {tid}",
            created_at=stamp,
        )
    )
    _final(conn, f"r-{tid}", 1, {"text": f"答 {tid}"} if payload is None else payload)


def _final(conn, rid, seq, payload, kind="message.final"):
    conn.execute(
        db.EventRow.__table__.insert().values(
            id=f"e-{rid}-{seq}",
            run_id=rid,
            seq=seq,
            type=kind,
            payload_json=json.dumps(payload, ensure_ascii=False),
            created_at=START,
        )
    )


@pytest.fixture(scope="module")
def ledger(tmp_path_factory):
    path = tmp_path_factory.mktemp("recent-plan") / "ledger.db"
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        db.Base.metadata.create_all(conn)
        # 240,000 unrelated members' turns; use the real ledger tables and indexes.
        conn.exec_driver_sql("""
            WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<240000)
            INSERT INTO tasks
              (id,school_id,membership_id,source,conversation_id,title,created_at,updated_at)
            SELECT 'peer-'||x, 'school-'||(x%20), 'peer-'||(x%1200),
              CASE WHEN x%2=0 THEN 'sidebar' ELSE 'mobile' END,
              'peer-conv-'||x, '别人的任务', '2026-12-02', '2026-12-02' FROM n
        """)
        conn.exec_driver_sql("""
            INSERT INTO runs (id,task_id,status,model,prompt,token_usage_json,
                              cancel_requested,created_at)
            SELECT id,id,'succeeded','','别人问','{}',0,created_at FROM tasks
        """)
        conn.exec_driver_sql("""
            INSERT INTO events (id,run_id,seq,type,payload_json,created_at)
            SELECT id,id,1,CASE WHEN rowid%100=0 THEN 'message.final' ELSE 'step.note' END,
              '{"text":"别人答"}',created_at FROM runs
        """)
        for i in range(300):
            _turn(conn, f"old-{i:03d}", cid="older", at=i)
        _turn(conn, "first", at=500)
        _turn(conn, "a-tie", cid="tie-other")
        _turn(conn, "b-last")
        _final(conn, "r-b-last", 2, {"text": "最新正文", "prompt": "显示问句"})
        _final(conn, "r-b-last", 3, {"text": " \t\n\u3000"})
        _final(conn, "r-b-last", 4, {"text": "错误提示", "kind": "error"})
        conn.execute(
            db.RunRow.__table__.insert().values(
                id="later-failed",
                task_id="b-last",
                status="failed",
                prompt="失败问",
                created_at=START + timedelta(seconds=650),
            )
        )
        _final(conn, "later-failed", 1, {"text": "不可恢复失败"})
        _final(
            conn,
            "later-failed",
            2,
            {"status": "failed", "code": "upstream.timeout"},
            kind="run.status",
        )
        _final(
            conn,
            "later-failed",
            3,
            {"status": "succeeded", "code": "output.truncated"},
            kind="run.status",
        )
        _turn(conn, "truncated", at=550, status="failed", payload={"text": "半截正文"})
        _final(
            conn,
            "r-truncated",
            2,
            {"status": "failed", "code": "output.truncated"},
            kind="run.status",
        )
        # All of these are newer than the valid conversation.
        for i, payload in enumerate(
            [
                {},
                {"text": None},
                {"text": 42},
                {"text": ""},
                {"text": " \t\r\n\v\f\u00a0\u3000"},
                {"text": "错误", "kind": "error"},
            ]
        ):
            _turn(conn, f"blank-{i}", cid="invalid", at=700 + i, payload=payload)
        for status in ("failed", "cancelled", "queued", "running"):
            _turn(conn, status, cid="invalid", at=800, status=status)
        _turn(conn, "upload", cid="upload", at=900, title=db.UPLOAD_TASK_PREFIX + "材料")
        _turn(conn, "null-cid", cid=None, at=900)
        _turn(conn, "empty-cid", cid="", at=900)
        _turn(conn, "no-source", cid="unscoped", source=None, at=900)
        _turn(conn, "mobile", cid="phone", source="mobile", at=900)
        _turn(conn, "member-b", member="teacher-b", at=900)
        _turn(conn, "school-b", school="school-b", at=900)
    engine.dispose()
    return path


@pytest.fixture
async def client(ledger, monkeypatch):
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    get_settings.cache_clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{ledger}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session_dependency():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[db.get_session] = session_dependency
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://pico") as http:
        yield http, engine
    await engine.dispose()
    get_settings.cache_clear()


async def _get(client, *, school="school-a", member="teacher-a", scopes=None, **params):
    token = issue_test_token(school_id=school, membership_id=member, scopes=scopes)
    response = await client[0].get(URL, params=params, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    result = response.json()
    print("RESULT " + json.dumps(result, ensure_ascii=False, sort_keys=True))
    return result


def _expected(tid, at, *, reply=None, prompt=None):
    return {
        "task_id": tid,
        "run_id": f"r-{tid}",
        "prompt": prompt or f"问 {tid}",
        "reply": reply or f"答 {tid}",
        "created_at": (START + timedelta(seconds=at)).isoformat(),
    }


@pytest.mark.parametrize("source", ["sidebar", "mobile"])
async def test_queries_start_with_member_tasks(client, source):
    statements = []

    def capture(_conn, _cursor, sql, params, _context, _many):
        statements.append((sql, params))

    engine = client[1]
    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        await _get(client, source=source)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    # Inspect every query issued by the endpoint, including runs and events (#1625, #1880).
    assert len(statements) >= 4
    plans = []
    async with engine.connect() as conn:
        for sql, params in statements:
            plan = [r[3] for r in await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
            print(f"{source} plan: {plan}")
            plans.append(plan)
    for plan in plans:
        assert not any("SCAN " in step for step in plan), plan
        assert not any("MULTI-INDEX OR" in step for step in plan), plan
        assert not any("ix_runs_status" in step for step in plan), plan
        assert not any("ix_events_type" in step for step in plan), plan
    for i, plan in enumerate(plans[:2]):
        assert plan[0].startswith(f"SEARCH tasks USING INDEX {INDEX} "), plan
        assert "school_id=? AND membership_id=? AND source=?" in plan[0], plan
        assert sum(EVENT_INDEX in step for step in plan) == 2, plan
        if i == 0:
            assert not any("TEMP B-TREE" in step for step in plan), plan
    assert plans[2][0].startswith(f"SEARCH runs USING INDEX {RUN_INDEX} "), plans[2]
    assert len(plans) == (5 if source == "sidebar" else 4), plans
    if source == "sidebar":
        assert plans[3][0].startswith(f"SEARCH events USING INDEX {EVENT_INDEX} "), plans[3]
    for plan in plans[3:]:
        assert (
            plan[0].startswith(f"SEARCH events USING INDEX {EVENT_INDEX} ")
            or plan[0].startswith("SEARCH events USING INDEX sqlite_autoindex_events_2 (run_id=?)")
        ), plan


async def test_results_filters_and_latest_order(client):
    assert await _get(client) == {
        "conversation_id": "current",
        "turns": [
            _expected("first", 500),
            _expected("truncated", 550, reply="半截正文"),
            _expected("b-last", 600, reply="最新正文", prompt="显示问句"),
        ],
    }
    assert await _get(client, conversation_id="current") == await _get(client)
    assert await _get(client, conversation_id="older", limit=50) == {
        "conversation_id": "older",
        "turns": [_expected(f"old-{i:03d}", i) for i in range(250, 300)],
    }
    assert await _get(client, limit=1) == {
        "conversation_id": "current",
        "turns": [_expected("b-last", 600, reply="最新正文", prompt="显示问句")],
    }


@pytest.mark.parametrize(
    "params,expected",
    [
        (
            {"member": "teacher-b"},
            {"conversation_id": "current", "turns": [_expected("member-b", 900)]},
        ),
        (
            {"school": "school-b"},
            {
                "conversation_id": "current",
                "turns": [
                    _expected("school-b", 900, reply="答 [学校标识]", prompt="问 [学校标识]")
                ],
            },
        ),
        ({"source": "mobile"}, {"conversation_id": "phone", "turns": [_expected("mobile", 900)]}),
        ({"member": "empty"}, {"conversation_id": None, "turns": []}),
        ({"school": "empty"}, {"conversation_id": None, "turns": []}),
        (
            {"member": "empty", "conversation_id": "current"},
            {"conversation_id": "current", "turns": []},
        ),
        (
            {"school": "empty", "conversation_id": "current"},
            {"conversation_id": "current", "turns": []},
        ),
        ({"conversation_id": "phone"}, {"conversation_id": "phone", "turns": []}),
        (
            {"source": "mobile", "conversation_id": "current"},
            {"conversation_id": "current", "turns": []},
        ),
        ({"conversation_id": "invalid"}, {"conversation_id": "invalid", "turns": []}),
        ({"conversation_id": "upload"}, {"conversation_id": "upload", "turns": []}),
    ],
)
async def test_empty_and_identity_source_isolation(client, params, expected):
    assert await _get(client, **params) == expected


async def test_read_scope_keeps_same_history(client):
    assert await _get(client, scopes=["ai:read"]) == await _get(client)
    token = issue_test_token(school_id="school-a", membership_id="teacher-a", scopes=["ai:run"])
    response = await client[0].get(URL, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403


async def test_new_turn_after_final_is_visible(ledger, tmp_path):
    # History has no draft/final state. A later successful turn is the relevant edit case.
    path = tmp_path / "later.db"
    shutil.copyfile(ledger, path)
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        _turn(conn, "continued", cid="continued", at=1000)
    engine.dispose()
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with async_sessionmaker(engine)() as session:
        principal = Principal("school-a", "teacher-a", ["ai:read"], "test", "pico", 9999999999, {})
        result = await route.get_recent_conversation(
            source="sidebar",
            conversation_id=None,
            limit=20,
            principal=principal,
            session=session,
        )
        assert result == {"conversation_id": "continued", "turns": [_expected("continued", 1000)]}
    await engine.dispose()


def test_new_schema_includes_index():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        db.Base.metadata.create_all(conn)
        indexes = {r[1] for r in conn.exec_driver_sql("PRAGMA index_list(tasks)")}
        assert INDEX in indexes
        columns = [r[2] for r in conn.exec_driver_sql(f"PRAGMA index_info({INDEX})")]
        assert columns == ["school_id", "membership_id", "source", "created_at", "id"]
        indexes = {r[1] for r in conn.exec_driver_sql("PRAGMA index_list(events)")}
        assert EVENT_INDEX in indexes
        columns = [r[2] for r in conn.exec_driver_sql(f"PRAGMA index_info({EVENT_INDEX})")]
        assert columns == ["run_id", "type"]
    engine.dispose()


@pytest.mark.parametrize("missing_source", [False, True])
async def test_existing_database_startup_migrates_once(
    ledger, tmp_path, monkeypatch, missing_source
):
    path = tmp_path / "upgrade.db"
    shutil.copyfile(ledger, path)
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as conn:
        conn.exec_driver_sql(f"DROP INDEX IF EXISTS {INDEX}")
        conn.exec_driver_sql(f"DROP INDEX IF EXISTS {EVENT_INDEX}")
        if missing_source:
            conn.exec_driver_sql("ALTER TABLE tasks DROP COLUMN source")
    engine.dispose()
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    get_settings.cache_clear()
    for attr in ("_engine", "_Session", "_engine_url"):
        monkeypatch.setattr(db, attr, None)
    created = []
    analyzed = []

    def capture(_conn, _cursor, sql, _params, _context, _many):
        if INDEX in sql or EVENT_INDEX in sql:
            if sql.startswith("CREATE INDEX"):
                created.append(sql)
            if sql.startswith("ANALYZE"):
                analyzed.append(sql)

    # Two process starts, not just init_db's in-process short circuit.
    event.listen(Engine, "before_cursor_execute", capture)
    try:
        for _ in range(2):
            await db.init_db()
            async with db._engine.connect() as conn:
                indexes = {r[1] for r in await conn.exec_driver_sql("PRAGMA index_list(tasks)")}
                assert INDEX in indexes
                indexes = {r[1] for r in await conn.exec_driver_sql("PRAGMA index_list(events)")}
                assert EVENT_INDEX in indexes
                for name in (INDEX, EVENT_INDEX):
                    stats = await conn.exec_driver_sql(
                        "SELECT stat FROM sqlite_stat1 WHERE idx=?",
                        (name,),
                    )
                    assert int(stats.scalar_one().split()[0]) > 240000
            await db._engine.dispose()
            db._Session = None
        assert len(created) == len(analyzed) == 2
        for name in (INDEX, EVENT_INDEX):
            assert sum(name in sql for sql in created) == 1
            assert sum(name in sql for sql in analyzed) == 1
    finally:
        event.remove(Engine, "before_cursor_execute", capture)
        if db._engine is not None:
            await db._engine.dispose()
        get_settings.cache_clear()
