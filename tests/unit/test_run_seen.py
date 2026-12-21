"""runs.seen_at: watermark upgrade, POST /v1/runs/{run_id}/seen and every read path (#1926)."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from app import db, run_seen, run_service
from app.auth import issue_test_token
from app.main import app
from app.settings import get_settings
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

LEGACY = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, school_id, membership_id, title, created_at, updated_at);
CREATE TABLE runs (id TEXT PRIMARY KEY, task_id, status, model, prompt, error, token_usage_json,
  cancel_requested, started_at, ended_at, created_at);
CREATE TRIGGER no_rewrite BEFORE UPDATE ON runs BEGIN SELECT RAISE(ABORT, 'runs rewritten'); END;
CREATE TABLE schema_meta (key TEXT PRIMARY KEY); -- wrong shape: the first upgrade must fail whole
"""
CREATED, MARKED = "2026-12-20T08:00:00", "SELECT id FROM runs WHERE seen_at IS NOT NULL"
OLD = [  # id, status, ended_at, seen_at expected after the upgrade
    ("done", "succeeded", "2026-12-20T08:05:00", "2026-12-20T08:05:00"),
    ("fail", "failed", None, CREATED),
    ("cancel", "cancelled", "2026-12-20T08:21:00", "2026-12-20T08:21:00"),
    ("running", "running", None, None), ("queued", "queued", None, None),
]


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'seen.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    get_settings.cache_clear()
    yield tmp_path / "seen.db"
    get_settings.cache_clear()
    db._engine = db._Session = db._engine_url = None


def _restart() -> None:
    db._engine = db._Session = db._engine_url = None
    asyncio.run(db.init_db())


def _sql(path, sql: str, *args) -> list:
    with sqlite3.connect(path) as con:
        return con.execute(sql, args).fetchall()


def _add(path, rid, status, ended=None, school="school-a", member="teacher-a") -> None:
    _sql(path, "INSERT INTO tasks (id, school_id, membership_id, title, created_at, updated_at)"
         " VALUES (?,?,?,'t',?,?)", rid, school, member, CREATED, CREATED)
    _sql(path, "INSERT INTO runs (id, task_id, status, model, prompt, token_usage_json,"
         " cancel_requested, ended_at, created_at) VALUES (?,?,?,'','','{}',0,?,?)",
         rid, rid, status, ended, CREATED)


def _hdr(member="teacher-a", scopes=None) -> dict:
    token = issue_test_token(school_id="school-a", membership_id=member, scopes=scopes)
    return {"Authorization": f"Bearer {token}"}


def _reads(tc, rid: str) -> list:
    """seen_at of one run (its task has the same id) through the three read endpoints."""
    tasks = tc.get("/v1/tasks", headers=_hdr()).json()["tasks"]
    return [
        next(t["latest_run"]["seen_at"] for t in tasks if t["id"] == rid),
        tc.get(f"/v1/runs/{rid}", headers=_hdr()).json()["run"]["seen_at"],
        tc.get(f"/v1/tasks/{rid}/runs", headers=_hdr()).json()["runs"][0]["seen_at"],
    ]


def test_legacy_upgrade_writes_one_watermark_and_never_rewrites_runs(path):
    with sqlite3.connect(path) as con:
        con.executescript(LEGACY)
    for rid, status, ended, _ in OLD:
        _add(path, rid, status, ended)
    with pytest.raises(OperationalError):
        _restart()
    assert "seen_at" not in {r[1] for r in _sql(path, "PRAGMA table_info(runs)")}
    _sql(path, "DROP TABLE schema_meta")
    _restart()
    meta = _sql(path, "SELECT key, value FROM schema_meta")
    assert [k for k, _ in meta] == [db.RUNS_SEEN_AT_CUTOFF_KEY]
    tc = TestClient(app)
    for rid, _, _, want in OLD:
        assert _reads(tc, rid) == [want] * 3
        res = tc.post(f"/v1/runs/{rid}/seen", headers=_hdr())
        assert (res.status_code, res.json().get("seen_at")) == (200 if want else 409, want)
    assert _sql(path, MARKED) == []
    _sql(path, "DROP TRIGGER no_rewrite")
    _sql(path, "UPDATE runs SET status='succeeded', ended_at='2099-01-01'"
         " WHERE id IN ('running', 'queued')")
    _restart()
    assert _sql(path, "SELECT key, value FROM schema_meta") == meta
    assert _reads(tc, "running") == _reads(tc, "queued") == [None] * 3
    seen = tc.post("/v1/runs/running/seen", headers=_hdr()).json()["seen_at"]
    assert _reads(tc, "running") == [seen] * 3 and _reads(tc, "queued") == [None] * 3
    assert _sql(path, MARKED) == [("running",)]


def test_mark_seen_auth_status_and_idempotency(path, monkeypatch):
    _restart()
    for rid in ("empty", "done", "race", "many"):
        _add(path, rid, "succeeded")
    for rid in ("queued", "preparing", "running"):
        _add(path, rid, rid)
    _add(path, "other", "failed", member="teacher-b")
    _add(path, "far", "cancelled", school="school-b")
    _sql(path, "DELETE FROM runs WHERE id='empty'")
    assert _sql(path, "SELECT * FROM schema_meta") == []  # brand-new database: no watermark
    tc = TestClient(app)
    assert tc.get("/v1/tasks", headers=_hdr("nobody")).json()["tasks"] == []
    tasks = {t["id"]: t["latest_run"] for t in tc.get("/v1/tasks", headers=_hdr()).json()["tasks"]}
    assert tasks["empty"] is None and _reads(tc, "done") == [None] * 3
    assert tc.post("/v1/runs/done/seen", headers=_hdr(scopes=["ai:read"])).status_code == 403
    for code, rids in (404, ("other", "far", "missing")), (409, ("queued", "preparing", "running")):
        for rid in rids:
            assert tc.post(f"/v1/runs/{rid}/seen", headers=_hdr()).status_code == code
    assert _sql(path, MARKED) == []
    clock = map("2026-12-21T{}:00:00".format, range(10, 24))
    monkeypatch.setattr(run_seen, "_utcnow", lambda: datetime.fromisoformat(next(clock)))
    for _ in range(2):
        res = tc.post("/v1/runs/done/seen", headers=_hdr())
        assert res.json() == {"run_id": "done", "seen_at": "2026-12-21T10:00:00"}
    with ThreadPoolExecutor(8) as pool:
        burst = list(pool.map(lambda _: tc.post("/v1/runs/many/seen", headers=_hdr()), range(8)))
    assert {(r.status_code, r.json()["seen_at"]) for r in burst} == {(200, _reads(tc, "many")[0])}
    real_get = run_service.get_run_for_principal

    async def get_then_lose_race(session, run_id, principal):
        run = await real_get(session, run_id, principal)
        _sql(path, "UPDATE runs SET seen_at='2026-12-21 09:00:00' WHERE id=?", run_id)
        return run

    monkeypatch.setattr(run_service, "get_run_for_principal", get_then_lose_race)
    assert tc.post("/v1/runs/race/seen", headers=_hdr()).json()["seen_at"] == "2026-12-21T09:00:00"


@pytest.mark.parametrize("found", [None, (1,)])
def test_postgres_upgrade_adds_column_and_watermark_only(found):
    conn = AsyncMock()
    conn.exec_driver_sql.return_value.first = lambda: found
    asyncio.run(db._migrate_postgres_seen_at(conn))
    sqls = [str(call.args[0]) for call in conn.mock_calls]
    assert "pg_advisory_xact_lock" in sqls[0] and "information_schema" in sqls[1]
    assert [s.split(" (")[0] for s in sqls[2:]] == ([] if found else [
        "ALTER TABLE runs ADD COLUMN seen_at TIMESTAMP", "INSERT INTO schema_meta"])
