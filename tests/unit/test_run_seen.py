"""Tests for runs.seen_at migration, POST /v1/runs/{run_id}/seen, and list/detail exposure."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from app import db, run_seen, run_service
from app.auth import issue_test_token
from app.db import RunRow, TaskRow, init_db, session_factory
from app.main import app
from app.settings import get_settings
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError


def _reset_db(monkeypatch, db_path) -> None:
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    get_settings.cache_clear()
    for attr in ("_engine", "_Session", "_engine_url"):
        monkeypatch.setattr(db, attr, None)


@pytest.fixture
def client(tmp_path, monkeypatch):
    _reset_db(monkeypatch, tmp_path / "seen.db")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")

    async def no_bg(*_a):
        return None

    monkeypatch.setattr(run_service, "start_run_background", no_bg)
    with TestClient(app) as tc:
        yield tc
    get_settings.cache_clear()


def _hdr(school="school-a", member="teacher-a", scopes=None):
    return {"Authorization": f"Bearer {issue_test_token(school_id=school, membership_id=member, scopes=scopes)}"}


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 20, hour, minute, 0, tzinfo=UTC).replace(tzinfo=None)


def test_sqlite_migration_seen_at_atomic_rollback_and_once(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(db_path) as con:
        con.executescript(
            "CREATE TABLE tasks (id VARCHAR(36) PRIMARY KEY, school_id VARCHAR(128), membership_id VARCHAR(128),"
            " title VARCHAR(512), created_at DATETIME, updated_at DATETIME);"
            "CREATE TABLE runs (id VARCHAR(36) PRIMARY KEY, task_id VARCHAR(36) REFERENCES tasks(id),"
            " status VARCHAR(32), model VARCHAR(128), prompt TEXT, error TEXT, token_usage_json TEXT,"
            " cancel_requested INTEGER, started_at DATETIME, ended_at DATETIME, created_at DATETIME);"
            "INSERT INTO tasks VALUES ('t1','school-a','teacher-a','old','2026-12-20 08:00:00','2026-12-20 08:00:00');"
            "INSERT INTO runs VALUES"
            " ('r-done','t1','succeeded','','',NULL,'{}',0,'2026-12-20 08:00:00','2026-12-20 08:05:00','2026-12-20 08:00:00'),"
            " ('r-fail','t1','failed','','','err','{}',0,'2026-12-20 08:10:00',NULL,'2026-12-20 08:10:00'),"
            " ('r-cancel','t1','cancelled','','',NULL,'{}',1,'2026-12-20 08:20:00','2026-12-20 08:21:00','2026-12-20 08:20:00'),"
            " ('r-running','t1','running','','',NULL,'{}',0,'2026-12-20 08:30:00',NULL,'2026-12-20 08:30:00'),"
            " ('r-queued','t1','queued','','',NULL,'{}',0,NULL,NULL,'2026-12-20 08:35:00');"
        )
    _reset_db(monkeypatch, db_path)
    orig_sql = db._BACKFILL_SEEN_AT_SQL

    async def verify():
        async def drop():
            if db._engine is not None:
                await db._engine.dispose()
                db._engine = db._Session = db._engine_url = None

        monkeypatch.setattr(db, "_BACKFILL_SEEN_AT_SQL", "UPDATE nonexistent_runs_table SET x = 1")
        try:
            with pytest.raises(OperationalError):
                await init_db()
        finally:
            await drop()
        with sqlite3.connect(db_path) as con:
            assert "seen_at" not in {r[1] for r in con.execute("PRAGMA table_info(runs)")}
        monkeypatch.setattr(db, "_BACKFILL_SEEN_AT_SQL", orig_sql)
        await init_db()
        try:
            async with session_factory()() as s:
                got = {rid: await s.get(RunRow, rid) for rid in ("r-done", "r-fail", "r-cancel", "r-running", "r-queued")}
                assert (got["r-done"].seen_at, got["r-fail"].seen_at, got["r-cancel"].seen_at) == (_ts(8, 5), _ts(8, 10), _ts(8, 21))
                assert got["r-running"].seen_at is None and got["r-queued"].seen_at is None
                got["r-running"].status, got["r-running"].ended_at = "succeeded", _ts(8, 40)
                await s.commit()
            await drop()
            await init_db()
            async with session_factory()() as s:
                assert (await s.get(RunRow, "r-done")).seen_at == _ts(8, 5)
                assert (await s.get(RunRow, "r-running")).seen_at is None
        finally:
            await drop()

    asyncio.run(verify())
    get_settings.cache_clear()


def test_mark_run_seen_auth_status_idempotency_and_exposure(client, monkeypatch):
    owner, other_m, other_s, read_only = _hdr(), _hdr(member="teacher-b"), _hdr(school="school-b"), _hdr(scopes=["ai:read"])

    async def seed():
        await init_db()
        async with session_factory()() as s:
            s.add(TaskRow(id="t-empty", school_id="school-a", membership_id="teacher-a", title="e"))
            rows = (
                ("t-done", "r-done", "succeeded", 1, "teacher-a", "school-a"), ("t-fail", "r-fail", "failed", 2, "teacher-a", "school-a"),
                ("t-cancel", "r-cancel", "cancelled", 3, "teacher-a", "school-a"), ("t-race", "r-race", "succeeded", 4, "teacher-a", "school-a"),
                ("t-other", "r-other", "succeeded", 5, "teacher-b", "school-a"), ("t-sb", "r-sb", "succeeded", 6, "teacher-a", "school-b"),
            )
            for tid, rid, st, m, member, school in rows:
                s.add_all([TaskRow(id=tid, school_id=school, membership_id=member, title=tid), RunRow(id=rid, task_id=tid, status=st, ended_at=_ts(9, m))])
            s.add_all([
                TaskRow(id="t-multi", school_id="school-a", membership_id="teacher-a", title="m"),
                RunRow(id="r-old", task_id="t-multi", status="succeeded", created_at=_ts(8, 0), seen_at=_ts(8, 1)),
                RunRow(id="r-new", task_id="t-multi", status="succeeded", created_at=_ts(8, 5)),
                TaskRow(id="t-act", school_id="school-a", membership_id="teacher-a", title="a"),
                *(RunRow(id=rid, task_id="t-act", status=st, created_at=_ts(9, m)) for rid, st, m in (("r-queued", "queued", 7), ("r-prep", "preparing", 8), ("r-run", "running", 9))),
            ])
            await s.commit()

    asyncio.run(seed())
    assert client.get("/v1/tasks", headers=_hdr(member="teacher-none")).json()["tasks"] == []
    before = {t["id"]: t["latest_run"] for t in client.get("/v1/tasks", headers=owner).json()["tasks"]}
    assert before["t-empty"] is None and before["t-done"]["seen_at"] is None
    assert before["t-multi"]["id"] == "r-new" and before["t-multi"]["seen_at"] is None
    assert client.get("/v1/runs/r-done", headers=owner).json()["run"]["seen_at"] is None
    assert client.post("/v1/runs/r-done/seen").status_code == 401
    assert client.post("/v1/runs/r-done/seen", headers=read_only).status_code == 403
    for hdr, rid in ((other_m, "r-done"), (other_s, "r-done"), (owner, "r-other"), (owner, "r-sb"), (owner, "missing")):
        assert client.post(f"/v1/runs/{rid}/seen", headers=hdr).status_code == 404
    assert client.get("/v1/runs/r-done", headers=owner).json()["run"]["seen_at"] is None
    for rid in ("r-queued", "r-prep", "r-run"):
        res = client.post(f"/v1/runs/{rid}/seen", headers=owner)
        assert res.status_code == 409 and res.json()["detail"]["code"] == "run.not_terminal"
        assert client.get(f"/v1/runs/{rid}", headers=owner).json()["run"]["seen_at"] is None

    t1, t2 = _ts(10, 0), _ts(10, 0) + timedelta(minutes=5)
    monkeypatch.setattr(run_seen, "_utcnow", lambda: t1)
    for rid in ("r-done", "r-fail", "r-cancel"):
        assert client.post(f"/v1/runs/{rid}/seen", headers=owner).json() == {"run_id": rid, "seen_at": t1.isoformat()}
    monkeypatch.setattr(run_seen, "_utcnow", lambda: t2)
    assert client.post("/v1/runs/r-done/seen", headers=owner).json() == {"run_id": "r-done", "seen_at": t1.isoformat()}
    orig_get = run_service.get_run_for_principal

    async def get_then_race(session, run_id, principal):
        run = await orig_get(session, run_id, principal)
        async with session_factory()() as s2:
            (await s2.get(RunRow, run_id)).seen_at = t1
            await s2.commit()
        return run

    monkeypatch.setattr(run_service, "get_run_for_principal", get_then_race)
    assert client.post("/v1/runs/r-race/seen", headers=owner).json() == {"run_id": "r-race", "seen_at": t1.isoformat()}
    monkeypatch.setattr(run_service, "get_run_for_principal", orig_get)
    after = {t["id"]: t["latest_run"] for t in client.get("/v1/tasks", headers=owner).json()["tasks"]}
    assert all(after[tid]["seen_at"] == t1.isoformat() for tid in ("t-done", "t-fail", "t-cancel", "t-race"))
    assert client.get("/v1/runs/r-done", headers=owner).json()["run"]["seen_at"] == t1.isoformat()
    assert client.get("/v1/tasks/t-done/runs", headers=owner).json()["runs"][0]["seen_at"] == t1.isoformat()
    assert client.get("/v1/tasks", headers=other_m).json()["tasks"][0]["latest_run"]["seen_at"] is None


def test_postgres_seen_at_migration_helper():
    class _C:
        def __init__(self, has: bool):
            self.has, self.sqls = has, []
        async def exec_driver_sql(self, sql: str):
            self.sqls.append(sql)
        async def execute(self, stmt):
            self.sqls.append(str(stmt))
            return type("_R", (), {"first": lambda _s: (1,) if self.has else None})()

    c_miss, c_ok = _C(False), _C(True)
    for c in (c_miss, c_ok):
        asyncio.run(db._migrate_postgres_seen_at(c))
    assert any("pg_advisory_xact_lock" in s for s in c_miss.sqls) and any("ADD COLUMN seen_at TIMESTAMP" in s for s in c_miss.sqls) and any("UPDATE runs SET seen_at = COALESCE(ended_at, created_at)" in s for s in c_miss.sqls)
    assert any("pg_advisory_xact_lock" in s for s in c_ok.sqls) and not any("ADD COLUMN seen_at" in s or "UPDATE runs" in s for s in c_ok.sqls)
