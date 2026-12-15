"""School workbench daily counts use ledger times and expose only aggregate integers."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from app import db
from app.auth import issue_test_token
from app.main import app
from app.settings import Settings, get_settings
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

URL = "/v1/usage/school-workbench-daily"
DAY = "2026-12-06"
START = datetime(2026, 12, 5, 16, tzinfo=UTC).replace(tzinfo=None)
END = START + timedelta(days=1)
SETTINGS = Settings.model_construct()
METRICS = (
    "tasks_created", "runs_started", "runs_succeeded", "runs_failed",
    "runs_paused", "runs_cancelled", "artifacts_created", "active_members",
)


@pytest.fixture()
async def daily_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(db.Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture()
async def client(daily_db):
    async def session_override():
        async with daily_db() as session:
            yield session

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[db.get_session] = session_override
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def _auth(school="school-a", scopes=None):
    token = issue_test_token(
        school_id=school, membership_id="admin-member", scopes=scopes or ["ai:admin"],
        settings=SETTINGS,
    )
    return {"Authorization": f"Bearer {token}"}


def _task(key, at=START, member="member-one", school="school-a", title=None):
    return db.TaskRow(
        id=key, school_id=school, membership_id=member,
        title=title if title is not None else f"private task {key}", created_at=at,
    )


def _run(key, task, *, status="succeeded", created=START, started=START, ended=START):
    return db.RunRow(
        id=key, task_id=task.id, status=status, created_at=created,
        started_at=started, ended_at=ended, prompt=f"private prompt {key}",
        error=f"private error {key}", token_usage_json='{"cost": 123.45}',
    )


def _status_event(key, run, seq=1, **payload):
    return db.EventRow(
        id=key, run_id=run.id, seq=seq, type="run.status",
        payload_json=json.dumps(payload),
    )


def _artifact(key, task, at=START, origin="pico"):
    return db.ArtifactRow(
        id=key, task_id=task.id, created_at=at, origin=origin,
        title=f"private artifact {key}", inline=f"private content {key}",
    )


async def _seed(factory, *rows):
    async with factory() as session:
        session.add_all(rows)
        await session.commit()


def _counts(**values):
    return {key: values.get(key, 0) for key in METRICS}


async def _get(client, **params):
    response = await client.get(URL, params={"date": DAY, **params}, headers=_auth())
    assert response.status_code == 200, response.text
    return response.json()


def _assert_payload(payload, daily, totals, *, day=DAY, school="school-a"):
    assert payload == {
        "school_id": school, "date": day, "days": len(daily), "timezone": "Asia/Shanghai",
        "totals": totals, "by_day": daily,
    }
    for counts in [payload["totals"], *payload["by_day"]]:
        for key in METRICS:
            assert type(counts[key]) is int and counts[key] >= 0


async def test_role_and_school_isolation(client, daily_db):
    for school, count in [("school-a", 1), ("school-b", 3)]:
        for index in range(count):
            task = _task(f"{school}-{index}", school=school, member=f"{school}-member-{index}")
            await _seed(daily_db, task, _run(f"r-{task.id}", task), _artifact(f"a-{task.id}", task))
    assert (await client.get(URL)).status_code == 401
    denied = await client.get(URL, headers=_auth(scopes=["ai:read"]))
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "auth.forbidden"
    for school, count in [("school-a", 1), ("school-b", 3)]:
        response = await client.get(
            URL, params={"date": DAY, "school_id": "school-b"}, headers=_auth(school),
        )
        assert response.status_code == 200, response.text
        counts = _counts(
            tasks_created=count, runs_started=count, runs_succeeded=count,
            artifacts_created=count, active_members=count,
        )
        _assert_payload(response.json(), [{"date": DAY, **counts}], counts, school=school)


@pytest.mark.parametrize("days", [1, 7, 31])
async def test_empty_days_are_padded(client, days):
    daily = [
        {"date": (START.date() + timedelta(days=1 - offset)).isoformat(), **_counts()}
        for offset in reversed(range(days))
    ]
    _assert_payload(await _get(client, days=days), daily, _counts())


async def test_default_date_is_shanghai_today(client):
    # UTC is still Dec 5; Shanghai has already entered Dec 6.
    from app import workbench_daily

    with patch.object(workbench_daily, "datetime", wraps=datetime) as clock:
        clock.now.side_effect = lambda tz: datetime(2026, 12, 5, 17, tzinfo=UTC).astimezone(tz)
        response = await client.get(URL, headers=_auth())
    assert response.status_code == 200, response.text
    _assert_payload(response.json(), [{"date": DAY, **_counts()}], _counts())


async def test_members_are_distinct_across_days_and_metrics(client, daily_db):
    for index, stamp in enumerate([START - timedelta(days=1), START]):
        task = _task(f"t{index}", at=stamp)
        await _seed(
            daily_db, task, _run(f"r{index}", task, started=stamp, ended=stamp),
            _artifact(f"a{index}", task, stamp),
        )
    each = _counts(
        tasks_created=1, runs_started=1, runs_succeeded=1, artifacts_created=1, active_members=1,
    )
    daily = [{"date": "2026-12-05", **each}, {"date": DAY, **each}]
    totals = _counts(
        tasks_created=2, runs_started=2, runs_succeeded=2, artifacts_created=2, active_members=1,
    )
    _assert_payload(await _get(client, days=2), daily, totals)
    await _seed(daily_db, _task("peer", member="member-two"))
    daily[1].update(tasks_created=2, active_members=2)
    totals.update(tasks_created=3, active_members=2)
    _assert_payload(await _get(client, days=2), daily, totals)


async def test_shanghai_boundaries_and_cross_day_run(client, daily_db):
    window_start = START - timedelta(days=1)
    stamps = [window_start - timedelta(seconds=1), window_start,
              START - timedelta(seconds=1), START, END - timedelta(seconds=1), END]
    for index, stamp in enumerate(stamps):
        task = _task(f"edge-{index}", at=stamp)
        await _seed(
            daily_db, task,
            _run(f"edge-run-{index}", task, created=stamp, started=stamp, ended=stamp),
            _artifact(f"edge-artifact-{index}", task, stamp),
        )
    old_task = _task("old-task", at=window_start - timedelta(days=10))
    await _seed(daily_db, old_task, _run(
        "cross-day", old_task, created=window_start - timedelta(days=5),
        started=START - timedelta(seconds=1), ended=START,
    ))
    previous = _counts(
        tasks_created=2, runs_started=3, runs_succeeded=2, artifacts_created=2, active_members=1,
    )
    today = _counts(
        tasks_created=2, runs_started=2, runs_succeeded=3, artifacts_created=2, active_members=1,
    )
    totals = _counts(
        tasks_created=4, runs_started=5, runs_succeeded=5, artifacts_created=4, active_members=1,
    )
    _assert_payload(await _get(client, days=2), [
        {"date": "2026-12-05", **previous}, {"date": DAY, **today},
    ], totals)


async def test_last_microsecond_stays_in_its_shanghai_day(client, daily_db):
    stamp = END - timedelta(microseconds=1)
    task = _task("last-microsecond", at=stamp)
    await _seed(
        daily_db, task, _run("last-run", task, started=stamp, ended=stamp),
        _artifact("last-artifact", task, stamp),
    )
    expected = _counts(
        tasks_created=1, runs_started=1, runs_succeeded=1, artifacts_created=1, active_members=1,
    )
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


@pytest.mark.parametrize("status", ["queued", "running", "paused", "succeeded", "failed", "cancelled"])
async def test_statuses_and_terminal_created_at_fallback(client, daily_db, status):
    task = _task("old", at=START - timedelta(days=10))
    run = _run(
        "state", task, status=status, started=None if status == "queued" else START, ended=None,
    )
    await _seed(daily_db, task, run)
    expected = _counts(runs_started=int(status != "queued"), active_members=int(status != "queued"))
    if status in {"succeeded", "failed", "cancelled"}:
        expected[f"runs_{status}"] = 1
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


@pytest.mark.parametrize("code", ["spend.stop", "wall.stop"])
async def test_paused_stops_are_counted_as_runs_paused(client, daily_db, code):
    task = _task("paused-task", at=START - timedelta(days=10))
    run = _run("paused-run", task, status="succeeded")
    await _seed(daily_db, task, run, _status_event("ev-paused", run, status="succeeded", code=code))
    expected = _counts(runs_started=1, runs_paused=1, active_members=1)
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


async def test_latest_status_event_decides_paused_and_other_states_unchanged(client, daily_db):
    task = _task("multi-state", at=START - timedelta(days=10))
    reversed_run = _run("reversed", task)
    failed = _run("failed", task, status="failed")
    paused = _run("paused", task, status="succeeded")
    await _seed(
        daily_db, task, reversed_run, failed, paused,
        # Older pause code, then a plain success: latest event wins -> succeeded.
        _status_event("e-r1", reversed_run, seq=1, code="spend.stop"),
        _status_event("e-r2", reversed_run, seq=2, code=None),
        # A failed run's code never moves it into runs_paused.
        _status_event("e-f1", failed, seq=1, code="spend.stop"),
        _status_event("e-p1", paused, seq=1, code="wall.stop"),
    )
    expected = _counts(
        runs_started=3, runs_succeeded=1, runs_paused=1, runs_failed=1, active_members=1,
    )
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


async def test_each_metric_alone_activates_a_member(client, daily_db):
    tasks = [_task("new", member="new-member")]
    rows = list(tasks)
    for metric in ["started", "succeeded", "failed", "cancelled", "artifact"]:
        task = _task(metric, at=START - timedelta(days=10), member=f"member-{metric}")
        rows.append(task)
        if metric == "artifact":
            rows.append(_artifact("only-artifact", task))
        else:
            rows.append(_run(
                f"only-{metric}", task, status="running" if metric == "started" else metric,
                started=START if metric == "started" else None,
            ))
    await _seed(daily_db, *rows)
    expected = _counts(
        tasks_created=1, runs_started=1, runs_succeeded=1, runs_failed=1, runs_cancelled=1,
        artifacts_created=1, active_members=6,
    )
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


async def test_upload_tasks_and_teacher_material_are_excluded(client, daily_db):
    upload = _task("upload-task", member="upload-member", title=db.UPLOAD_TASK_PREFIX + "private")
    regular = _task("regular-task", at=START - timedelta(days=10))
    await _seed(daily_db, upload, regular, _run("upload-run", upload))
    _assert_payload(await _get(client), [{"date": DAY, **_counts()}], _counts())
    for task in [upload, regular]:
        for index, origin in enumerate(["upload", "", "pico"]):
            await _seed(daily_db, _artifact(f"{task.id}-{index}", task, origin=origin))
    expected = _counts(artifacts_created=3, active_members=2)
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


async def test_material_sql_matches_existing_predicate_with_literal_prefix(client, daily_db):
    cases = [
        (db.UPLOAD_TASK_PREFIX + "x", "upload"), (db.UPLOAD_TASK_PREFIX + "x", ""),
        (db.UPLOAD_TASK_PREFIX + "x", "pico"), ("ordinary", ""), ("ordinary", "upload"),
        (db.UPLOAD_TASK_PREFIX.upper() + "x", ""), ("private %_ title", "pico"),
    ]
    for index, (title, origin) in enumerate(cases):
        task = _task(f"material-{index}", at=START - timedelta(days=1), member=str(index), title=title)
        await _seed(daily_db, task, _artifact(f"file-{index}", task, origin=origin))
    count = sum(not db.is_teacher_material(origin, title) for title, origin in cases)
    expected = _counts(artifacts_created=count, active_members=count)
    _assert_payload(await _get(client), [{"date": DAY, **expected}], expected)


async def test_terminal_time_wins_over_created_at_and_revisions_stay_private(client, daily_db):
    task = _task("private-title", at=START - timedelta(days=10))
    run = _run("private-run", task, status="failed", created=START - timedelta(days=1), ended=START)
    outside = _run("outside", task, ended=END, started=None)
    artifact = _artifact("private-file", task)
    await _seed(daily_db, task, run, outside, artifact)
    expected = _counts(runs_started=1, runs_failed=1, artifacts_created=1, active_members=1)
    before = await _get(client)
    _assert_payload(before, [{"date": DAY, **expected}], expected)
    async with daily_db() as session:
        stored_task = await session.get(db.TaskRow, task.id)
        stored_run = await session.get(db.RunRow, run.id)
        stored_file = await session.get(db.ArtifactRow, artifact.id)
        stored_task.title = "revised private task"
        stored_task.updated_at = END
        stored_run.prompt = "revised private prompt"
        stored_run.error = "revised private error"
        stored_file.title = "revised private artifact"
        stored_file.inline = "revised private content"
        await session.commit()
    after = await _get(client)
    assert after == before

    def assert_private(value):
        if isinstance(value, dict):
            assert set(value) <= {
                "school_id", "date", "days", "timezone", "totals", "by_day", *METRICS,
            }
            for nested in value.values():
                assert_private(nested)
        elif isinstance(value, list):
            for nested in value:
                assert_private(nested)
        elif isinstance(value, str):
            assert value in {"school-a", DAY, "Asia/Shanghai"}
    assert_private(after)


@pytest.mark.parametrize("value", ["2026-1-5", "2026-02-30", "bad", " 2026-12-06", "2026-12-06 ",
                                       "２０２６-１２-０６", ""])
async def test_invalid_dates_return_bad_day(client, value):
    response = await client.get(URL, params={"date": value}, headers=_auth())
    assert response.status_code == 400, response.text
    assert response.json() == {
        "detail": {"code": "usage.bad_day", "message": "day must be YYYY-MM-DD"},
    }


@pytest.mark.parametrize("value", ["0", "32", "-1", "abc"])
async def test_invalid_days_return_422(client, value):
    response = await client.get(URL, params={"date": DAY, "days": value}, headers=_auth())
    assert response.status_code == 422, response.text


async def test_request_is_read_only_and_terminal_query_uses_existing_index(client, daily_db):
    task = _task("indexed")
    await _seed(daily_db, task, _run("indexed-run", task))
    statements = []
    async with daily_db() as session:
        engine = session.bind

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        statements.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        await _get(client)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert statements
    assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql, _ in statements)
    plans = []
    async with engine.connect() as conn:
        for sql, parameters in statements:
            result = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)
            plans.extend(row[3] for row in result)
    assert any("ix_runs_terminal_done_at" in detail for detail in plans), plans
    async with daily_db() as session:
        assert (await session.scalars(select(db.RunRow.status))).all() == ["succeeded"]
