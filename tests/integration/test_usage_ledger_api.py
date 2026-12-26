"""Usage ledger API: cross-account isolation, honest tokens, no billing fields."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

os.environ.setdefault("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
os.environ.setdefault("PICO_ENV", "development")

from app.main import app
from app.usage_ledger import emit_llm_usage_after_run, record_usage_event


@pytest.fixture()
async def client(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("PICO_HOOK_SERVICE_TOKEN", "hook-secret-token")
    from app import db as dbmod
    from app.db import init_db
    from app.settings import get_settings

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None


async def _token(client: AsyncClient, school="school-a", member="m1", scopes=None) -> str:
    body: dict = {"school_id": school, "membership_id": member}
    if scopes is not None:
        body["scopes"] = scopes
    r = await client.post("/v1/dev/token", json=body)
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


async def _auth(client: AsyncClient, **kwargs) -> dict[str, str]:
    return {"Authorization": f"Bearer {await _token(client, **kwargs)}"}


async def _seed_export_run(run_id, school="school-a", member="m1"):
    from app.db import RunRow, TaskRow, _utcnow, session_factory
    async with session_factory()() as session:
        run = await session.get(RunRow, run_id)
        if run is None:
            task_id = f"task:{run_id}"
            session.add(TaskRow(id=task_id, school_id=school, membership_id=member))
            run = RunRow(id=run_id, task_id=task_id)
            session.add(run)
        run.status = "succeeded"
        run.ended_at = _utcnow()
        await session.commit()


async def _seed_llm(*, school: str, member: str, run_id: str, tokens: dict | None) -> str:
    await _seed_export_run(run_id, school, member)
    row = await record_usage_event(
        school_id=school,
        membership_id=member,
        kind="llm",
        model="gpt-5.6-sol",
        prompt_tokens=None if tokens is None else tokens.get("prompt_tokens"),
        completion_tokens=None if tokens is None else tokens.get("completion_tokens"),
        total_tokens=None if tokens is None else tokens.get("total_tokens"),
        tokens_unknown=tokens is None,
        estimated=bool(tokens and tokens.get("estimated")),
        task_id="task-1",
        run_id=run_id,
        source="test",
        extra={"price": 9.9, "currency": "CNY", "query_count": 1},
        idempotency_key=f"llm:{run_id}",
    )
    assert row is not None
    return row.id


async def test_cross_account_cannot_read_detail(client: AsyncClient):
    owner = await _auth(client, member="m1")
    other = await _auth(client, member="m2")
    other_school = await _auth(client, school="school-b", member="m1")

    event_id = await _seed_llm(
        school="school-a",
        member="m1",
        run_id="run-owner",
        tokens={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    )

    mine = await client.get("/v1/usage/events", headers=owner)
    assert mine.status_code == 200, mine.text
    body = mine.json()
    assert body["billing"] is False
    ids = [e["id"] for e in body["events"]]
    assert event_id in ids
    row = next(e for e in body["events"] if e["id"] == event_id)
    assert row["kind"] == "llm"
    assert row["model"] == "gpt-5.6-sol"
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (12, 8, 20)

    assert "price" not in row
    assert "currency" not in row
    assert "price" not in (row.get("extra") or {})
    assert "currency" not in (row.get("extra") or {})
    assert (row.get("extra") or {}).get("query_count") == 1
    assert (row.get("extra") or {}).get("bill_to") == "member"
    blob = mine.text.lower()
    assert "token" in blob
    assert "×" not in mine.text
    assert "÷" not in mine.text
    assert "未结算" not in mine.text

    other_list = await client.get("/v1/usage/events", headers=other)
    assert other_list.status_code == 200
    assert event_id not in [e["id"] for e in other_list.json()["events"]]

    other_school_list = await client.get("/v1/usage/events", headers=other_school)
    assert other_school_list.status_code == 200
    assert event_id not in [e["id"] for e in other_school_list.json()["events"]]

    denied = await client.get(f"/v1/usage/events/{event_id}", headers=other)
    assert denied.status_code == 404

    denied_school = await client.get(f"/v1/usage/events/{event_id}", headers=other_school)
    assert denied_school.status_code == 404

    probe = await client.get(
        "/v1/usage/events", headers=other, params={"membership_id": "m1"}
    )
    assert probe.status_code == 403

    ok = await client.get(f"/v1/usage/events/{event_id}", headers=owner)
    assert ok.status_code == 200
    assert ok.json()["event"]["id"] == event_id
    assert ok.json()["billing"] is False


async def test_admin_same_school_can_read_other_membership(client: AsyncClient):
    await _seed_llm(
        school="school-a",
        member="m1",
        run_id="run-admin",
        tokens={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    )
    admin = await _auth(client, member="admin-1", scopes=["ai:read", "ai:admin"])
    r = await client.get("/v1/usage/events", headers=admin, params={"membership_id": "m1"})
    assert r.status_code == 200, r.text
    assert any(e["run_id"] == "run-admin" for e in r.json()["events"])


async def test_honest_unknown_tokens_and_summary(client: AsyncClient):
    await _seed_llm(school="school-a", member="m1", run_id="run-unk", tokens=None)
    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers)
    assert r.status_code == 200
    row = next(e for e in r.json()["events"] if e["run_id"] == "run-unk")
    assert row["total_tokens"] is None
    assert "prompt_tokens" in row
    assert "tokens_unknown" in row

    summary = await client.get("/v1/usage/summary", headers=headers)
    assert summary.status_code == 200
    body = summary.json()
    assert body["billing"] is False
    assert "price" not in body
    assert "currency" not in body
    assert "token" in summary.text.lower()
    assert any(d["kind"] == "llm" and d["event_count"] >= 1 for d in body["days"])
    for day_row in body["days"]:
        assert "price" not in day_row
        assert "currency" not in day_row
        assert "cost" not in day_row
        assert "prompt_tokens" not in day_row
        assert "total_tokens" in day_row
        assert "unknown_count" not in day_row


async def test_idempotent_retry_does_not_duplicate(client: AsyncClient):
    a = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="pico-deep",
        prompt_tokens=5,
        completion_tokens=5,
        total_tokens=10,
        run_id="run-dup",
        source="test",
        idempotency_key="llm:run-dup",
    )
    b = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="pico-deep",
        prompt_tokens=5,
        completion_tokens=5,
        total_tokens=10,
        run_id="run-dup",
        source="test",
        idempotency_key="llm:run-dup",
    )
    assert a is not None and b is not None
    assert a.id == b.id
    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers, params={"kind": "llm"})
    matches = [e for e in r.json()["events"] if e["run_id"] == "run-dup"]
    assert len(matches) == 1


async def test_my_usage_page_is_readonly_html(client: AsyncClient):
    headers = await _auth(client)
    r = await client.get("/v1/usage", headers=headers)
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    assert "不做钱" in r.text
    assert "暂无用量记录" in r.text or "llm" in r.text
    assert "¥" not in r.text
    assert "price" not in r.text.lower()
    assert "token" in r.text.lower()
    assert "×" not in r.text
    assert "÷" not in r.text
    assert "未结算" not in r.text

async def test_search_kind_can_be_written_for_later_cards(client: AsyncClient):
    row = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="search",
        model="web_search",
        source="web_search",
        extra={"provider": "deepseek", "query_count": 1, "ok": True},
        idempotency_key="search:run-s:call-1",
        run_id="run-s",
    )
    assert row is not None
    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers, params={"kind": "search"})
    assert r.status_code == 200
    hit = next(e for e in r.json()["events"] if e["run_id"] == "run-s")
    assert hit["kind"] == "search"
    assert hit["total_tokens"] is None

async def test_emit_after_run_is_idempotent_and_unknown_without_provider(client: AsyncClient):
    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        task, run = await create_task(session, principal, "t", "hello world")
        run_id = run.id
        task_id = task.id

    await emit_llm_usage_after_run(
        run_id,
        prompt="hello world",
        completion="hi there",
        source="openai_compat",
        school_id="school-a",
        membership_id="m1",
        task_id=task_id,
    )
    await emit_llm_usage_after_run(
        run_id,
        prompt="hello world",
        completion="hi there",
        source="openai_compat",
        school_id="school-a",
        membership_id="m1",
        task_id=task_id,
    )
    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers, params={"kind": "llm"})
    matches = [e for e in r.json()["events"] if e["run_id"] == run_id]
    assert len(matches) == 1
    assert matches[0]["total_tokens"] is None
    assert "prompt_tokens" in matches[0]
    assert "tokens_unknown" in matches[0]


async def test_emit_provider_usage_is_native_not_estimated(client: AsyncClient):
    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        _task, run = await create_task(session, principal, "t", "hello")
        run_id = run.id

    await emit_llm_usage_after_run(
        run_id,
        token_usage={
            "input_tokens": 80,
            "output_tokens": 20,
            "total_tokens": 100,
            "cached_tokens": 8,
            "reasoning_tokens": 12,
        },
        source="openai_compat",
        school_id="school-a",
        membership_id="m1",
        model="gpt-5.6-sol",
    )
    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers, params={"kind": "llm"})
    row = next(e for e in r.json()["events"] if e["run_id"] == run_id)
    assert "estimated" in row
    assert "tokens_unknown" in row
    assert "prompt_tokens" in row
    assert "completion_tokens" in row
    assert "total_tokens" in row
    assert row["model"] == "gpt-5.6-sol"
    assert row["total_tokens"] == 100
    assert "cached_tokens" not in (row.get("extra") or {})
    assert "reasoning_tokens" not in (row.get("extra") or {})
    assert "price" not in (row.get("extra") or {})
    assert "token" in r.text.lower()

    hook = {"Authorization": "Bearer hook-secret-token"}
    await _seed_export_run(run_id)
    exported = await client.get(
        "/v1/internal/usage/export",
        headers=hook,
        params={"school_id": "school-a", "limit": 50},
    )
    assert exported.status_code == 200
    meter = next(e for e in exported.json()["events"] if e["run_id"] == run_id)
    assert meter["tokens_unknown"] is False
    assert meter["prompt_tokens"] == 80
    assert meter["completion_tokens"] == 20
    assert meter["total_tokens"] == 100
    assert meter["total_tokens"] == 100
    assert meter["cached_tokens"] == 8
    assert (meter.get("extra") or {}).get("reasoning_tokens") == 12
    assert "rate" not in (meter.get("extra") or {})
    assert "formula" not in (meter.get("extra") or {})
    assert "millipoints" not in (meter.get("extra") or {})


async def test_edu_export_is_service_token_only_and_paginates(client: AsyncClient):
    first = await _seed_llm(
        school="school-a",
        member="m1",
        run_id="run-export-a",
        tokens={"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
    )
    await _seed_llm(
        school="school-a",
        member="m1",
        run_id="run-export-a2",
        tokens={"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
    )
    await _seed_llm(
        school="school-b",
        member="m9",
        run_id="run-export-b",
        tokens={"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
    )
    user = await _auth(client)
    denied = await client.get("/v1/internal/usage/export", headers=user)
    assert denied.status_code == 401

    hook = {"Authorization": "Bearer hook-secret-token"}
    all_rows = await client.get("/v1/internal/usage/export", headers=hook, params={"limit": 10})
    assert all_rows.status_code == 200, all_rows.text
    body = all_rows.json()
    assert body["billing"] is False
    assert body["schema"] == "pico.usage.v1"
    assert "price" not in body
    ids = [e["id"] for e in body["events"]]
    assert first in ids
    assert any(e["school_id"] == "school-b" for e in body["events"])

    school_a = await client.get(
        "/v1/internal/usage/export",
        headers=hook,
        params={"school_id": "school-a", "limit": 1},
    )
    assert school_a.status_code == 200
    page = school_a.json()
    assert page["count"] == 1
    assert page["events"][0]["school_id"] == "school-a"
    assert page["next"] is not None
    page2 = await client.get(
        "/v1/internal/usage/export",
        headers=hook,
        params={
            "school_id": "school-a",
            "after_id": page["next"]["after_id"],
            "limit": 50,
        },
    )
    assert page2.status_code == 200
    assert page["events"][0]["id"] not in [e["id"] for e in page2.json()["events"]]


async def test_image_kind_can_be_written(client: AsyncClient):
    row = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="image",
        model="gemini-3.1-flash-image",
        tokens_unknown=True,
        source="generate_image",
        extra={"bytes": 12, "ok": True},
        idempotency_key="image:run-i:generate_image:c1",
        run_id="run-i",
    )
    assert row is not None
    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers, params={"kind": "image"})
    assert r.status_code == 200
    hit = next(e for e in r.json()["events"] if e["run_id"] == "run-i")
    assert hit["total_tokens"] is None

    assert hit["model"] == "gemini-3.1-flash-image"
    assert "tokens_unknown" in hit
    assert (hit.get("extra") or {}).get("bytes") == 12


async def test_tokens_settle_uses_ledger(client: AsyncClient):
    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    headers = await _auth(client)

    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        _task, run = await create_task(session, principal, "t", "hello")
        run_id = run.id

    await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="gpt-5.6-sol",
        prompt_tokens=400,
        completion_tokens=600,
        total_tokens=1000,
        tokens_unknown=False,
        estimated=False,
        run_id=run_id,
        source="test",
        idempotency_key=f"llm:{run_id}:tokens",
    )
    settled = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})
    assert settled.status_code == 200, settled.text
    sbody = settled.json()
    assert sbody["phase"] == "settled"
    assert sbody["total_tokens"] == 1000

    assert "token" in settled.text.lower()

    missing = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": "no-such-run"})
    assert missing.status_code == 404


async def test_tokens_settle_backfills_from_run_blob_and_conversation(client: AsyncClient):
    import json

    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    headers = await _auth(client)
    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        task, run = await create_task(session, principal, "t", "hello")
        task.conversation_id = "convo-tokens"
        run.status = "succeeded"
        run.token_usage_json = json.dumps(
            {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10}
        )
        await session.commit()
        run_id = run.id

    pending = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})
    assert pending.status_code == 200, pending.text
    body = pending.json()
    assert body["phase"] == "settled"
    assert body["total_tokens"] == 10


    convo = await client.get(
        "/v1/usage/tokens", headers=headers, params={"conversation_id": "convo-tokens"}
    )
    assert convo.status_code == 200, convo.text
    turns = convo.json()["turns"]
    assert len(turns) == 1
    assert turns[0]["run_id"] == run_id
    assert turns[0]["phase"] == "settled"
    assert turns[0]["total_tokens"] == 10


async def test_tokens_settle_updates_unknown_event_when_run_blob_has_tokens(client: AsyncClient):
    import json

    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    headers = await _auth(client)
    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        _task, run = await create_task(session, principal, "t2", "hello")
        run.status = "succeeded"
        run.token_usage_json = json.dumps(
            {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}
        )
        await session.commit()
        run_id = run.id

    await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        tokens_unknown=True,
        estimated=False,
        run_id=run_id,
        source="openai_compat",
        idempotency_key=f"llm:{run_id}",
    )
    settled = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})
    assert settled.status_code == 200, settled.text
    assert settled.json()["phase"] == "settled"
    assert settled.json()["total_tokens"] == 30


async def test_emit_true_pi_aliases_fills_ledger_and_hides_formula(client: AsyncClient):
    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        _task, run = await create_task(session, principal, "t", "hello")
        run_id = run.id

    await emit_llm_usage_after_run(
        run_id,
        token_usage={
            "input": 400,
            "output": 600,
            "totalTokens": 1000,
            "cacheRead": 50,
            "reasoning": 12,
            "cost": {"input": 0.01, "output": 0.02, "total": 0.03},
        },
        source="true_pi",
        school_id="school-a",
        membership_id="m1",
        model="gpt-5.6-sol",
    )
    headers = await _auth(client)
    teacher = await client.get("/v1/usage/events", headers=headers, params={"kind": "llm"})
    row = next(e for e in teacher.json()["events"] if e["run_id"] == run_id)
    assert row["total_tokens"] == 1000
    assert "prompt_tokens" in row
    assert "cached_tokens" not in (row.get("extra") or {})
    assert "cost" not in (row.get("extra") or {})
    assert "token" in teacher.text.lower()
    assert "×" not in teacher.text
    assert "÷" not in teacher.text

    settled = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})
    assert settled.json()["phase"] == "settled"
    assert settled.json()["total_tokens"] == 1000
    assert "token" in settled.text.lower()

    hook = {"Authorization": "Bearer hook-secret-token"}
    await _seed_export_run(run_id)
    exported = await client.get(
        "/v1/internal/usage/export",
        headers=hook,
        params={"school_id": "school-a", "limit": 50},
    )
    meter = next(e for e in exported.json()["events"] if e["run_id"] == run_id)
    assert meter["tokens_unknown"] is False
    assert meter["total_tokens"] == 1000
    assert meter["cached_tokens"] == 50
    assert (meter.get("extra") or {}).get("reasoning_tokens") == 12
    assert "cost" not in (meter.get("extra") or {})
    assert "rate" not in (meter.get("extra") or {})
    assert "formula" not in meter
    html = await client.get("/v1/usage", headers=headers)
    assert html.status_code == 200
    assert "1000" in html.text

    assert "token" in html.text.lower()
    assert "×" not in html.text
    assert "÷" not in html.text

async def test_write_path_expands_cache_split_and_keeps_total(client: AsyncClient):
    from app.auth import Principal
    from app.db import session_factory
    from app.run_service import create_task

    headers = await _auth(client)
    principal = Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )
    factory = session_factory()
    async with factory() as session:
        task, run = await create_task(session, principal, "t", "hi")
        task.conversation_id = "convo-cache"
        await session.commit()
        run_id = run.id
        task_id = task.id

    await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="gpt-5.6-sol",
        prompt_tokens=1058,
        completion_tokens=78,
        total_tokens=8816,
        tokens_unknown=False,
        estimated=False,
        task_id=task_id,
        run_id=run_id,
        source="true_pi",
        extra={"cached_tokens": 7680, "reasoning_tokens": 12},
        idempotency_key=f"llm:{run_id}",
    )
    teacher = await client.get("/v1/usage/events", headers=headers, params={"kind": "llm"})
    row = next(e for e in teacher.json()["events"] if e["run_id"] == run_id)
    assert row["total_tokens"] == 8816
    assert row["prompt_tokens"] == 8738 and row["cached_tokens"] == 7680
    assert "cached_tokens" not in (row.get("extra") or {})
    assert "token" in teacher.text.lower()

    settled = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})
    assert settled.json()["total_tokens"] == 8816

    hook = {"Authorization": "Bearer hook-secret-token"}
    await _seed_export_run(run_id)
    exported = await client.get(
        "/v1/internal/usage/export",
        headers=hook,
        params={"school_id": "school-a", "limit": 50},
    )
    meter = next(e for e in exported.json()["events"] if e["run_id"] == run_id)
    assert meter["prompt_tokens"] == 8738
    assert meter["completion_tokens"] == 78
    assert meter["total_tokens"] == 8816
    assert meter["cached_tokens"] == 7680
    assert (meter.get("extra") or {}).get("reasoning_tokens") == 12
    assert "rate" not in (meter.get("extra") or {})
    assert "formula" not in (meter.get("extra") or {})


async def test_school_bill_to_shown_to_teacher_tagged_and_in_export(client: AsyncClient):
    personal_id = await _seed_llm(
        school="school-a",
        member="m1",
        run_id="run-personal-bill",
        tokens={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
    )
    from app.db import session_factory as _sf
    from app.usage_ledger import used_tokens_today

    async with _sf()() as session:
        used_before = await used_tokens_today(session, _principal())
    await _seed_export_run("run-school-bill")
    school_row = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="gpt-4o",
        prompt_tokens=40,
        completion_tokens=8,
        total_tokens=48,
        tokens_unknown=False,
        task_id="task-1",
        run_id="run-school-bill",
        source="test",
        bill_to="school",
        idempotency_key="llm:run-school-bill",
    )
    assert school_row is not None

    # School-billed rows are the teacher's own use too, tagged by payer (edu-core#4350).
    owner = await _auth(client, member="m1")
    mine = await client.get("/v1/usage/events", headers=owner)
    assert mine.status_code == 200, mine.text
    payer = {e["id"]: e["extra"]["bill_to"] for e in mine.json()["events"]}
    assert payer[personal_id] == "member"
    assert payer[school_row.id] == "school"
    summary = await client.get("/v1/usage/summary", headers=owner)
    assert summary.status_code == 200, summary.text
    by_bill = {d["bill_to"]: d for d in summary.json()["days"]}
    assert by_bill["member"]["event_count"] == 1
    assert by_bill["school"]["event_count"] == 1
    assert by_bill["school"]["calls"] == 1
    assert "total_tokens" in by_bill["school"]

    # The allowance alone stays member-only: the school row costs the teacher nothing.
    async with _sf()() as session:
        assert await used_tokens_today(session, _principal()) == used_before

    school_tok = await _token(
        client, member="m1", scopes=["ai:run", "ai:read", "ai:school-run"]
    )
    assert school_tok

    hook = {"Authorization": "Bearer hook-secret-token"}
    exported = await client.get(
        "/v1/internal/usage/export",
        headers=hook,
        params={"school_id": "school-a", "limit": 200},
    )
    assert exported.status_code == 200, exported.text
    events = exported.json()["events"]
    personal = next(e for e in events if e["id"] == personal_id)
    school = next(e for e in events if e["id"] == school_row.id)
    assert personal["extra"]["bill_to"] == "member"
    assert school["extra"]["bill_to"] == "school"
    assert school["membership_id"] == "m1"
    assert school["billing"] is False

async def test_school_month_admin_tokens_and_calls_by_payer(client: AsyncClient):
    """Admin month read (edu-core#4350): per account × payer, tokens of known rows and the
    run's answered calls; a Beijing month, so 16:30 UTC on the last day lands next month."""
    from datetime import UTC, datetime

    from app.db import UsageEventRow
    from app.db import session_factory as _sf

    rows = [
        ("m1", "member", 100, {"calls": 3}, datetime(2026, 10, 10, 2, 0, tzinfo=UTC)),
        ("m1", "school", 40, {"calls": 2}, datetime(2026, 10, 11, 2, 0, tzinfo=UTC)),
        ("m1", "member", None, {"calls": 1}, datetime(2026, 10, 12, 2, 0, tzinfo=UTC)),
        ("m2", "member", 7, {}, datetime(2026, 10, 31, 16, 30, tzinfo=UTC)),  # 11-01 00:30 Beijing
        ("m2", "member", 9, {}, datetime(2026, 9, 30, 16, 30, tzinfo=UTC)),  # 10-01 00:30 Beijing
    ]
    for i, (member, bill, total, extra, at) in enumerate(rows):
        row = await record_usage_event(
            school_id="school-a",
            membership_id=member,
            kind="llm",
            model="gpt-4o",
            prompt_tokens=total,
            completion_tokens=0 if total is not None else None,
            total_tokens=total,
            tokens_unknown=total is None,
            run_id=f"run-month-{i}",
            source="test",
            extra=extra,
            bill_to=bill,
            idempotency_key=f"llm:run-month-{i}",
        )
        async with _sf()() as session:
            db_row = await session.get(UsageEventRow, row.id)
            db_row.created_at = at.replace(tzinfo=None)
            await session.commit()

    teacher = await _auth(client, member="m1")
    denied = await client.get("/v1/usage/school-month", headers=teacher, params={"month": "2026-10"})
    assert denied.status_code == 403

    admin = await _auth(client, member="m9", scopes=["ai:read", "ai:admin"])
    got = await client.get("/v1/usage/school-month", headers=admin, params={"month": "2026-10"})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["tz"] == "Asia/Shanghai"
    by = {(r["membership_id"], r["bill_to"]): r for r in body["rows"]}
    assert by[("m1", "member")]["total_tokens"] == 100
    assert by[("m1", "member")]["calls"] == 4
    assert by[("m1", "member")]["unknown_count"] == 1
    assert by[("m1", "school")]["total_tokens"] == 40
    assert by[("m1", "school")]["calls"] == 2
    assert by[("m2", "member")]["total_tokens"] == 9
    assert by[("m2", "member")]["calls"] == 1
    bad = await client.get("/v1/usage/school-month", headers=admin, params={"month": "10/2026"})
    assert bad.status_code == 400


async def test_api_rows_count_their_recorded_calls(client: AsyncClient):
    """An answer-extract row records the upstream requests it took (retries included); the
    month read and the daily summary count them like usage-reconcile, max(1, calls), and a
    row without ``calls`` stays one call (edu-core#4350: drill teacher 9442 vs ledger 9606)."""
    for i, extra in enumerate([{"calls": 5}, {"calls": 0}, {}]):
        await record_usage_event(
            school_id="school-a",
            membership_id="m5",
            kind="api",
            model="gemini-3.8-flash",
            prompt_tokens=10,
            completion_tokens=0,
            total_tokens=10,
            tokens_unknown=False,
            source="exam_answer_extract",
            extra=extra,
            idempotency_key=f"exam_answer_extract:school-a:calls-{i}",
        )
    await _seed_llm(school="school-a", member="m5", run_id="run-api-calls", tokens={"total_tokens": 4})

    from datetime import UTC, datetime, timedelta

    month = (datetime.now(UTC) + timedelta(hours=8)).strftime("%Y-%m")
    admin = await _auth(client, member="m9", scopes=["ai:read", "ai:admin"])
    got = await client.get("/v1/usage/school-month", headers=admin, params={"month": month})
    assert got.status_code == 200, got.text
    by = {(r["membership_id"], r["kind"]): r for r in got.json()["rows"]}
    assert by[("m5", "api")]["calls"] == 5 + 1 + 1
    assert by[("m5", "api")]["event_count"] == 3

    owner = await _auth(client, member="m5")
    summary = await client.get("/v1/usage/summary", headers=owner)
    assert summary.status_code == 200, summary.text
    api_days = [d for d in summary.json()["days"] if d.get("kind") == "api"]
    assert sum(d["calls"] for d in api_days) == 7


def _principal():
    from app.auth import Principal

    return Principal(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read"],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=0,
        raw={},
    )


async def _search_row(run_id: str) -> int | None:
    row = await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="search",
        model="web_search",
        source="web_search",
        extra={"ok": True, "query_count": 1},
        idempotency_key=f"search:{run_id}:call-1",
        run_id=run_id,
    )
    assert row is not None
    return row.total_tokens

async def test_tokens_count_up_while_the_run_goes(client: AsyncClient):
    """#1171: a running run reports 已用 from its latest turn_end total."""

    from app.db import append_event, session_factory
    from app.run_service import create_task

    headers = await _auth(client)
    async with session_factory()() as session:
        _task, run = await create_task(session, _principal(), "t", "hello")
        run.status = "running"
        run.model = "pico-fast"
        await session.commit()
        run_id = run.id
        await append_event(session, run_id, "run.model", {"backend_model": "gemini-3.8-flash"})

    first = await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})
    assert first.json() == {"phase": "live", "total_tokens": None, "run_id": run_id}

    async with session_factory()() as session:
        await append_event(session, run_id, "agent.step", {"phase": "turn_end", "step": 1,
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}})
        await append_event(session, run_id, "agent.step", {"phase": "model", "step": 2})
        await append_event(session, run_id, "agent.step", {"phase": "turn_end", "step": 2,
            "usage": {"prompt_tokens": 9000, "completion_tokens": 300, "total_tokens": 9300,
                      "cached_tokens": 4000}})
    search = await _search_row(run_id)

    live = (await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})).json()
    assert live["phase"] == "live"
    assert live["total_tokens"] == 9300 and search is None

async def test_finished_run_without_its_llm_row_is_not_settled_on_search_alone(
    client: AsyncClient,
):
    """#1171: the terminal status lands before the llm row; a search row alone is not 实际."""
    from app.db import session_factory
    from app.run_service import _utcnow, create_task

    headers = await _auth(client)
    async with session_factory()() as session:
        _task, run = await create_task(session, _principal(), "t", "hello")
        run.status = "succeeded"
        run.ended_at = _utcnow()
        await session.commit()
        run_id = run.id
    await _search_row(run_id)

    early = (await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})).json()
    assert early["phase"] == "pending"

    await emit_llm_usage_after_run(
        run_id,
        token_usage={"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
        source="test",
    )
    done = (await client.get("/v1/usage/tokens", headers=headers, params={"run_id": run_id})).json()
    assert done["phase"] == "settled"


async def test_summary_counts_actual_tokens_without_adding_cache_twice(client: AsyncClient):
    """#1173: the usage page adds up per-row totals."""

    extra = {"cached_tokens": 6000}
    await record_usage_event(
        school_id="school-a",
        membership_id="m1",
        kind="llm",
        model="gemini-3.8-flash",
        prompt_tokens=10000,
        completion_tokens=500,
        total_tokens=10500,
        source="test",
        extra=extra,
        run_id="run-sum",
        idempotency_key="llm:run-sum",
    )
    search = await _search_row("run-sum")
    llm = 10500

    headers = await _auth(client)
    days = (await client.get("/v1/usage/summary", headers=headers)).json()["days"]
    by_kind = {row["kind"]: row["total_tokens"] for row in days}
    assert by_kind["llm"] == llm
    assert by_kind["search"] == search

async def test_lane_named_llm_row_prices_on_the_lane_backend(monkeypatch):
    """#1173: a row that only names the lane is priced on that lane's backend, not GPT."""
    from app import channel_rates

    monkeypatch.setattr(channel_rates, "_lane_backend", lambda lane: "gemini-3.8-flash")
    card = channel_rates.load_rate_card()
    assert card.find(kind="llm", model="pico-fast").model == "gemini-3.8-flash"
    assert card.find(kind="llm", model="").model == "gemini-3.8-flash"
    monkeypatch.setattr(channel_rates, "_lane_backend", lambda lane: "no-such-model")
    assert card.find(kind="llm", model="pico-fast").model == "gpt-5.6-sol"


async def test_chat_run_row_records_answered_calls(client: AsyncClient):
    """edu-core#4350: one row per chat run, carrying how many requests the relay answered."""
    from app.usage_ledger import emit_llm_usage_after_run
    from pico_orchestrator import upstream

    await _seed_export_run("run-calls-1")
    for _ in range(3):
        upstream.note_answered("run-calls-1")
    await emit_llm_usage_after_run(
        "run-calls-1",
        token_usage={"prompt_tokens": 30, "completion_tokens": 3, "total_tokens": 33},
        school_id="school-a",
        membership_id="m1",
        model="gpt-4o",
    )
    hook = {"Authorization": "Bearer hook-secret-token"}
    exported = await client.get(
        "/v1/internal/usage/export", headers=hook, params={"school_id": "school-a", "limit": 200}
    )
    row = next(e for e in exported.json()["events"] if e["run_id"] == "run-calls-1")
    assert row["extra"]["calls"] == 3


async def test_failed_turn_is_on_the_bill_with_why_and_filters_by_status(client: AsyncClient):
    """edu-core#5295: a failed direct turn still writes its llm row, tagged status / error_code / http_status."""
    from app.db import session_factory
    from app.openai_compat import _finalize_run
    from app.run_service import create_task

    principal = _principal()
    factory = session_factory()
    async with factory() as session:
        _, bad = await create_task(session, principal, "t", "will fail")
        good_task, good = await create_task(session, principal, "t", "will answer")
    await _finalize_run(bad.id, status="failed", error="Read timed out after 240s", task_id=bad.task_id)
    await _finalize_run(good.id, status="succeeded", final_text="ok", task_id=good_task.id, user_prompt="will answer")

    headers = await _auth(client)
    r = await client.get("/v1/usage/events", headers=headers, params={"status": "failed"})
    assert r.status_code == 200, r.text
    failed = [e for e in r.json()["events"] if e["run_id"] in {bad.id, good.id}]
    assert [e["run_id"] for e in failed] == [bad.id]
    extra = failed[0]["extra"]
    assert extra["status"] == "failed"
    assert extra["error_code"] == "upstream_timeout"
    assert extra["http_status"] == 504
    assert "error" not in extra  # raw upstream text stays off the teacher view

    r = await client.get("/v1/usage/events", headers=headers, params={"status": "succeeded"})
    ok = [e["run_id"] for e in r.json()["events"] if e["run_id"] in {bad.id, good.id}]
    assert ok == [good.id]

    r = await client.get("/v1/usage/events", headers=headers, params={"status": "broken"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "usage.bad_status"


@pytest.mark.parametrize("outcome", ["failed", "succeeded", "cancelled", "paused"])
async def test_run_release_export_and_legacy_cursors(client, outcome):
    """#1582: three tools precede another teacher; pull before and after finalization."""
    from datetime import UTC, datetime, timedelta

    from app.db import RunRow, TaskRow, UsageEventRow, session_factory
    from app.usage_ledger import usage_event_dict

    t = datetime(2026, 12, 11, 10, tzinfo=UTC).replace(tzinfo=None)
    factory = session_factory()
    async with factory() as session:
        session.add_all([TaskRow(id="long-task", school_id="school-a", membership_id="m1"),
                         TaskRow(id="other-task", school_id="school-a", membership_id="m2")])
        session.add_all([RunRow(id="long", task_id="long-task", status="running"),
                         RunRow(id="other", task_id="other-task", status="succeeded",
                                ended_at=t + timedelta(seconds=4))])
        await session.commit()
    baseline = {}
    for i, (kind, model) in enumerate([("search", "web_search"),
                                      ("image", "gemini-3-pro-image"),
                                      ("sandbox", None), ("llm", "gpt-5.6-sol")]):
        row = await record_usage_event(school_id="school-a", membership_id="m1", kind=kind,
            model=model, run_id="long", task_id="long-task", prompt_tokens=1000,
            completion_tokens=10, total_tokens=1010, extra={"ok": True},
            idempotency_key=f"release:{kind}")
        async with factory() as session:
            stored = await session.get(UsageEventRow, row.id)
            stored.created_at = t + timedelta(seconds=i)
            await session.commit()
        baseline[row.id] = usage_event_dict(row)["total_tokens"]
    other = await record_usage_event(school_id="school-a", membership_id="m2", kind="llm",
        run_id="other", model="gpt-5.6-sol", prompt_tokens=1000, completion_tokens=0,
        total_tokens=1000, idempotency_key="release:other")
    async with factory() as session:
        stored = await session.get(UsageEventRow, other.id)
        stored.created_at = t + timedelta(seconds=4)
        await session.commit()
    hook = {"Authorization": "Bearer hook-secret-token"}
    async def pull(**params):
        response = await client.get("/v1/internal/usage/export", headers=hook, params=params)
        assert response.status_code == 200, response.text
        return response.json()
    before = await pull(limit=1)
    assert [e["id"] for e in before["events"]] == [other.id]
    assert before["events"][0]["total_tokens"] > 0
    assert before["next"] is None
    async with factory() as session:
        run = await session.get(RunRow, "long")
        run.status = outcome
        run.ended_at = t + timedelta(seconds=10)
        await session.commit()
    # Legacy cursor, and edu's last-page created_at + after_id combination.
    cursors = [{"after_id": other.id},
               {"after_id": other.id, "since": before["events"][-1]["created_at"]},
               {"since": before["events"][-1]["created_at"]}]
    for cursor in cursors:
        seen = {}
        while True:
            page = await pull(limit=1, **cursor)
            seen.update({e["id"]: e for e in page["events"]})
            if not page["next"]: break
            seconds = 4 if page["events"][-1]["id"] == other.id else 10
            assert page["next"]["since"] == (t + timedelta(seconds=seconds)).isoformat()
            cursor = page["next"]
        assert set(baseline) <= seen.keys()
        for eid, tokens in baseline.items():
            assert seen[eid]["total_tokens"] == tokens
    bill = await client.get("/v1/usage/tokens", headers=await _auth(client),
                            params={"run_id": "long"})
    assert bill.json()["total_tokens"] == 4040

    # A paused run re-enters running, then finishes: the same IDs are safe to deduplicate.
    if outcome == "paused":
        async with factory() as session:
            run = await session.get(RunRow, "long")
            run.status = "running"
            await session.commit()
        assert not set(baseline) & {e["id"] for e in (await pull())["events"]}
        async with factory() as session:
            run = await session.get(RunRow, "long")
            run.status = "succeeded"
            run.ended_at = t + timedelta(seconds=20)
            await session.commit()
        repeated = await pull(since=(t + timedelta(seconds=10)).isoformat())
        assert {e["id"] for e in repeated["events"]} == set(baseline)


async def test_failed_llm_export_keeps_usage_and_error(client):
    import json
    from datetime import UTC, datetime

    from app.db import RunRow, TaskRow, UsageEventRow, session_factory
    async with session_factory()() as session:
        session.add(TaskRow(id="failed-task", school_id="school-a", membership_id="m1"))
        session.add(RunRow(id="failed-run", task_id="failed-task", status="failed",
                           ended_at=datetime(2026, 12, 11, tzinfo=UTC), model="gpt-5.6-sol"))
        await session.commit()
    await emit_llm_usage_after_run("failed-run",
        token_usage={"prompt_tokens": 1000, "completion_tokens": 20, "total_tokens": 1020},
        failure={"error_code": "upstream_timeout", "http_status": 504, "error": "timeout"})
    exported = await client.get("/v1/internal/usage/export",
                               headers={"Authorization": "Bearer hook-secret-token"})
    event, = exported.json()["events"]
    assert "points" not in event
    assert event["total_tokens"] == 1020
    assert event["extra"]["status"] == "failed"
    assert event["extra"]["error_code"] == "upstream_timeout"
    async with session_factory()() as session:
        stored = await session.get(UsageEventRow, event["id"])
        assert (stored.prompt_tokens, stored.completion_tokens, stored.total_tokens) == (1000, 20, 1020)
        assert json.loads(stored.extra_json)["http_status"] == 504


@pytest.mark.parametrize("view", ["list", "detail", "page", "summary", "admin", "owner"])
async def test_failed_tool_views_match_export(client, view):
    from app.db import RunRow, TaskRow, session_factory
    from app.usage_ledger import owner_usage_today

    async with session_factory()() as session:
        session.add(TaskRow(id="task", school_id="school-a", membership_id="m1"))
        session.add(RunRow(id="long", task_id="task", status="running"))
        await session.commit()
    row = await record_usage_event(school_id="school-a", membership_id="m1", run_id="long",
                                   kind="search", model="web_search", total_tokens=14, extra={"ok": True})
    headers = await _auth(client)
    url = f"/v1/usage/events/{row.id}"
    before = (await client.get(url, headers=headers)).json()["event"]
    assert float(before["total_tokens"]) > 0
    async with session_factory()() as session:
        run = await session.get(RunRow, "long")
        run.status = "failed"
        await session.commit()
    hook = {"Authorization": "Bearer hook-secret-token"}
    exported, = (await client.get("/v1/internal/usage/export", headers=hook)).json()["events"]
    assert exported["id"] == row.id and exported["total_tokens"] == 14
    if view == "list":
        event, = (await client.get("/v1/usage/events", headers=headers)).json()["events"]
        assert event == before
    elif view in ("detail", "admin"):
        if view == "admin":
            headers = await _auth(client, member="admin", scopes=["ai:read", "ai:admin"])
        assert (await client.get(url, headers=headers)).json()["event"] == before
    elif view == "page":
        html = (await client.get("/v1/usage", headers=headers)).text
        assert "<td>14</td><td>long</td>" in html and "token 14" in html
    elif view == "summary":
        day, = (await client.get("/v1/usage/summary", headers=headers)).json()["days"]
        assert day["event_count"] == day["calls"] == 1
        assert day["total_tokens"] == 14
    else:
        async with session_factory()() as session:
            summary = await owner_usage_today(session)
        assert summary["kinds"][0]["total_tokens"] == summary["entries"][0]["total_tokens"] == 14

_SERVICE = {"Authorization": "Bearer hook-secret-token"}
_PROXY = {"Authorization": "Bearer pico-dev", "X-Pico-Membership-Id": "school-a:m1"}
_CHAT = {"model": "pico-fast", "messages": [{"role": "user", "content": "你好"}]}
_DENIED = {"code": "tokens.exhausted",
           "message": "今日 AI 用量已达上限，明天 0 点恢复；如需提高，请联系学校管理员"}
_RECORD = {"call_id": "c1", "school_id": "school-a", "membership_id": "m1", "conversation_id": "conv",
               "kind": "llm", "model": "deepseek-chat", "prompt_tokens": 80, "cached_tokens": 20,
               "completion_tokens": 10, "total_tokens": 90, "entry": "workbench.web", "bill_to": "member"}
_ALLOWANCE = "/v1/internal/usage/allowance?school_id=school-a&membership_id=m1"


async def _limited(client, limit, member="m1"):
    import jwt
    from app.settings import get_settings

    s = get_settings()
    claims = jwt.decode(await _token(client, member=member), s.pico_jwt_secret,
                        algorithms=["HS256"], audience=s.pico_jwt_aud)
    token = jwt.encode({**claims, "allowance_tokens_today": limit}, s.pico_jwt_secret)
    return {"Authorization": f"Bearer {token}", "X-Pico-Membership-Id": "school-a:m2"}


@pytest.fixture
def school(monkeypatch):
    from app import edu_school
    from fastapi import HTTPException

    limits = {"m1": 90, "m2": None}

    async def read(principal, path):
        assert principal.school_id == "school-a"
        assert path == "/v1/pico/membership/allowance"
        if not limits:
            raise HTTPException(502, {"code": "edu.unreachable", "message": "学校现在连不上"})
        return {"allowance_tokens_today": limits[principal.membership_id]}

    monkeypatch.setattr(edu_school, "_edu_get", read)
    return limits


@pytest.mark.parametrize("auth", [{}, {"Authorization": "Bearer wrong"}])
async def test_token_service_auth(client, auth):
    assert (await client.post("/v1/internal/usage/record", headers=auth, json=_RECORD)).status_code == 401
    assert (await client.get(_ALLOWANCE, headers=auth)).status_code == 401


async def test_token_service_record(client, school, monkeypatch):
    from app import usage_ledger

    async def record(**changes):
        return await client.post("/v1/internal/usage/record", headers=_SERVICE,
                                 json={**_RECORD, **changes})

    first = await record()
    assert first.status_code == 200 and first.json() == (await record()).json()
    for field in ("entry", "bill_to"):
        assert (await record(**{field: "unregistered"})).status_code == 422
    assert (await record(entry="workbench.unregistered")).status_code == 422
    missing = dict.fromkeys(("prompt_tokens", "cached_tokens", "completion_tokens", "total_tokens"))
    assert (await record(call_id="c2", **missing)).status_code == 200
    assert (await record(call_id="c3", bill_to="personal")).status_code == 200
    assert (await record(call_id="c4", bill_to="school")).status_code == 200
    events = (await client.get("/v1/internal/usage/export", headers=_SERVICE)).json()["events"]
    assert len(events) == 4
    for event in events:
        assert event["extra"]["entry"] == "workbench.web"
        assert event["extra"]["conversation_id"] == "conv"
        assert "points" not in event and "cached_tokens" not in event["extra"]
        for key in missing:
            assert event[key] == (None if event["tokens_unknown"] else _RECORD[key])
    assert sum(e["tokens_unknown"] for e in events) == 1
    assert (await client.get(_ALLOWANCE, headers=_SERVICE)).json() == {
        "used_tokens_today": 90, "allowance_tokens_today": 90}
    assert (await client.get(_ALLOWANCE.replace("m1", "m2"), headers=_SERVICE)).json() == {
        "used_tokens_today": 0, "allowance_tokens_today": None}

    async def failed_write(**kwargs):
        return None

    monkeypatch.setattr(usage_ledger, "_record_usage_event_inner", failed_write)
    assert (await record(call_id="c5")).status_code >= 500


async def test_token_service_record_dsh_entries(client, school):
    async def record(**changes):
        return await client.post(
            "/v1/internal/usage/record",
            headers=_SERVICE,
            json={**_RECORD, **changes},
        )

    # 无记录成员空状态
    assert (await client.get(_ALLOWANCE.replace("m1", "m2"), headers=_SERVICE)).json() == {
        "used_tokens_today": 0,
        "allowance_tokens_today": None,
    }
    # 新入口同样受服务令牌强校验
    for bad_auth in ({}, {"Authorization": "Bearer wrong"}):
        denied = await client.post(
            "/v1/internal/usage/record",
            headers=bad_auth,
            json={**_RECORD, "call_id": "c-unauth", "entry": "sidebar.lesson-chat", "bill_to": "school"},
        )
        assert denied.status_code == 401

    expected = [
        ("c-web", "workbench.web", "member", "school-a", "m1", 10),
        ("c-auto", "workbench.automation", "member", "school-a", "m1", 20),
        ("c-mobile", "workbench.mobile", "member", "school-a", "m1", 30),
        ("c-propose", "sidebar.propose", "member", "school-a", "m1", 40),
        ("c-handoff", "sidebar.handoff", "member", "school-a", "m1", 50),
        ("c-lesson", "sidebar.lesson-chat", "school", "school-a", "m1", 500),
        ("c-other-member", "sidebar.propose", "member", "school-a", "m2", 70),
        ("c-other-school", "sidebar.propose", "member", "school-b", "m1", 80),
    ]
    ids = {}
    for call_id, entry, bill_to, school_id, membership_id, tokens in expected:
        resp = await record(
            call_id=call_id,
            entry=entry,
            bill_to=bill_to,
            school_id=school_id,
            membership_id=membership_id,
            prompt_tokens=tokens,
            cached_tokens=0,
            completion_tokens=0,
            total_tokens=tokens,
        )
        assert resp.status_code == 200, (entry, resp.text)
        ids[call_id] = resp.json()["id"]

    # 幂等重放不重复写账
    replay = await record(
        call_id="c-lesson",
        entry="sidebar.lesson-chat",
        bill_to="school",
        prompt_tokens=500,
        cached_tokens=0,
        completion_tokens=0,
        total_tokens=500,
    )
    assert replay.status_code == 200 and replay.json()["id"] == ids["c-lesson"]

    # 未登记 / 越权入口与非法 bill_to 一律 422 拒收
    for bad_entry in ("", "unregistered", "workbench.unregistered", "exam.score", "hack.me"):
        bad = await record(call_id=f"bad-{bad_entry}", entry=bad_entry)
        assert bad.status_code == 422, bad_entry
        assert bad.json()["detail"]["code"] == "usage.invalid"
    assert (await record(call_id="bad-bill", entry="sidebar.propose", bill_to="grading")).status_code == 422

    # 导出按学校隔离，原样带出 entry / bill_to / source="dsh"
    exported_a = (
        await client.get("/v1/internal/usage/export?school_id=school-a", headers=_SERVICE)
    ).json()["events"]
    assert len(exported_a) == 7
    by_id = {ev["id"]: ev for ev in exported_a}
    for call_id, entry, bill_to, school_id, membership_id, tokens in expected:
        if school_id != "school-a":
            continue
        ev = by_id[ids[call_id]]
        assert ev["source"] == "dsh"
        assert ev["membership_id"] == membership_id
        assert ev["total_tokens"] == tokens
        assert ev["extra"]["entry"] == entry
        assert ev["extra"]["bill_to"] == bill_to

    # 公账 sidebar.lesson-chat (500) 不计入 m1 个人当日已用额度（10+20+30+40+50 = 150），且成员/学校互不串账
    assert (await client.get(_ALLOWANCE, headers=_SERVICE)).json() == {
        "used_tokens_today": 150,
        "allowance_tokens_today": 90,
    }
    assert (await client.get(_ALLOWANCE.replace("m1", "m2"), headers=_SERVICE)).json() == {
        "used_tokens_today": 70,
        "allowance_tokens_today": None,
    }


async def test_token_service_record_optional_field_id(client):
    base = {
        "school_id": "school-a",
        "membership_id": "m1",
        "conversation_id": "conv-field",
        "kind": "llm",
        "model": "deepseek-chat",
        "prompt_tokens": 10,
        "cached_tokens": 0,
        "completion_tokens": 2,
        "total_tokens": 12,
        "entry": "sidebar.lesson-chat",
        "bill_to": "school",
    }

    async def record(**changes):
        return await client.post(
            "/v1/internal/usage/record",
            headers=_SERVICE,
            json={**base, **changes},
        )

    field_a = "550e8400-e29b-41d4-a716-446655440000"
    field_b = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
    first = await record(call_id="field-a", field_id=field_a)
    assert first.status_code == 200, first.text
    replay = await record(call_id="field-a", field_id=field_a)
    assert replay.status_code == 200 and replay.json() == first.json()
    second = await record(call_id="field-b", membership_id="m2", field_id=field_b)
    assert second.status_code == 200, second.text
    omitted = await record(call_id="field-omitted")
    assert omitted.status_code == 200, omitted.text
    null = await record(call_id="field-null", field_id=None)
    assert null.status_code == 200, null.text
    member = await record(call_id="field-member", bill_to="member", field_id=None)
    assert member.status_code == 200, member.text

    exported = (await client.get("/v1/internal/usage/export", headers=_SERVICE)).json()["events"]
    by_id = {event["id"]: event for event in exported}
    assert by_id[first.json()["id"]]["extra"]["field_id"] == field_a
    assert by_id[second.json()["id"]]["extra"]["field_id"] == field_b
    assert by_id[second.json()["id"]]["membership_id"] == "m2"
    assert "field_id" not in by_id[omitted.json()["id"]]["extra"]
    assert "field_id" not in by_id[null.json()["id"]]["extra"]
    assert "field_id" not in by_id[member.json()["id"]]["extra"]

    for index, field_id in enumerate(("", field_a.upper(), "dept-math")):
        bad = await record(call_id=f"field-bad-{index}", field_id=field_id)
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "usage.invalid"
    bad_bill = await record(call_id="field-bad-bill", bill_to="member", field_id=field_a)
    assert bad_bill.status_code == 422
    assert bad_bill.json()["detail"]["code"] == "usage.invalid"


@pytest.mark.parametrize("door", ["mobile", "retry", "web", "sidebar"])
async def test_token_gate_before_new_run(client, school, monkeypatch, door):
    from app import run_service
    from app.db import RunRow, session_factory
    from sqlalchemy import select

    async def forbidden(*args, **kwargs):
        pytest.fail("reached model or background")

    monkeypatch.setattr(run_service, "start_run_background", forbidden)
    monkeypatch.setattr("app.openai_compat._day_use_system_block", forbidden)
    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", forbidden)
    await _seed_llm(school="school-a", member="m1", run_id="used", tokens={"total_tokens": 90})
    headers = await _limited(client, 90)
    if door == "mobile":
        r = await client.post("/v1/tasks", headers=headers, json={"prompt": "做", "source": "mobile"})
    elif door == "retry":
        r = await client.post("/v1/runs/used/retry", headers=headers)
    else:
        r = await client.post("/v1/chat/completions", headers=_PROXY if door == "web" else headers,
                              json={**_CHAT, "stream": door == "web"})
        assert r.json().get("error") == r.json()["detail"]
    assert (r.status_code, r.json().get("detail")) == (403, _DENIED)
    async with session_factory()() as session:
        assert (await session.scalars(select(RunRow.id))).all() == ["used"]


async def test_token_school_unreachable(client, school, monkeypatch):
    school.clear()

    async def forbidden(*args, **kwargs):
        pytest.fail("school failure must precede model")

    monkeypatch.setattr("app.openai_compat._day_use_system_block", forbidden)
    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", forbidden)
    web = await client.post("/v1/chat/completions", headers=_PROXY, json={**_CHAT, "stream": True})
    for response in [await client.get(_ALLOWANCE, headers=_SERVICE), web]:
        assert response.status_code == 502
        assert response.json()["detail"] == {"code": "edu.unreachable", "message": "学校现在连不上"}
    assert web.json().get("error") == web.json()["detail"]


async def test_token_retry_concurrent_then_resend(client, monkeypatch):
    import asyncio

    from app import run_service

    starts = []

    async def start(rid, principal):
        starts.append(rid)

    monkeypatch.setattr(run_service, "start_run_background", start)
    await _seed_llm(school="school-a", member="m1", run_id="used", tokens={"total_tokens": 90})
    url = "/v1/runs/used/retry"
    headers = await _limited(client, 91)
    a, b = await asyncio.gather(*(client.post(url, headers=headers) for _ in range(2)))
    c = await client.post(url, headers=await _limited(client, 0))
    assert [a.status_code, b.status_code, c.status_code] == [200] * 3
    assert a.json()["run"]["id"] == b.json()["run"]["id"] == c.json()["run"]["id"]
    assert starts == [a.json()["run"]["id"]]


async def test_token_export_estimate_and_missing(client):
    for rid, tokens in [("estimate", {"estimated": True, "total_tokens": 4}), ("missing", None)]:
        await _seed_llm(school="school-a", member="m1", run_id=rid, tokens=tokens)
    events = (await client.get("/v1/internal/usage/export", headers=_SERVICE)).json()["events"]
    assert len(events) == 2
    for event in events:
        assert event["tokens_unknown"] and not event["estimated"]
        assert "points" not in event
        assert all(event[k] is None for k in ("prompt_tokens", "cached_tokens", "completion_tokens", "total_tokens"))
        view = await client.get("/v1/usage/tokens", headers=await _auth(client),
                                params={"run_id": event["run_id"]})
        assert view.json()["phase"] == "settled" and view.json()["total_tokens"] is None


async def test_token_export_reads_stored_estimated_flag(client):
    from app.db import UsageEventRow, session_factory

    async with session_factory()() as session:
        session.add(UsageEventRow(
            school_id="school-a", membership_id="m1", kind="llm", idempotency_key="historical",
            estimated=1, prompt_tokens=15, completion_tokens=3, total_tokens=18,
        ))
        await session.commit()
    row, = (await client.get("/v1/internal/usage/export", headers=_SERVICE)).json()["events"]
    assert row["estimated"] is True and "points" not in row
    assert (row["prompt_tokens"], row["cached_tokens"], row["completion_tokens"], row["total_tokens"]) == (15, None, 3, 18)


async def test_web_limit_changes_during_turn_apply_to_next_turn(client, school, monkeypatch):
    from pico_orchestrator.run_types import RunResult

    calls = []

    async def collect(prompt, principal, *args, **kwargs):
        calls.append(principal.membership_id)
        school["m1"] = 0
        return RunResult(status="succeeded", final_text="已完成", token_usage={"total_tokens": 2})

    monkeypatch.setattr("app.openai_compat._run_and_collect", collect)
    school["m1"] = 1
    response = await client.post("/v1/chat/completions", headers=_PROXY, json=_CHAT)
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == "已完成"
    response = await client.post("/v1/chat/completions", headers=_PROXY, json=_CHAT)
    assert response.status_code == 403 and response.json()["detail"] == _DENIED
    response = await client.post("/v1/chat/completions", headers={
        **_PROXY, "X-Pico-Membership-Id": "school-a:m2",
    }, json=_CHAT)
    assert response.status_code == 200, response.text
    assert calls == ["m1", "m2"]
