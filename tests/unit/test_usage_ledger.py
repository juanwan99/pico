"""Usage ledger: no billing columns, honest unknown tokens, fail-open writes."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.db import UsageEventRow
from app.usage_ledger import (
    BILLING_COLUMN_NAMES,
    USAGE_KINDS,
    extract_token_fields,
    record_usage_event,
    schema_has_billing_columns,
    scrub_dirty_usage_events_sync,
)


def test_schema_has_no_price_currency_billing_columns() -> None:
    cols = {c.name.lower() for c in UsageEventRow.__table__.columns}
    assert not (cols & BILLING_COLUMN_NAMES)
    assert schema_has_billing_columns() is False
    joined = " ".join(cols)
    for forbidden in ("price", "currency", "billing", "charge", "payment"):
        assert forbidden not in joined
    assert "prompt_tokens" in cols
    assert "completion_tokens" in cols
    assert "tokens_unknown" in cols
    assert "kind" in cols


def test_reserved_kinds_include_llm_and_later_cards() -> None:
    assert USAGE_KINDS == frozenset({"llm", "search", "sandbox", "image", "api", "other"})


def test_extract_token_fields_unknown_when_missing() -> None:
    fields = extract_token_fields(None)
    assert fields.tokens_unknown is True
    assert fields.prompt_tokens is None
    assert fields.completion_tokens is None
    assert fields.total_tokens is None

    fields = extract_token_fields({"skill_snapshot": {"id": "x"}})
    assert fields.tokens_unknown is True


def test_extract_token_fields_uninitialized_zeros_are_unknown() -> None:
    fields = extract_token_fields(
        {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )
    assert fields.tokens_unknown is True
    assert fields.prompt_tokens is None


def test_extract_token_fields_provider_and_openai_aliases() -> None:
    a = extract_token_fields({"prompt_tokens": 10, "completion_tokens": 4})
    assert a.tokens_unknown is False
    assert a.prompt_tokens == 10
    assert a.completion_tokens == 4
    assert a.total_tokens == 14

    b = extract_token_fields(
        {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10, "estimated": False}
    )
    assert b.prompt_tokens == 8
    assert b.completion_tokens == 2
    assert b.total_tokens == 10
    assert b.estimated is False

    pi = extract_token_fields(
        {"input": 8, "output": 7, "totalTokens": 15, "cacheRead": 3, "cost": {"total": 1}}
    )
    assert pi.tokens_unknown is False
    assert pi.prompt_tokens == 8
    assert pi.completion_tokens == 7
    assert pi.total_tokens == 15
    assert pi.estimated is False

    split = extract_token_fields(
        {
            "prompt_tokens": 1058,
            "completion_tokens": 78,
            "total_tokens": 8816,
            "cached_tokens": 7680,
        }
    )
    assert split.prompt_tokens == 8738
    assert split.completion_tokens == 78
    assert split.total_tokens == 8816


def test_extract_token_fields_estimated_flag_is_unknown() -> None:
    fields = extract_token_fields(
        {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4, "estimated": True}
    )
    assert fields.tokens_unknown is True
    assert fields.estimated is False
    assert fields.prompt_tokens is None


@pytest.mark.asyncio
async def test_record_usage_event_swallows_write_failure() -> None:
    with patch("app.usage_ledger.session_factory", side_effect=RuntimeError("db down")):
        row = await record_usage_event(
            school_id="school-a",
            membership_id="m1",
            kind="llm",
            model="pico-fast",
            idempotency_key="llm:test-fail-open",
        )
    assert row is None


@pytest.mark.asyncio
async def test_record_rejects_unknown_kind_without_raising() -> None:
    row = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="bitcoin",
        idempotency_key="bad-kind",
    )
    assert row is None


@pytest.fixture()
async def usage_db(tmp_path, monkeypatch):
    from app import db as dbmod
    from app.db import init_db
    from app.settings import get_settings

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}")
    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    try:
        yield
    finally:
        assert dbmod._engine is not None
        await dbmod._engine.dispose()
        dbmod._engine = None
        dbmod._Session = None
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_record_drops_estimated_numbers_and_ui_lane(usage_db) -> None:
    dirty = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="pico-fast",
        prompt_tokens=3,
        completion_tokens=9,
        total_tokens=12,
        estimated=True,
        source="test",
        idempotency_key="llm:drop-estimate",
    )
    assert dirty is not None
    assert dirty.estimated == 0
    assert dirty.tokens_unknown == 1
    assert dirty.prompt_tokens is None
    assert dirty.completion_tokens is None
    assert dirty.total_tokens is None
    assert dirty.model is None
    extra = __import__("json").loads(dirty.extra_json)
    assert extra.get("ui_model") == "pico-fast"
    assert extra.get("rejected_estimate") is True
    assert extra.get("bill_to") == "member"


@pytest.mark.asyncio
async def test_bill_to_school_from_arg_not_from_extra_spoof(usage_db) -> None:
    import json

    spoof = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="gpt-5.6-sol",
        extra={"bill_to": "school"},
        idempotency_key="llm:spoof-school",
    )
    assert spoof is not None
    assert json.loads(spoof.extra_json).get("bill_to") == "member"

    school = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="gpt-5.6-sol",
        extra={"bill_to": "member"},
        bill_to="school",
        idempotency_key="llm:explicit-school",
    )
    assert school is not None
    assert json.loads(school.extra_json).get("bill_to") == "school"

    from pico_orchestrator.usage_hook import bind_usage_context, reset_usage_context

    tok = bind_usage_context(
        school_id="school-a",
        membership_id="m1",
        bill_to="school",
    )
    try:
        bound = await record_usage_event(
            school_id="school-a",
            membership_id="m1",
            kind="search",
            model="web_search",
            tokens_unknown=True,
            idempotency_key="search:bound-school",
        )
    finally:
        reset_usage_context(tok)
    assert bound is not None
    assert json.loads(bound.extra_json).get("bill_to") == "school"


@pytest.mark.asyncio
async def test_scrub_estimated_and_recover_backend_from_events(usage_db) -> None:
    import json

    from app import db as dbmod
    from app.db import EventRow, RunRow, TaskRow, new_id, session_factory

    run_id = new_id()
    task_id = new_id()
    dirty_id = new_id()
    orphan_id = new_id()
    factory = session_factory()
    async with factory() as session:
        session.add(
            TaskRow(
                id=task_id,
                school_id="school-a",
                membership_id="m1",
                title="t",
            )
        )
        session.add(RunRow(id=run_id, task_id=task_id, model="pico-fast"))
        session.add(
            EventRow(
                run_id=run_id,
                seq=1,
                type="run.model",
                payload_json=json.dumps({"backend_model": "gpt-5.6-sol"}),
            )
        )
        session.add(
            UsageEventRow(
                id=dirty_id,
                school_id="school-a",
                membership_id="m1",
                kind="llm",
                model="pico-fast",
                prompt_tokens=4,
                completion_tokens=16,
                total_tokens=20,
                tokens_unknown=0,
                estimated=1,
                task_id=task_id,
                run_id=run_id,
                source="openai_compat",
                extra_json="{}",
                idempotency_key=f"llm:{run_id}",
            )
        )
        session.add(
            UsageEventRow(
                id=orphan_id,
                school_id="school-a",
                membership_id="m1",
                kind="llm",
                model="pico-deep",
                prompt_tokens=1,
                completion_tokens=8,
                total_tokens=9,
                tokens_unknown=0,
                estimated=1,
                source="openai_compat",
                extra_json="{}",
                idempotency_key="llm:orphan-lane",
            )
        )
        await session.commit()

    assert dbmod._engine is not None
    async with dbmod._engine.begin() as conn:
        stats = await conn.run_sync(scrub_dirty_usage_events_sync)
    assert stats["estimated"] == 2
    assert stats["ui_lane"] == 2
    assert stats["backend_recovered"] == 1

    async with factory() as session:
        recovered = await session.get(UsageEventRow, dirty_id)
        orphan = await session.get(UsageEventRow, orphan_id)
    assert recovered is not None
    assert recovered.estimated == 0
    assert recovered.tokens_unknown == 1
    assert recovered.prompt_tokens is None
    assert recovered.model == "gpt-5.6-sol"
    extra_r = json.loads(recovered.extra_json)
    assert extra_r.get("ui_model") == "pico-fast"
    assert extra_r.get("scrubbed") == "estimated_char4"
    assert orphan is not None
    assert orphan.model is None
    extra_o = json.loads(orphan.extra_json)
    assert extra_o.get("ui_model") == "pico-deep"
    assert extra_o.get("scrubbed_model") == "ui_lane"

    async with dbmod._engine.begin() as conn:
        again = await conn.run_sync(scrub_dirty_usage_events_sync)
    assert again == {"estimated": 0, "ui_lane": 0, "backend_recovered": 0}


async def test_startup_scrubs_legacy_usage_only_once(usage_db) -> None:
    from app import db
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    assert db._engine is not None
    async with db._engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA user_version=0")
    async with db.session_factory()() as session:
        for member in ("first", "second"):
            session.add(
                UsageEventRow(
                    id=member, school_id="school", membership_id=member, kind="llm",
                    model="pico-fast", total_tokens=20, estimated=1, idempotency_key=member,
                )
            )
        await session.commit()

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement.upper())

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        for _ in range(2):
            assert db._engine is not None
            await db._engine.dispose()
            db._engine = db._Session = None
            await db.init_db()
    finally:
        event.remove(Engine, "before_cursor_execute", capture)

    async with db.session_factory()() as session:
        for member in ("first", "second"):
            row = await session.get(UsageEventRow, member)
            assert row is not None
            assert (row.total_tokens, row.model, row.estimated, row.tokens_unknown) == (
                None, None, 0, 1,
            )
    assert sum("FROM USAGE_EVENTS" in stmt for stmt in statements) == 1
    assert not any("BEGIN IMMEDIATE" in stmt for stmt in statements)


@pytest.mark.asyncio
async def test_owner_usage_today_has_no_membership_ids(usage_db) -> None:
    from app.db import session_factory
    from app.usage_ledger import owner_usage_today

    await record_usage_event(
        school_id="school-a",
        membership_id="secret-member",
        kind="llm",
        model="gpt-5.6-sol",
        prompt_tokens=4,
        completion_tokens=6,
        total_tokens=10,
        source="test",
        idempotency_key="llm:owner-snap",
    )
    factory = session_factory()
    async with factory() as session:
        snap = await owner_usage_today(session)
    assert snap["billing"] is False
    assert snap["ok"] is True
    blob = str(snap)
    assert "secret-member" not in blob
    assert "school-a" not in blob
    llm = next(row for row in snap["kinds"] if row["kind"] == "llm")
    assert llm["event_count"] >= 1
    assert llm["total_tokens"] == 10


async def test_usage_page_filters_all_rows_before_stable_pagination(usage_db) -> None:
    from app import usage_ledger
    from app.auth import Principal
    from app.db import session_factory

    principal = Principal(
        school_id="school-a", membership_id="m1", scopes=["ai:read", "ai:admin"],
        iss="t", aud="pico-api", exp=0, raw={},
    )
    stamp = datetime(2026, 11, 27, 15, 30, tzinfo=UTC)
    matching = [f"event-{index:03d}" for index in range(103)]
    async with session_factory()() as session:
        session.add_all([
            UsageEventRow(
                id=key, idempotency_key=key, school_id="school-a", membership_id="m1",
                kind="image" if index < 28 else "llm", model="alpha" if index % 2 else "beta",
                extra_json='{"bill_to":"school"}' if index % 3 else '{}', created_at=stamp,
            )
            for index, key in enumerate(matching)
        ])
        # Each newer row falls outside just one filter or one part of the tenant key.
        session.add_all([
            UsageEventRow(
                id=key, idempotency_key=key, school_id=school, membership_id=member,
                kind=kind, model=model, extra_json=extra, created_at=stamp + timedelta(days=1),
            )
            for key, school, member, kind, model, extra in [
                ("other-kind", "school-a", "m1", "search", "alpha", "{}"),
                ("other-model", "school-a", "m1", "llm", None, "{}"),
                ("other-payer", "school-a", "m1", "llm", "alpha", '{"bill_to":"personal"}'),
                ("other-member", "school-a", "m2", "llm", "hidden", "{}"),
                ("other-school", "school-b", "m1", "llm", "hidden", "{}"),
            ]
        ])
        await session.commit()

        filters = {
            "kind": ["image", "llm"], "bill_to": ["school", "member"], "model": ["alpha", "beta"],
        }
        options = {
            "kind": ["image", "llm", "search"], "bill_to": ["member", "personal", "school"],
            "model": ["", "alpha", "beta"],
        }
        for direction, ordered in [("asc", matching), ("desc", matching[::-1])]:
            first = await usage_ledger.list_usage_page(
                session, principal, filters=filters, sort="created_at", direction=direction,
            )
            second = await usage_ledger.list_usage_page(
                session, principal, filters=filters, sort="created_at", direction=direction,
                page=2,
            )
            assert first.total == second.total == len(matching)
            assert [row.id for row in first.rows] == ordered[:50]
            assert [row.id for row in second.rows] == ordered[50:100]
            assert first.options == second.options == options

        personal = await usage_ledger.list_usage_page(
            session, principal, filters={"bill_to": ["personal"]},
        )
        assert [row.id for row in personal.rows] == ["other-payer"]
        missing_model = await usage_ledger.list_usage_page(
            session, principal, filters={"model": [""]},
        )
        assert [row.id for row in missing_model.rows] == ["other-model"]

        params = {"filters": filters, "sort": "created_at", "direction": "asc"}
        first = await usage_ledger.list_usage_page(session, principal, **params)
        third = await usage_ledger.list_usage_page(session, principal, page=3, **params)
        for boundary_id in (first.next_id, third.previous_id):
            boundary = await session.get(UsageEventRow, boundary_id)
            boundary.model = "outside-filter"
        await session.commit()

        for cursor in ({"after_id": first.next_id}, {"before_id": third.previous_id}):
            second = await usage_ledger.list_usage_page(
                session, principal, page=2, **params, **cursor,
            )
            assert [row.id for row in second.rows] == matching[50:100]
            assert second.total == 101
            assert second.previous_id == matching[50]
            assert second.next_id == matching[99]


@pytest.mark.asyncio
async def test_export_empty_no_run_and_unknown_run(usage_db):
    from app.db import session_factory
    from app.usage_ledger import export_usage_events
    async with session_factory()() as session:
        empty = await export_usage_events(session)
        assert empty["events"] == [] and empty["next"] is None
        assert await export_usage_events(session, since="2026-01-01") == empty
    standalone = await record_usage_event(school_id="s", membership_id="m", kind="search",
        model="web_search", extra={"ok": False}, idempotency_key="standalone")
    await record_usage_event(school_id="s", membership_id="m", kind="search",
        model="web_search", run_id="missing", idempotency_key="missing-run")
    async with session_factory()() as session:
        exported = await export_usage_events(session)
    assert [e["id"] for e in exported["events"]] == [standalone.id]
    assert exported["events"][0]["total_tokens"] is None


@pytest.mark.asyncio
async def test_failed_run_release_time_is_set_at_commit(usage_db, monkeypatch):
    from app import run_service
    from app.db import RunRow, TaskRow, session_factory
    now = [datetime(2026, 12, 11, 10, tzinfo=UTC).replace(tzinfo=None)]
    monkeypatch.setattr(run_service, "_utcnow", lambda: now[0])
    async def deliverable(session, run_id):
        now[0] += timedelta(seconds=5)
        return False
    monkeypatch.setattr(run_service, "run_has_deliverable", deliverable)
    async with session_factory()() as session:
        session.add(TaskRow(id="release-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="release-run", task_id="release-task", status="running"))
        await session.commit()
    await run_service.fail_run("release-run", None, RuntimeError("upstream failed"))
    async with session_factory()() as session:
        run = await session.get(RunRow, "release-run")
        assert run.status == "failed" and run.ended_at == now[0]


@pytest.mark.asyncio
async def test_fail_run_passes_usage_failure_metadata(usage_db, monkeypatch):
    from app import run_service, usage_ledger
    from app.db import RunRow, TaskRow, session_factory

    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="crash-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="crash-run", task_id="crash-task", status="running"))
        await session.commit()
    captured = {}

    async def emit(*args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(usage_ledger, "emit_llm_usage_after_run", emit)
    await run_service.fail_run("crash-run", None, RuntimeError("database is locked"))
    assert captured["failure"] == {"error": "database is locked"}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_since", [True, False])
async def test_legacy_cursor_on_released_run_does_not_skip_another_teacher(usage_db, with_since):
    from app.db import RunRow, TaskRow, session_factory
    from app.usage_ledger import export_usage_events
    t = datetime(2026, 12, 11, 10, tzinfo=UTC).replace(tzinfo=None)
    async with session_factory()() as session:
        session.add_all([TaskRow(id="a", school_id="s", membership_id="a"),
                         TaskRow(id="b", school_id="s", membership_id="b")])
        session.add_all([RunRow(id="a", task_id="a", status="failed", ended_at=t + timedelta(seconds=2)),
                         RunRow(id="b", task_id="b", status="succeeded", ended_at=t + timedelta(seconds=1))])
        session.add_all([UsageEventRow(id="old-anchor", idempotency_key="old-anchor",
                            school_id="s", membership_id="a", kind="search", model="web_search", run_id="a", created_at=t),
                         UsageEventRow(id="other-teacher", idempotency_key="other-teacher",
                            school_id="s", membership_id="b", kind="llm", run_id="b", created_at=t + timedelta(seconds=1))])
        await session.commit()
        page = await export_usage_events(
            session, since=t.isoformat() if with_since else None, after_id="old-anchor", limit=1
        )
        assert [e["id"] for e in page["events"]] == ["other-teacher"]
        repeated = await export_usage_events(session, **page["next"], limit=1)
        assert [e["id"] for e in repeated["events"]] == ["old-anchor"]
        assert repeated["next"] is None and repeated["events"][0]["total_tokens"] is None
        # Existing edu dedup sees the same ID; no replacement event or double debit.
        assert {"old-anchor"} | {e["id"] for e in page["events"] + repeated["events"]} == {"old-anchor", "other-teacher"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters", [{}, {"school_id": "a"}, {"kind": "llm"}, {"school_id": "b", "kind": "search"}]
)
async def test_export_windows_match_single_pull(usage_db, filters):
    from app.db import RunRow, TaskRow, _utcnow, session_factory
    from app.usage_ledger import export_usage_events

    now = _utcnow()
    start = now - timedelta(days=120)
    ends = {
        "late": ("failed", start + timedelta(days=45)),
        "paused": ("paused", start + timedelta(days=80)),
        "future": ("succeeded", now + timedelta(days=1)),
    }
    async with session_factory()() as session:
        session.add(TaskRow(id="t", school_id="a", membership_id="m"))
        for key, (status, end) in ends.items():
            session.add(RunRow(id=key, task_id="t", status=status, created_at=start, ended_at=end))
            session.add(UsageEventRow(
                id=key, idempotency_key=key, school_id="a", membership_id="m",
                kind="llm", run_id=key, created_at=start,
            ))
        # Standalone events share release times, including with the late runs.
        for day, count in [(0, 12), (45, 2), (80, 9), (119, 4)]:
            for i in range(count):
                key = f"{day}-{i}"
                session.add(UsageEventRow(
                    id=key, idempotency_key=key, school_id="ab"[i % 2],
                    membership_id=f"m{i}", kind="llm" if i % 3 == 0 else "search",
                    created_at=start + timedelta(days=day),
                ))
        await session.commit()

        full = await export_usage_events(session, **filters)
        expected = full["events"]
        assert expected and full["next"] is None
        for limit in (1, 4, 13):
            cursor = {"since": start.isoformat()}
            for offset in range(0, len(expected), limit):
                page = await export_usage_events(session, limit=limit, **filters, **cursor)
                assert page["events"] == expected[offset:offset + limit]
                assert page["count"] == len(page["events"])
                cursor = page["next"]
                if offset + limit < len(expected):
                    last = page["events"][-1]
                    run = last["run_id"]
                    released = ends[run][1].isoformat() if run else last["created_at"]
                    assert cursor == {"after_id": last["id"], "since": released}
                else:
                    assert cursor is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["since", "after_id", "both", "backfill"])
async def test_export_poll_reads_only_recent_rows_through_time_indexes(usage_db, cursor):
    from app import db as dbmod
    from app.db import RunRow, TaskRow, _utcnow, session_factory
    from app.usage_ledger import export_usage_events
    from sqlalchemy import event

    backfill = cursor == "backfill"
    t = _utcnow() - (timedelta(days=90) if backfill else timedelta(minutes=5))
    old = t - timedelta(days=3)
    # name: (status, run ended_at, usage created_at); no run when status is None
    rows = {
        "anchor": ("succeeded", t, t),
        "ended-late": ("failed", t + timedelta(seconds=5), old),
        "paused-late": ("paused", t + timedelta(seconds=6), old),
        "written-late": ("succeeded", old, t + timedelta(seconds=7)),
        "no-run": (None, None, t + timedelta(hours=2) if backfill else t + timedelta(seconds=8)),
        "old-run": ("succeeded", old, old),
        "old-paused": ("paused", old, old),
        "no-end": ("cancelled", None, old),
        "still-running": ("running", None, t + timedelta(seconds=9)),
        "old-no-run": (None, None, old),
    }
    async with session_factory()() as session:
        session.add(TaskRow(id="t", school_id="s", membership_id="m"))
        for name, (status, ended, created) in rows.items():
            if status:
                session.add(RunRow(id=name, task_id="t", status=status, ended_at=ended, created_at=old))
            session.add(UsageEventRow(id=name, idempotency_key=name, school_id="s", membership_id="m",
                kind="llm", run_id=name if status else None, created_at=created))
        await session.commit()

    statements = []
    def capture(_conn, _cursor, sql, params, _context, _many):
        statements.append((sql, params))
    engine = dbmod._engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with session_factory()() as session:
            page = await export_usage_events(session, **{
                "since": {"since": t.isoformat()},
                "after_id": {"after_id": "anchor"},
                "both": {"since": t.isoformat(), "after_id": "anchor"},
                "backfill": {"since": t.isoformat(), "limit": 4},
            }[cursor])
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    expected = ["ended-late", "paused-late", "written-late", "no-run"]
    if cursor in ("since", "backfill"):
        expected.insert(0, "anchor")
    assert [e["id"] for e in page["events"]] == (expected[:4] if backfill else expected)
    if backfill:
        # The fifth row is exactly at the exclusive 2h edge. Four rows cannot prove EOF.
        assert page["next"] == {
            "after_id": "written-late", "since": rows["written-late"][2].isoformat(),
        }
        for (sql, params), hours in zip(statements, (1, 2, 4), strict=True):
            hi = (t + timedelta(hours=hours)).isoformat(" ", timespec="microseconds")
            assert sql.count(" < ?") == params.count(hi) == 4, (sql, params)
    else:
        assert page["next"] is None
        # A recent poll needs one page query, plus a point lookup for after_id.
        assert len(statements) == (1 if cursor == "since" else 2)

    created = "created_at>? AND created_at<?" if backfill else "created_at>?"
    done = "<expr>>? AND <expr><?" if backfill else "<expr>>?"
    async with dbmod._engine.connect() as conn:
        for i, (sql, params) in enumerate(statements):
            steps = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
            plan = "\n".join(row[3] for row in steps)
            assert "SCAN usage_events" not in plan and "SCAN runs" not in plan, plan
            if i == 0 and cursor in ("after_id", "both"):
                continue  # Anchor lookup by primary key.
            assert f"ix_usage_events_created_at ({created})" in plan
            assert f"ix_runs_terminal_done_at (status=? AND {done})" in plan


@pytest.mark.asyncio
async def test_review1_final_outcome_is_atomic_before_export(usage_db, monkeypatch):
    from types import SimpleNamespace

    from app import delivery_gate, edu_auto_land, run_service
    from app.auth import Principal
    from app.db import RunRow, TaskRow, session_factory
    from app.usage_ledger import export_usage_events
    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="atomic-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="atomic", task_id="atomic-task", status="running"))
        await session.commit()
    await record_usage_event(school_id="s", membership_id="m", kind="search", model="web_search",
                             run_id="atomic", idempotency_key="atomic-tool", extra={"ok": True})
    observed = []
    now = datetime(2026, 12, 11, tzinfo=UTC).replace(tzinfo=None)
    monkeypatch.setattr(run_service, "_utcnow", lambda: now)
    async def gate(session, run, **kwargs):
        nonlocal now
        async with factory() as reader:
            observed.extend((await export_usage_events(reader))["events"])
        now += timedelta(seconds=5)
        run.status = "failed"
    monkeypatch.setattr(delivery_gate, "apply_delivery_gate", gate)
    monkeypatch.setattr(edu_auto_land, "schedule_auto_land", lambda rid: None)
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:run"],
                          iss="t", aud="pico-api", exp=0, raw={})
    result = SimpleNamespace(status="succeeded", error=None, final_text="done", token_usage=None,
                             artifact_markdown=None, change_proposal=None)
    await run_service._finish_run("atomic", principal, result, is_mobile=False)
    assert observed == []
    async with factory() as session:
        run = await session.get(RunRow, "atomic")
        assert run.status == "failed" and run.ended_at == now
        assert all("points" not in e for e in (await export_usage_events(session))["events"])


@pytest.mark.asyncio
async def test_finish_run_bills_cancel_after_initial_status_read(usage_db, monkeypatch):
    from types import SimpleNamespace

    from app import run_service
    from app.auth import Principal
    from app.db import RunRow, TaskRow, session_factory

    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="race-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="race-run", task_id="race-task", status="running"))
        await session.commit()

    async def cancel_before_finish(_session):
        async with factory() as other:
            run = await other.get(RunRow, "race-run")
            run.status = "cancelled"
            run.ended_at = datetime(2026, 12, 11, 10, tzinfo=UTC).replace(tzinfo=None)
            await other.commit()

    billed = []

    async def bill(*args, **kwargs):
        billed.append((args, kwargs))

    monkeypatch.setattr(run_service, "lock_sqlite_writer", cancel_before_finish)
    monkeypatch.setattr(run_service, "bill_stopped_run", bill)
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:run"],
                          iss="t", aud="pico", exp=0, raw={})
    result = SimpleNamespace(status="succeeded", error=None, final_text="done",
                             token_usage={"total_tokens": 7}, artifact_markdown=None,
                             change_proposal=None)
    await run_service._finish_run("race-run", principal, result, is_mobile=False)
    assert billed and billed[0][0][0] == "race-run"
    assert billed[0][0][1] == {"total_tokens": 7}


@pytest.mark.asyncio
async def test_finish_failed_run_passes_usage_failure_metadata(usage_db, monkeypatch):
    from types import SimpleNamespace

    from app import delivery_gate, edu_auto_land, run_service, usage_ledger
    from app.auth import Principal
    from app.db import RunRow, TaskRow, session_factory

    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="failure-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="failure-run", task_id="failure-task", status="running"))
        await session.commit()
    async def gate(*args, **kwargs):
        return None

    monkeypatch.setattr(delivery_gate, "apply_delivery_gate", gate)
    monkeypatch.setattr(edu_auto_land, "schedule_auto_land", lambda _run_id: None)
    captured = {}

    async def emit(*args, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(usage_ledger, "emit_llm_usage_after_run", emit)
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:run"],
                          iss="t", aud="pico", exp=0, raw={})
    result = SimpleNamespace(status="failed", error="upstream timeout", code="upstream_timeout",
                             final_text="", token_usage={"total_tokens": 7},
                             artifact_markdown=None, change_proposal=None)
    await run_service._finish_run("failure-run", principal, result, is_mobile=False)
    assert captured["failure"] == {"error_code": "upstream_timeout", "error": "upstream timeout"}


@pytest.mark.asyncio
async def test_finish_run_delivery_failure_uses_committed_failure_metadata(usage_db, monkeypatch):
    import json
    from types import SimpleNamespace

    from app import delivery_gate, edu_auto_land, run_service
    from app.auth import Principal
    from app.db import RunRow, TaskRow, UsageEventRow, append_event, session_factory
    from sqlalchemy import select

    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="delivery-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="delivery-run", task_id="delivery-task", status="running"))
        await session.commit()

    async def gate(session, run, **kwargs):
        run.status = "failed"
        run.error = "delivery artifact missing"
        await append_event(
            session,
            run.id,
            "run.status",
            {
                "status": "failed",
                "reason": "deliverable_missing_artifact",
                "user_message": run.error,
                "runtime": "fail-closed",
            },
            commit=False,
        )

    monkeypatch.setattr(delivery_gate, "apply_delivery_gate", gate)
    monkeypatch.setattr(edu_auto_land, "schedule_auto_land", lambda _run_id: None)
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:run"],
                          iss="t", aud="pico", exp=0, raw={})
    result = SimpleNamespace(status="succeeded", error=None, final_text="done",
                             token_usage={"total_tokens": 7}, artifact_markdown=None,
                             change_proposal=None)
    await run_service._finish_run("delivery-run", principal, result, is_mobile=False)

    async with factory() as session:
        row = await session.scalar(
            select(UsageEventRow).where(UsageEventRow.idempotency_key == "llm:delivery-run")
        )
        extra = json.loads(row.extra_json)
        assert extra["status"] == "failed"
        assert extra["error_code"] == "deliverable_missing_artifact"
        assert extra["error"] == "delivery artifact missing"


@pytest.mark.asyncio
async def test_finish_run_keeps_caller_failure_code_over_event_reason(usage_db, monkeypatch):
    import json
    from types import SimpleNamespace

    from app import delivery_gate, edu_auto_land, run_service
    from app.auth import Principal
    from app.db import RunRow, TaskRow, UsageEventRow, append_event, session_factory
    from sqlalchemy import select

    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="reason-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="reason-run", task_id="reason-task", status="running"))
        await session.commit()

    async def gate(session, run, **kwargs):
        await append_event(
            session,
            run.id,
            "run.status",
            {"status": "failed", "reason": "database is locked"},
            commit=False,
        )

    monkeypatch.setattr(delivery_gate, "apply_delivery_gate", gate)
    monkeypatch.setattr(edu_auto_land, "schedule_auto_land", lambda _run_id: None)
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:run"],
                          iss="t", aud="pico", exp=0, raw={})
    result = SimpleNamespace(status="failed", error="database is locked", code="upstream_timeout",
                             final_text="", token_usage={"total_tokens": 7},
                             artifact_markdown=None, change_proposal=None)
    await run_service._finish_run("reason-run", principal, result, is_mobile=False)

    async with factory() as session:
        row = await session.scalar(
            select(UsageEventRow).where(UsageEventRow.idempotency_key == "llm:reason-run")
        )
        assert json.loads(row.extra_json)["error_code"] == "upstream_timeout"


@pytest.mark.asyncio
async def test_failed_token_backfill_keeps_failure_metadata(usage_db):
    import json

    from app.auth import Principal
    from app.db import EventRow, RunRow, TaskRow, UsageEventRow, session_factory
    from app.usage_ledger import emit_llm_usage_after_run, settle_tokens_for_run
    from sqlalchemy import select

    factory = session_factory()
    async with factory() as session:
        session.add(TaskRow(id="backfill-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="backfill-run", task_id="backfill-task", status="failed",
                           error="upstream timeout",
                           token_usage_json=json.dumps({"total_tokens": 7}), model="gpt-5.6-sol"))
        await session.commit()
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:read"],
                          iss="t", aud="pico", exp=0, raw={})
    async with factory() as session:
        view = await settle_tokens_for_run(session, principal, "backfill-run")
        assert view["total_tokens"] == 7
    async with factory() as session:
        session.add(EventRow(id="backfill-status", run_id="backfill-run", seq=1,
                             type="run.status", payload_json=json.dumps(
                                 {"status": "failed", "code": "upstream_timeout",
                                  "http_status": 504})))
        await session.commit()
    await emit_llm_usage_after_run(
        "backfill-run",
        failure={"error_code": "upstream_timeout", "http_status": 504, "error": "upstream timeout"},
    )
    async with factory() as session:
        row = await session.scalar(
            select(UsageEventRow).where(UsageEventRow.idempotency_key == "llm:backfill-run")
        )
        extra = json.loads(row.extra_json)
        assert extra["status"] == "failed"
        assert extra["error_code"] == "upstream_timeout"
        assert extra["http_status"] == 504
        assert extra["error"] == "upstream timeout"


@pytest.mark.asyncio
async def test_review2_resumed_anchor_preserves_saved_release_boundary(usage_db):
    from app.db import RunRow, TaskRow, session_factory
    from app.usage_ledger import export_usage_events
    t = datetime(2026, 12, 11, tzinfo=UTC).replace(tzinfo=None)
    async with session_factory()() as session:
        session.add(TaskRow(id="resume", school_id="s", membership_id="a"))
        session.add(RunRow(id="resume", task_id="resume", status="paused", ended_at=t + timedelta(seconds=10)))
        session.add_all([UsageEventRow(id=key, idempotency_key=key, school_id="s", membership_id="a",
                                       kind="search", run_id="resume", created_at=t)
                         for key in ("anchor", "remaining")])
        await session.commit()
        first = await export_usage_events(session, limit=1)
        assert first["next"]["since"] == (t + timedelta(seconds=10)).isoformat()
        run = await session.get(RunRow, "resume")
        run.status = "running"
        await session.commit()
        session.add(UsageEventRow(id="other", idempotency_key="other", school_id="s", membership_id="b",
                                  kind="llm", created_at=t + timedelta(seconds=15)))
        run.status, run.ended_at = "succeeded", t + timedelta(seconds=20)
        await session.commit()
        page = await export_usage_events(session, **first["next"])
        assert {e["id"] for e in page["events"]} == {"other", "anchor", "remaining"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled", "paused", "succeeded", "running"])
async def test_tool_usage_counts_regardless_of_outcome(usage_db, status):
    from app.auth import Principal
    from app.db import RunRow, TaskRow, session_factory
    from app.usage_ledger import enforce_allowance, used_tokens_today
    from fastapi import HTTPException
    principal = Principal(school_id="s", membership_id="m", scopes=["ai:run"],
                          iss="t", aud="pico-api", exp=0, raw={"allowance_tokens_today": 2})
    async with session_factory()() as session:
        session.add(TaskRow(id="allowance", school_id="s", membership_id="m"))
        session.add(RunRow(id="allowance", task_id="allowance", status=status))
        await session.commit()
    for kind, model in [("search", "web_search"), ("image", "gemini-3-pro-image")]:
        await record_usage_event(school_id="s", membership_id="m", kind=kind, model=model,
                                 run_id="allowance", total_tokens=1, idempotency_key=kind, extra={"ok": True})
    async with session_factory()() as session:
        used = await used_tokens_today(session, principal)
        assert used == 2
        with pytest.raises(HTTPException):
            await enforce_allowance(session, principal)


async def test_restart_records_last_cumulative_step_once(usage_db):
    import json

    from app.db import RunRow, TaskRow, append_event, session_factory
    from app.run_service import reconcile_orphaned_runs
    from app.usage_ledger import export_usage_events
    from sqlalchemy import select

    async with session_factory()() as session:
        session.add(TaskRow(id="task", school_id="s", membership_id="m"))
        run = RunRow(id="lost", task_id="task", status="running", model="pico-deep",
                     token_usage_json='{"skill_snapshot":{"id":"skill"}}')
        session.add(run)
        await session.commit()
        await append_event(session, run.id, "run.model", {"backend_model": "gpt-5.6-sol"})
        for step, total in enumerate([110, 7120], 1):
            usage = {"prompt_tokens": total - 10, "completion_tokens": 10,
                     "total_tokens": total, "cached_tokens": 50}
            await append_event(session, run.id, "agent.step",
                               {"phase": "turn_end", "step": step, "usage": usage})
        await append_event(session, run.id, "agent.step", {"phase": "turn_start"})
        assert (await reconcile_orphaned_runs(session))["failed"] == 1
        assert (await reconcile_orphaned_runs(session))["failed"] == 0
    async with session_factory()() as session:
        run = await session.get(RunRow, "lost")
        assert run.status == "failed" and run.ended_at
        assert json.loads(run.token_usage_json) == {"skill_snapshot": {"id": "skill"}, **usage}
        row, = (await session.scalars(select(UsageEventRow))).all()
        assert row.idempotency_key == "llm:lost"
        event, = (await export_usage_events(session))["events"]
        assert "points" not in event and event["total_tokens"] == 7120
        assert event["model"] == "gpt-5.6-sol" and event["cached_tokens"] == 50
        assert event["extra"]["status"] == "failed"
        assert event["extra"]["error_code"] == "api.restart"


async def test_restart_cancelled_run_bills_saved_usage(usage_db):
    import json

    from app.db import RunRow, TaskRow, append_event, session_factory
    from app.run_service import reconcile_orphaned_runs
    from app.usage_ledger import export_usage_events

    async with session_factory()() as session:
        session.add(TaskRow(id="cancel-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="cancel-run", task_id="cancel-task", status="running",
                           cancel_requested=1, model="gpt-5.6-sol"))
        await session.commit()
        await append_event(
            session,
            "cancel-run",
            "agent.step",
            {"phase": "turn_end", "step": 1,
             "usage": {"prompt_tokens": 1000, "completion_tokens": 20, "total_tokens": 1020}},
        )
        assert (await reconcile_orphaned_runs(session))["cancelled"] == 1
    async with session_factory()() as session:
        run = await session.get(RunRow, "cancel-run")
        assert run.status == "cancelled"
        assert json.loads(run.token_usage_json)["total_tokens"] == 1020
        events = (await export_usage_events(session))["events"]
        assert len(events) == 1 and events[0]["total_tokens"] == 1020
        assert events[0]["extra"]["status"] == "cancelled"


async def test_restart_usage_sums_segments_across_resume(usage_db):
    from app.db import RunRow, TaskRow, append_event, session_factory
    from app.usage_ledger import _spent_usage_so_far

    async with session_factory()() as session:
        session.add(TaskRow(id="segment-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="segment-run", task_id="segment-task", status="running"))
        await session.commit()
        await append_event(session, "segment-run", "agent.step",
                           {"phase": "turn_end", "step": 1,
                            "usage": {"prompt_tokens": 100, "completion_tokens": 10,
                                       "total_tokens": 110}})
        await append_event(session, "segment-run", "run.resume", {"reason": "api.restart"})
        await append_event(session, "segment-run", "agent.step",
                           {"phase": "turn_end", "step": 1,
                            "usage": {"prompt_tokens": 200, "completion_tokens": 20,
                                       "total_tokens": 220}})
        usage = await _spent_usage_so_far(session, "segment-run")
        assert usage == {"prompt_tokens": 300, "completion_tokens": 30, "total_tokens": 330}


async def test_explicit_failure_code_wins_over_terminal_event_code(usage_db):
    import json

    from app.db import RunRow, TaskRow, append_event, session_factory
    from app.usage_ledger import emit_llm_usage_after_run
    from sqlalchemy import select

    async with session_factory()() as session:
        session.add(TaskRow(id="code-task", school_id="s", membership_id="m"))
        session.add(RunRow(id="code-run", task_id="code-task", status="failed",
                           error="provider failed", model="gpt-5.6-sol"))
        await session.commit()
        await append_event(session, "code-run", "run.status",
                           {"status": "failed", "code": "context.compaction_failed"})
    await emit_llm_usage_after_run(
        "code-run", token_usage={"total_tokens": 7},
        failure={"error_code": "upstream_timeout", "http_status": 504},
    )
    async with session_factory()() as session:
        row = await session.scalar(select(UsageEventRow).where(UsageEventRow.run_id == "code-run"))
        extra = json.loads(row.extra_json)
        assert extra["error_code"] == "upstream_timeout"
        assert extra["http_status"] == 504


@pytest.mark.parametrize("existing", [None, "known", "unknown"])
async def test_failure_code_stable_across_token_reads(usage_db, existing):
    from app.auth import Principal
    from app.db import RunRow, TaskRow, append_event, session_factory
    from app.usage_ledger import (
        emit_llm_usage_after_run,
        export_usage_events,
        settle_tokens_for_run,
    )

    principal = Principal(school_id="s", membership_id="m", scopes=["ai:read"],
                          iss="t", aud="pico-api", exp=0, raw={})
    async with session_factory()() as session:
        session.add(TaskRow(id="task", school_id="s", membership_id="m"))
        session.add(RunRow(id="compact", task_id="task", status="failed",
                           token_usage_json='{"total_tokens":9010}', model="gpt-5.6-sol"))
        await session.commit()
        await append_event(session, "compact", "run.status",
                           {"status": "failed", "code": "context.compaction_failed"})
    if existing:
        await record_usage_event(school_id="s", membership_id="m", kind="llm", run_id="compact",
                                 idempotency_key="llm:compact",
                                 total_tokens=9010 if existing == "known" else None,
                                 extra={"error_code": "upstream_error"})
    else:
        await emit_llm_usage_after_run("compact", source="openai_compat",
                                       failure={"error_code": "upstream_error", "http_status": 502})
    async with session_factory()() as session:
        before, = (await export_usage_events(session))["events"]
        expected = "upstream_error"
        assert before["extra"]["error_code"] == expected
        await settle_tokens_for_run(session, principal, "compact")
        after, = (await export_usage_events(session))["events"]
        assert after["extra"]["error_code"] == expected
        assert after["extra"]["status"] == "failed" and after["total_tokens"] == 9010
        assert after["id"] == before["id"] and "points" not in after


async def test_backfill_duplicate_key_only_fills_missing_failure_fields(usage_db):
    """The emitter wrote the row after settlement looked it up, before its insert."""
    import json

    event = {
        "school_id": "s", "membership_id": "m", "kind": "llm", "run_id": "r",
        "idempotency_key": "llm:r", "total_tokens": 7,
    }
    original = await record_usage_event(
        **event, extra={"status": "failed", "error_code": "upstream_timeout"}
    )
    duplicate = await record_usage_event(
        **event, source="settle-backfill",
        extra={"status": "failed", "error_code": "upstream_error", "http_status": 504},
    )
    assert duplicate.id == original.id
    extra = json.loads(duplicate.extra_json)
    assert extra["error_code"] == "upstream_timeout" and extra["http_status"] == 504
