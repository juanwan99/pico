"""edu-core#12144 (pico#2072): optional JWT claim field_id validation, propagation, ledger & export."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import (
    EXAM_GRADING_SCOPE,
    SCHOOL_RUN_SCOPE,
    Principal,
    decode_token,
    issue_test_token,
    payer_for,
)
from app.usage_ledger import (
    emit_llm_usage_after_run,
    export_usage_events,
    record_usage_event,
)
from pico_orchestrator.usage_hook import (
    bind_usage_context,
    emit_sandbox_usage,
    emit_search_usage,
    reset_usage_context,
    use_entry_of,
)

FIELD_A = "550e8400-e29b-41d4-a716-446655440000"
FIELD_B = "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
FIELD_C = "f47ac10b-58cc-4372-a567-0e02b2c3d479"


@pytest.fixture()
async def usage_db(tmp_path, monkeypatch):
    from app import db as dbmod
    from app.db import init_db
    from app.settings import get_settings

    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}")
    monkeypatch.setenv("PICO_HOOK_SERVICE_TOKEN", "svc-field-id-test")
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


def _raw_ticket(**overrides: Any) -> str:
    from app.settings import get_settings

    s = get_settings()
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "iss": s.pico_jwt_iss,
        "aud": s.pico_jwt_aud,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
        "school_id": "school-a",
        "membership_id": "m1",
        "scopes": ["ai:run", "ai:read", SCHOOL_RUN_SCOPE],
        "entry": "sidebar.propose",
        "bill": "school",
        **overrides,
    }
    return jwt.encode(payload, s.pico_jwt_secret, algorithm="HS256")


@pytest.mark.asyncio
async def test_school_and_grading_field_id_lands_and_exports_via_endpoint(usage_db) -> None:
    """Acceptance 1: bill=school & bill=grading carry valid field_id to ledger and /v1/internal/usage/export."""
    from app.db import session_factory
    from app.main import app

    async def run_one(
        *,
        scopes: list[str],
        bill: str,
        entry: str,
        field_id: str,
        key: str,
        member: str,
    ) -> str:
        tok = issue_test_token(
            school_id="school-a",
            membership_id=member,
            scopes=scopes,
            entry=entry,
            bill=bill,
            field_id=field_id,
        )
        p = decode_token(tok)
        assert p.bill_to == "school"
        assert p.raw.get("field_id") == field_id
        row = await record_usage_event(
            school_id=p.school_id,
            membership_id=p.membership_id,
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=100,
            completion_tokens=40,
            total_tokens=140,
            extra={"cached_tokens": 20},
            idempotency_key=key,
            bill_to=payer_for(p),
        )
        assert row is not None
        extra = json.loads(row.extra_json)
        assert extra["field_id"] == field_id
        assert extra["bill_to"] == "school"
        assert extra["entry"] == entry
        return row.id

    school_row_id = await asyncio.create_task(
        run_one(
            scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE],
            bill="school",
            entry="sidebar.propose",
            field_id=FIELD_A,
            key="llm:school-field-a",
            member="m-teacher-1",
        )
    )
    grading_row_id = await asyncio.create_task(
        run_one(
            scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE, EXAM_GRADING_SCOPE],
            bill="grading",
            entry="exam.score",
            field_id=FIELD_B,
            key="llm:grading-field-b",
            member="m-teacher-2",
        )
    )

    async with session_factory()() as session:
        direct = await export_usage_events(session)
    by_id = {ev["id"]: ev for ev in direct["events"]}
    assert set(by_id) == {school_row_id, grading_row_id}

    school_ev = by_id[school_row_id]
    assert school_ev["membership_id"] == "m-teacher-1"
    assert school_ev["prompt_tokens"] == 100
    assert school_ev["cached_tokens"] == 20
    assert school_ev["completion_tokens"] == 40
    assert school_ev["total_tokens"] == 140
    assert school_ev["estimated"] is False
    assert school_ev["extra"]["bill_to"] == "school"
    assert school_ev["extra"]["entry"] == "sidebar.propose"
    assert school_ev["extra"]["field_id"] == FIELD_A

    grading_ev = by_id[grading_row_id]
    assert grading_ev["membership_id"] == "m-teacher-2"
    assert grading_ev["extra"]["bill_to"] == "school"
    assert grading_ev["extra"]["entry"] == "exam.score"
    assert grading_ev["extra"]["field_id"] == FIELD_B

    # Also verify HTTP /v1/internal/usage/export returns identical shape.
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            "/v1/internal/usage/export",
            headers={"Authorization": "Bearer svc-field-id-test"},
        )
    assert resp.status_code == 200
    http_by_id = {ev["id"]: ev for ev in resp.json()["events"]}
    assert http_by_id[school_row_id]["extra"]["field_id"] == FIELD_A
    assert http_by_id[grading_row_id]["extra"]["field_id"] == FIELD_B
    assert http_by_id[school_row_id]["membership_id"] == "m-teacher-1"
    assert http_by_id[school_row_id]["cached_tokens"] == 20


@pytest.mark.asyncio
async def test_absent_null_and_historical_rows_omit_field_id(usage_db) -> None:
    """Acceptance 2 (empty/default): school without field_id, explicit None, member without field_id, and legacy rows."""
    from app.db import UsageEventRow, new_id, session_factory

    async def record_ticket(token: str, key: str) -> str:
        p = decode_token(token)
        row = await record_usage_event(
            school_id=p.school_id,
            membership_id=p.membership_id,
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            idempotency_key=key,
            bill_to=payer_for(p),
        )
        assert row is not None
        assert "field_id" not in json.loads(row.extra_json)
        return row.id

    school_omitted = await asyncio.create_task(
        record_ticket(_raw_ticket(), "llm:school-no-field")
    )
    school_null = await asyncio.create_task(
        record_ticket(_raw_ticket(field_id=None), "llm:school-null-field")
    )
    member_omitted = await asyncio.create_task(
        record_ticket(
            _raw_ticket(scopes=["ai:run", "ai:read"], bill="member"),
            "llm:member-no-field",
        )
    )
    member_null = await asyncio.create_task(
        record_ticket(
            _raw_ticket(scopes=["ai:run", "ai:read"], bill="member", field_id=None),
            "llm:member-null-field",
        )
    )

    legacy_id = new_id()
    async with session_factory()() as session:
        session.add(
            UsageEventRow(
                id=legacy_id,
                school_id="school-a",
                membership_id="m-legacy",
                kind="llm",
                model="gpt-5.6-sol",
                prompt_tokens=7,
                completion_tokens=3,
                total_tokens=10,
                tokens_unknown=0,
                estimated=0,
                source="llm",
                extra_json=json.dumps({"bill_to": "school", "entry": "sidebar.propose"}),
                idempotency_key="llm:legacy-row",
            )
        )
        await session.commit()

    async with session_factory()() as session:
        exported = await export_usage_events(session)
    by_id = {ev["id"]: ev for ev in exported["events"]}
    for rid in (school_omitted, school_null, member_omitted, member_null, legacy_id):
        assert "field_id" not in by_id[rid]["extra"]
    assert by_id[legacy_id]["membership_id"] == "m-legacy"
    assert by_id[legacy_id]["extra"] == {"bill_to": "school", "entry": "sidebar.propose"}


@pytest.mark.asyncio
async def test_member_bill_or_invalid_field_id_rejected_with_401(usage_db) -> None:
    """Acceptance 3 (role switch / out-of-bounds): member+field_id and malformed field_id return 401 auth.invalid."""
    bad_tokens: list[tuple[str, str]] = [
        (
            "member-with-valid-field-id",
            _raw_ticket(scopes=["ai:run", "ai:read"], bill="member", field_id=FIELD_A),
        ),
        ("school-empty-str", _raw_ticket(field_id="")),
        ("school-uppercase-uuid", _raw_ticket(field_id=FIELD_A.upper())),
        (
            "school-mixedcase-uuid",
            _raw_ticket(field_id="550e8400-e29b-41d4-A716-446655440000"),
        ),
        ("school-not-uuid", _raw_ticket(field_id="dept-math")),
        ("school-uuid-trailing-newline", _raw_ticket(field_id=f"{FIELD_A}\n")),
        ("school-non-str-int", _raw_ticket(field_id=12345)),
        ("school-non-str-bool", _raw_ticket(field_id=True)),
        ("school-non-str-list", _raw_ticket(field_id=[FIELD_A])),
        ("school-non-str-dict", _raw_ticket(field_id={"id": FIELD_A})),
        (
            "grading-uppercase-uuid",
            _raw_ticket(
                scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE, EXAM_GRADING_SCOPE],
                bill="grading",
                entry="exam.score",
                field_id=FIELD_B.upper(),
            ),
        ),
    ]

    for label, tok in bad_tokens:
        with pytest.raises(HTTPException) as exc:
            decode_token(tok)
        assert exc.value.status_code == 401, label
        assert exc.value.detail["code"] == "auth.invalid", label


@pytest.mark.asyncio
async def test_extra_spoof_stripped_and_non_school_channels_never_write_field_id(
    usage_db,
) -> None:
    """Acceptance 4 (anti-spoof & personal model): extra.field_id stripped; member & personal never persist field_id."""

    async def spoof_without_context() -> dict[str, Any]:
        row = await record_usage_event(
            school_id="school-a",
            membership_id="m1",
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            bill_to="school",
            extra={"field_id": FIELD_A, "ok": True},
            idempotency_key="llm:spoof-school-no-ctx",
        )
        assert row is not None
        return json.loads(row.extra_json)

    extra_no_ctx = await asyncio.create_task(spoof_without_context())
    assert "field_id" not in extra_no_ctx
    assert extra_no_ctx["bill_to"] == "school"

    async def with_school_context() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        tok = issue_test_token(
            school_id="school-a",
            membership_id="m1",
            scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE],
            bill="school",
            entry="sidebar.propose",
            field_id=FIELD_A,
        )
        decode_token(tok)
        # Caller extra tries to forge FIELD_B, context FIELD_A must win.
        school_row = await record_usage_event(
            school_id="school-a",
            membership_id="m1",
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=2,
            completion_tokens=2,
            total_tokens=4,
            bill_to="school",
            extra={"field_id": FIELD_B},
            idempotency_key="llm:ctx-a-vs-spoof-b",
        )
        # bill_to=member must never carry field_id even with context + explicit arg + extra.
        member_row = await record_usage_event(
            school_id="school-a",
            membership_id="m1",
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=2,
            completion_tokens=2,
            total_tokens=4,
            bill_to="member",
            field_id=FIELD_A,
            extra={"field_id": FIELD_B},
            idempotency_key="llm:member-blocks-field-id",
        )
        # bill_to=personal (teacher's own API) must never carry field_id even under school bind.
        bind_tok = bind_usage_context(
            school_id="school-a",
            membership_id="m1",
            bill_to="school",
            field_id=FIELD_A,
        )
        try:
            personal_row = await record_usage_event(
                school_id="school-a",
                membership_id="m1",
                kind="llm",
                model="gpt-5.6-sol",
                prompt_tokens=2,
                completion_tokens=2,
                total_tokens=4,
                bill_to="personal",
                field_id=FIELD_A,
                extra={"field_id": FIELD_B},
                idempotency_key="llm:personal-blocks-field-id",
            )
        finally:
            reset_usage_context(bind_tok)
        assert school_row is not None and member_row is not None and personal_row is not None
        return (
            json.loads(school_row.extra_json),
            json.loads(member_row.extra_json),
            json.loads(personal_row.extra_json),
        )

    school_ex, member_ex, personal_ex = await asyncio.create_task(with_school_context())
    assert school_ex["field_id"] == FIELD_A
    assert member_ex["bill_to"] == "member" and "field_id" not in member_ex
    assert personal_ex["bill_to"] == "personal" and "field_id" not in personal_ex


@pytest.mark.asyncio
async def test_cross_request_and_multi_user_isolation(usage_db) -> None:
    """Acceptance 5a: sequential requests on same context & concurrent users never leak field_id."""
    from pico_orchestrator.usage_hook import current_usage_field_id, field_id_of, valid_field_id

    assert valid_field_id(FIELD_A) == FIELD_A
    assert valid_field_id(FIELD_A.upper()) is None
    assert valid_field_id("") is None
    assert valid_field_id(None) is None

    async def sequential() -> None:
        # Request A: school with FIELD_A
        p_a = decode_token(
            issue_test_token(
                school_id="school-a",
                membership_id="m1",
                scopes=["ai:run", SCHOOL_RUN_SCOPE],
                bill="school",
                field_id=FIELD_A,
            )
        )
        assert field_id_of(p_a) == FIELD_A
        assert current_usage_field_id() == FIELD_A

        # Request B1: school without field_id (school-level) -> must clear A
        decode_token(
            issue_test_token(
                school_id="school-a",
                membership_id="m2",
                scopes=["ai:run", SCHOOL_RUN_SCOPE],
                bill="school",
            )
        )
        assert current_usage_field_id() is None
        row_b1 = await record_usage_event(
            school_id="school-a",
            membership_id="m2",
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            bill_to="school",
            idempotency_key="llm:seq-school-cleared",
        )
        assert row_b1 is not None and "field_id" not in json.loads(row_b1.extra_json)

        # Request B2: switch to FIELD_B
        decode_token(
            issue_test_token(
                school_id="school-a",
                membership_id="m3",
                scopes=["ai:run", SCHOOL_RUN_SCOPE],
                bill="school",
                field_id=FIELD_B,
            )
        )
        assert current_usage_field_id() == FIELD_B

        # Request B3: member request -> must clear B
        decode_token(
            issue_test_token(
                school_id="school-a",
                membership_id="m4",
                scopes=["ai:run"],
                bill="member",
            )
        )
        assert current_usage_field_id() is None

        # Request B4: proxy / automation principal -> must clear any field_id
        use_entry_of(p_a)
        assert current_usage_field_id() == FIELD_A
        use_entry_of(SimpleNamespace(raw={"proxy": True}, bill_to="member"))
        assert current_usage_field_id() is None
        use_entry_of(p_a)
        use_entry_of(SimpleNamespace(raw={"automation_id": "auto-1"}, bill_to="member"))
        assert current_usage_field_id() is None

    await asyncio.create_task(sequential())

    # Concurrent multi-user tasks with different departments / school-level / member
    async def worker(member: str, bill: str, fid: str | None, key: str) -> dict[str, Any]:
        scopes = ["ai:run", SCHOOL_RUN_SCOPE] if bill == "school" else ["ai:run"]
        tok = issue_test_token(
            school_id="school-a",
            membership_id=member,
            scopes=scopes,
            bill=bill,
            field_id=fid,
        )
        p = decode_token(tok)
        await asyncio.sleep(0.01)
        row = await record_usage_event(
            school_id=p.school_id,
            membership_id=p.membership_id,
            kind="llm",
            model="gpt-5.6-sol",
            prompt_tokens=3,
            completion_tokens=2,
            total_tokens=5,
            bill_to=payer_for(p),
            idempotency_key=key,
        )
        assert row is not None
        return json.loads(row.extra_json)

    res_a, res_b, res_school, res_member = await asyncio.gather(
        asyncio.create_task(worker("u1", "school", FIELD_A, "llm:conc-a")),
        asyncio.create_task(worker("u2", "school", FIELD_B, "llm:conc-b")),
        asyncio.create_task(worker("u3", "school", None, "llm:conc-school")),
        asyncio.create_task(worker("u4", "member", None, "llm:conc-member")),
    )
    assert res_a.get("field_id") == FIELD_A
    assert res_b.get("field_id") == FIELD_B
    assert "field_id" not in res_school
    assert "field_id" not in res_member


@pytest.mark.asyncio
async def test_bind_usage_context_tool_server_pi_runtime_and_run_resume(
    usage_db, monkeypatch
) -> None:
    """Acceptance 5b: bind_usage_context, ToolServer, pi_runtime, and run_resume propagate field_id."""
    from app.db import RunRow, TaskRow, session_factory
    from app.run_resume import build_spec
    from pico_orchestrator import pi_runtime
    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi.tool_server import ToolServer
    from pico_orchestrator.usage_hook import current_usage_field_id, field_id_of

    async with session_factory()() as session:
        session.add(TaskRow(id="task-ts-1", school_id="school-a", membership_id="m-school", title="ts"))
        session.add(RunRow(id="run-ts-1", task_id="task-ts-1", status="succeeded"))
        session.add(TaskRow(id="task-resume-1", school_id="school-a", membership_id="m-school", title="rs"))
        session.add(RunRow(id="run-resumed-1", task_id="task-resume-1", status="succeeded"))
        await session.commit()

    school_principal = Principal(
        school_id="school-a",
        membership_id="m-school",
        scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={"entry": "sidebar.propose", "bill": "school", "field_id": FIELD_A},
    )

    # 1) bind_usage_context: school preserves explicit or inherited; member forces None.
    async def check_bind_and_tool_emits() -> None:
        use_entry_of(school_principal)
        t_member = bind_usage_context(
            school_id="school-a",
            membership_id="m-school",
            bill_to="member",
            field_id=FIELD_A,
        )
        try:
            assert current_usage_field_id() is None
        finally:
            reset_usage_context(t_member)

        t_inherit = bind_usage_context(
            school_id="school-a",
            membership_id="m-school",
            bill_to="school",
        )
        try:
            assert current_usage_field_id() == FIELD_A
        finally:
            reset_usage_context(t_inherit)

        t_school = bind_usage_context(
            school_id="school-a",
            membership_id="m-school",
            bill_to="school",
            field_id=FIELD_B,
        )
        try:
            assert current_usage_field_id() == FIELD_B
            await emit_search_usage(
                school_principal, tool="web_search", tool_call_id="tc-search-1"
            )
            await emit_sandbox_usage(
                school_principal,
                extra={"phase": "inspect"},
                tool_call_id="tc-sandbox-1",
            )
        finally:
            reset_usage_context(t_school)

    await asyncio.create_task(check_bind_and_tool_emits())

    # 2) true_pi ToolServer passes field_id=field_id_of(self.principal) on tool callback.
    class SearchGateway:
        async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
            assert current_usage_field_id() == FIELD_A
            await emit_search_usage(principal, tool=name, tool_call_id="tc-toolserver-1")
            return {"ok": True, "retrieved": True, "sources": []}

    server = ToolServer(
        principal=school_principal,
        gateway=SearchGateway(),  # type: ignore[arg-type]
        run_id="run-ts-1",
    )
    base_url = await server.start()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{base_url}/v1/tool",
                headers={"Authorization": f"Bearer {server.token}"},
                json={"tool": "web_search", "arguments": {"query": "test"}},
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
    finally:
        await server.stop()

    # 3) pi_runtime passes field_id=field_id_of(principal) into bind_usage_context.
    pi_seen: list[str | None] = []

    class PiGateway:
        def restricted_to(self, _visible: Any) -> PiGateway:
            return self

        def list_tools(self) -> list[dict[str, Any]]:
            return [{"name": "web_search", "description": "s", "input_schema": {}}]

        async def invoke(self, principal: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
            pi_seen.append(current_usage_field_id())
            await emit_search_usage(principal, tool=name, tool_call_id="tc-piruntime-1")
            return {"ok": True, "retrieved": True, "sources": []}

    pi_principal = Principal(
        school_id="school-a",
        membership_id="m-pi",
        scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE],
        iss="pico-test-issuer",
        aud="pico-api",
        exp=9999999999,
        raw={"entry": "sidebar.propose", "bill": "school", "field_id": FIELD_C},
    )
    calls = 0

    async def fake_call_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        usage = SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8)
        if calls == 1:
            tc = SimpleNamespace(
                id="call-1",
                function=SimpleNamespace(name="web_search", arguments='{"query": "hi"}'),
            )
            msg = SimpleNamespace(content="", tool_calls=[tc])
        else:
            msg = SimpleNamespace(content="done", tool_calls=[])
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)

    fake_provider = SimpleNamespace(
        name="kimi",
        model="kimi-k2",
        api_key="k",
        base_url="http://fake",
        extra_body=None,
    )
    monkeypatch.setattr(pi_runtime, "resolve_provider", lambda: fake_provider)
    monkeypatch.setattr(pi_runtime, "_llm_client", lambda _: SimpleNamespace())
    monkeypatch.setattr(pi_runtime, "call_once", fake_call_once)
    monkeypatch.setattr(pi_runtime, "build_default_gateway", lambda _: PiGateway())
    monkeypatch.setattr(
        pi_runtime,
        "openai_tool_schemas",
        lambda *a, **k: [{"type": "function", "function": {"name": "web_search", "parameters": {}}}],
    )

    async def noop_emit(ev: str, payload: dict[str, Any]) -> None:
        del ev, payload

    async def never_cancel() -> bool:
        return False

    async def run_pi_clean_ctx() -> None:
        # Clean task: _FIELD_ID is None, so pi_runtime must pass field_id=field_id_of(principal).
        assert current_usage_field_id() is None
        res = await pi_runtime.run_pi_agent(
            prompt="search",
            principal=pi_principal,
            emit=noop_emit,
            is_cancelled=never_cancel,
            caps=RunCaps(max_steps=4, max_seconds=30, max_tokens=2000),
            history=None,
        )
        assert res.status == "succeeded"

    await asyncio.create_task(run_pi_clean_ctx())
    assert pi_seen == [FIELD_C]

    # 4) run_resume round-trip: build_spec -> Principal(**spec["principal"]) -> use_entry_of -> ledger.
    monkeypatch.setattr("pico_orchestrator.true_pi.runner.runner_enabled", lambda _: True)
    spec = build_spec(
        caps=RunCaps(max_steps=4, max_seconds=60, max_tokens=1000),
        principal=school_principal,
        conversation_id="conv-resume-1",
        task_id="task-resume-1",
    )
    assert spec is not None
    assert spec["principal"]["raw"]["field_id"] == FIELD_A

    async def resumed_task() -> None:
        # Simulate another process/task with stale context before resume restores principal.
        use_entry_of(
            SimpleNamespace(bill_to="school", raw={"entry": "sidebar.propose", "field_id": FIELD_B})
        )
        restored = use_entry_of(Principal(**spec["principal"]))
        assert field_id_of(restored) == FIELD_A
        assert current_usage_field_id() == FIELD_A
        await emit_llm_usage_after_run(
            "run-resumed-1",
            token_usage={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            school_id=restored.school_id,
            membership_id=restored.membership_id,
            model="gpt-5.6-sol",
            source="resume",
            bill_to=payer_for(restored),
        )
        # Resuming a school-level principal without field_id must clear FIELD_A.
        school_level_principal = Principal(
            school_id="school-a",
            membership_id="m-school",
            scopes=["ai:run", "ai:read", SCHOOL_RUN_SCOPE],
            iss="pico-test-issuer",
            aud="pico-api",
            exp=9999999999,
            raw={"entry": "sidebar.propose", "bill": "school"},
        )
        spec_no_field = build_spec(
            caps=RunCaps(max_steps=4, max_seconds=60, max_tokens=1000),
            principal=school_level_principal,
            conversation_id="conv-resume-2",
            task_id="task-resume-2",
        )
        assert spec_no_field is not None
        use_entry_of(Principal(**spec_no_field["principal"]))
        assert current_usage_field_id() is None

    await asyncio.create_task(resumed_task())

    async with session_factory()() as session:
        exported = await export_usage_events(session)
    by_source_and_run = {
        (ev["kind"], ev["source"], ev["run_id"], ev["extra"].get("field_id"))
        for ev in exported["events"]
    }
    assert ("search", "web_search", None, FIELD_B) in by_source_and_run
    assert ("sandbox", "sandbox", None, FIELD_B) in by_source_and_run
    assert ("search", "web_search", "run-ts-1", FIELD_A) in by_source_and_run
    assert ("search", "web_search", None, FIELD_C) in by_source_and_run
    assert ("llm", "resume", "run-resumed-1", FIELD_A) in by_source_and_run
