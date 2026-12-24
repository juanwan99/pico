"""M2 B2-B4 regressions: conversation binding, finalize parity, artifacts."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import issue_test_token
from app.db import (
    ArtifactRow,
    ChangeProposalRow,
    EventRow,
    RunRow,
    TaskRow,
    init_db,
    new_id,
    session_factory,
)
from app.main import app
from app.openai_compat import (
    ChatCompletionRequest,
    ChatMessage,
    _finalize_run,
    chat_completions,
)
from app.run_service import reconcile_orphaned_runs, request_cancel
from app.settings import Settings, get_settings
from pico_orchestrator.run_types import RunResult


@pytest.mark.asyncio
async def test_running_cancel_is_immediately_terminal_and_sticky(tmp_path, monkeypatch) -> None:
    db = tmp_path / "durable-cancel.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    factory = session_factory()
    async with factory() as session:
        task = TaskRow(
            id=new_id(),
            school_id="school-a",
            membership_id="member-a",
            title="cancel",
        )
        run = RunRow(id=new_id(), task_id=task.id, status="running")
        terminal = RunRow(id=new_id(), task_id=task.id, status="succeeded")
        session.add_all((task, run, terminal))
        await session.commit()
        first_cancel = await request_cancel(session, run)
        assert first_cancel.run.cancel_requested == 1
        assert first_cancel.run.status == "cancelled"
        assert first_cancel.run.ended_at is not None
        assert first_cancel.request_recorded is True
        assert first_cancel.status_changed is True

        repeated_cancel = await request_cancel(session, first_cancel.run)
        assert repeated_cancel.run.status == "cancelled"
        assert repeated_cancel.request_recorded is False
        assert repeated_cancel.status_changed is False

        with pytest.raises(ValueError, match="already terminal"):
            await request_cancel(session, terminal)
        assert terminal.cancel_requested == 0

    await _finalize_run(run.id, status="succeeded", final_text="late success")
    async with factory() as session:
        persisted = await session.get(RunRow, run.id)
        assert persisted is not None
        assert persisted.status == "cancelled"


@pytest.mark.asyncio
async def test_startup_reconciliation_finalizes_ownerless_runs(tmp_path, monkeypatch) -> None:
    db = tmp_path / "orphan-reconciliation.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    from app import db as dbmod
    from sqlalchemy import select

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    factory = session_factory()
    async with factory() as session:
        task = TaskRow(
            id=new_id(),
            school_id="school-a",
            membership_id="member-a",
            title="orphans",
        )
        cancelled = RunRow(
            id=new_id(), task_id=task.id, status="running", cancel_requested=1
        )
        failed = RunRow(id=new_id(), task_id=task.id, status="preparing")
        terminal = RunRow(id=new_id(), task_id=task.id, status="succeeded")
        session.add_all((task, cancelled, failed, terminal))
        await session.commit()
        counts = await reconcile_orphaned_runs(session)
        assert counts == {"cancelled": 1, "failed": 1, "resumable": 0}

    async with factory() as session:
        assert (await session.get(RunRow, cancelled.id)).status == "cancelled"
        failed_row = await session.get(RunRow, failed.id)
        assert failed_row is not None
        assert failed_row.status == "failed"
        assert failed_row.ended_at is not None
        assert "API restart" in (failed_row.error or "")
        assert (await session.get(RunRow, terminal.id)).status == "succeeded"
        events = list(
            (
                await session.execute(
                    select(EventRow).where(
                        EventRow.run_id.in_((cancelled.id, failed.id)),
                        EventRow.type == "run.status",
                    )
                )
            ).scalars()
        )
        assert {event.payload["status"] for event in events} == {"cancelled", "failed"}
        failed_events = [e for e in events if e.payload.get("status") == "failed"]
        assert failed_events, "restart reconciliation must emit failed run.status"
        um = failed_events[0].payload.get("user_message") or ""
        assert "重新运行" in um or "重启" in um or "维护" in um
        assert "owner was lost" not in um.lower()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "m2-b2-b4.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    # HANDOFF-WB-PI: multi-step default = Pi (no transitional loop / no kimi required)
    monkeypatch.setenv("PICO_PI_AGENT_RUNTIME", "1")
    monkeypatch.setenv("PICO_LEGACY_KIMI_AGENT_RUNTIME", "0")
    monkeypatch.setenv("PICO_KIMI_AGENT_RUNTIME", "0")
    monkeypatch.setenv("PICO_LEGACY_AGENT_LOOP_EMERGENCY", "0")

    from app import db as dbmod
    from app.settings import get_settings

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None

    with TestClient(app) as test_client:
        yield test_client


def _headers(client: TestClient, membership_id: str) -> dict[str, str]:
    response = client.post(
        "/v1/dev/token",
        json={"school_id": "school-a", "membership_id": membership_id},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _stub_provider(monkeypatch, text: str) -> None:
    async def fake_stream_chat(*_args, **_kwargs) -> AsyncIterator[str]:
        midpoint = max(1, len(text) // 2)
        yield text[:midpoint]
        yield text[midpoint:]

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", fake_stream_chat)


def _stub_agent(monkeypatch, result: RunResult) -> None:
    """Stub default multi-step kernel (Pi) without importing legacy kimi_runtime."""
    import pico_orchestrator.runtime as rt

    async def fake_pi(*, emit, **_kwargs) -> RunResult:
        await emit("run.status", {"status": "running", "runtime": "pi-agent"})
        await emit("run.status", {"status": result.status, "runtime": "pi-agent"})
        return result

    monkeypatch.setattr(rt, "_PI_IMPL", fake_pi)


@pytest.mark.asyncio
async def test_agent_runtime_canary_gate_routes_only_allowlisted_membership(
    tmp_path,
    monkeypatch,
) -> None:
    """Pi canary: off/miss fail closed; joint allowlist hits Pi (no kimi import)."""
    import pico_orchestrator.runtime as rt

    db = tmp_path / "runtime-flag.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")

    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    calls: list[str] = []

    async def pi_runtime(*, emit, **_kwargs) -> RunResult:
        calls.append("pi")
        await emit("run.status", {"status": "running", "runtime": "pi-agent"})
        await emit("run.status", {"status": "succeeded", "runtime": "pi-agent"})
        return RunResult(status="succeeded", final_text="pi")

    monkeypatch.setattr(rt, "_PI_IMPL", pi_runtime)
    base_settings = Settings(
        _env_file=None,
        pico_pi_agent_runtime=False,
        pico_legacy_kimi_agent_runtime=False,
        pico_kimi_agent_runtime=False,
        pico_pi_agent_canary_membership_ids="school-a:member-runtime-flag",
    )
    token = issue_test_token(
        school_id="school-a",
        membership_id="member-runtime-flag",
        settings=base_settings,
    )

    async def complete(settings: Settings, conversation: str) -> dict:
        response = await chat_completions(
            ChatCompletionRequest(
                model="pico-agent",
                stream=False,
                messages=[ChatMessage(role="user", content="hello")],
            ),
            authorization=f"Bearer {token}",
            x_conversation_id=conversation,
            x_workspace_id=None,
            x_pico_membership_id=None,
            settings=settings,
        )
        if isinstance(response, JSONResponse):
            # A failed run is a 5xx with a machine code, not a 200 (#1195).
            return {"status": response.status_code, **json.loads(response.body)}
        return response

    # RUNTIME off → fail closed (no loop)
    off = await complete(base_settings, "conversation-old-runtime")
    assert off["status"] == 502 and off["error"]["code"] == "upstream_error"
    assert "KA-4 HARD" in str(off)
    not_allowlisted_settings = Settings(
        _env_file=None,
        pico_pi_agent_runtime=True,
        pico_legacy_kimi_agent_runtime=False,
        pico_kimi_agent_runtime=False,
        pico_pi_agent_canary_membership_ids="school-a:another-member",
    )
    miss = await complete(not_allowlisted_settings, "conversation-not-allowlisted-runtime")
    assert "KA-4 HARD" in str(miss)
    bare_membership_settings = Settings(
        _env_file=None,
        pico_pi_agent_runtime=True,
        pico_legacy_kimi_agent_runtime=False,
        pico_kimi_agent_runtime=False,
        pico_pi_agent_canary_membership_ids="member-runtime-flag",
    )
    bare = await complete(bare_membership_settings, "conversation-bare-membership-runtime")
    assert "KA-4 HARD" in str(bare)
    allowlisted_settings = Settings(
        _env_file=None,
        pico_pi_agent_runtime=True,
        pico_legacy_kimi_agent_runtime=False,
        pico_kimi_agent_runtime=False,
        pico_pi_agent_canary_membership_ids="school-a:member-runtime-flag",
    )
    hit = await complete(allowlisted_settings, "conversation-pi-runtime")
    assert hit["choices"][0]["message"]["content"] == "pi"
    assert calls == ["pi"]


def _complete(
    client: TestClient,
    headers: dict[str, str],
    *,
    conversation_id: str,
    stream: bool,
) -> str:
    response = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "gpt-5.6-sol",
            "stream": stream,
            "messages": [
                {
                    "role": "user",
                    "content": f"【Pico-Convo:{conversation_id}】\n创建 report.csv",
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    if stream:
        assert "data: [DONE]" in response.text
    else:
        assert response.json()["choices"][0]["finish_reason"] == "stop"

    tasks = client.get(
        "/v1/tasks",
        headers=headers,
        params={"conversation_id": conversation_id},
    )
    assert tasks.status_code == 200, tasks.text
    rows = tasks.json()["tasks"]
    assert len(rows) == 1
    return rows[0]["id"]


def test_pending_conversation_rebind_is_membership_scoped(client, monkeypatch) -> None:
    _stub_provider(monkeypatch, "ok")
    member_a = _headers(client, "member-a")
    member_b = _headers(client, "member-b")
    pending_id = "pending_shared_client_id"
    real_id = "librechat_real_conversation"

    task_a = _complete(
        client,
        member_a,
        conversation_id=pending_id,
        stream=False,
    )
    task_b = _complete(
        client,
        member_b,
        conversation_id=pending_id,
        stream=False,
    )

    rebound = client.post(
        "/v1/tasks/rebind-conversation",
        headers=member_a,
        json={
            "from_conversation_id": pending_id,
            "to_conversation_id": real_id,
        },
    )
    assert rebound.status_code == 200, rebound.text
    assert rebound.json() == {
        "updated": 1,
        "from": pending_id,
        "to": real_id,
    }

    a_real = client.get("/v1/tasks", headers=member_a, params={"conversation_id": real_id})
    a_pending = client.get(
        "/v1/tasks",
        headers=member_a,
        params={"conversation_id": pending_id},
    )
    b_real = client.get("/v1/tasks", headers=member_b, params={"conversation_id": real_id})
    b_pending = client.get(
        "/v1/tasks",
        headers=member_b,
        params={"conversation_id": pending_id},
    )

    assert [task["id"] for task in a_real.json()["tasks"]] == [task_a]
    assert a_pending.json()["tasks"] == []
    assert b_real.json()["tasks"] == []
    assert [task["id"] for task in b_pending.json()["tasks"]] == [task_b]

    repeated = client.post(
        "/v1/tasks/rebind-conversation",
        headers=member_a,
        json={
            "from_conversation_id": pending_id,
            "to_conversation_id": real_id,
        },
    )
    assert repeated.status_code == 200
    assert repeated.json()["updated"] == 0


def test_conversation_filter_applies_before_account_task_limit(client) -> None:
    owner = _headers(client, "member-history-limit")
    outsider = _headers(client, "member-history-outsider")
    target_id = new_id()
    target_conversation_id = "conversation-older-than-account-window"

    async def seed_tasks() -> None:
        base = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None)
        factory = session_factory()
        async with factory() as session:
            session.add(
                TaskRow(
                    id=target_id,
                    school_id="school-a",
                    membership_id="member-history-limit",
                    title="需要从历史找回的任务",
                    conversation_id=target_conversation_id,
                    created_at=base,
                )
            )
            session.add_all(
                [
                    TaskRow(
                        id=new_id(),
                        school_id="school-a",
                        membership_id="member-history-limit",
                        title=f"更新任务 {index}",
                        conversation_id=f"newer-conversation-{index}",
                        created_at=base + timedelta(minutes=index + 1),
                    )
                    for index in range(55)
                ]
            )
            await session.commit()

    client.portal.call(seed_tasks)

    account_window = client.get("/v1/tasks", headers=owner)
    assert account_window.status_code == 200, account_window.text
    account_rows = account_window.json()["tasks"]
    assert len(account_rows) == 50
    assert target_id not in {task["id"] for task in account_rows}

    historical = client.get(
        "/v1/tasks",
        headers=owner,
        params={"conversation_id": target_conversation_id},
    )
    assert historical.status_code == 200, historical.text
    assert [task["id"] for task in historical.json()["tasks"]] == [target_id]

    hidden = client.get(
        "/v1/tasks",
        headers=outsider,
        params={"conversation_id": target_conversation_id},
    )
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["tasks"] == []


def test_proxy_membership_header_is_required_and_cannot_conflict(client, monkeypatch, unlimited_school) -> None:
    body = {
        "model": "gpt-5.6-sol",
        "stream": False,
        "messages": [{"role": "user", "content": "【Pico-User:forged】hello"}],
    }
    missing = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer pico-dev"},
        json=body,
    )
    assert missing.status_code == 403

    conflict = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer pico-dev",
            "X-Pico-Membership-Id": "real-member",
        },
        json=body,
    )
    assert conflict.status_code == 403

    async def collect(*args, **kwargs):
        return RunResult(status="succeeded", final_text="ok", error="")

    monkeypatch.setattr("app.openai_compat._run_and_collect", collect)
    legacy = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer pico-dev",
            "X-Pico-Membership-Id": "627bcf3a-a9a8-4047-afcc-3d4878e2a7af:aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        },
        json={
            "model": "pico-fast",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": "【Pico-User:6a89177627f74adf4b5487b4】hello",
                }
            ],
        },
    )
    assert legacy.status_code == 200, legacy.text


def test_non_stream_agent_reuses_one_run_and_preserves_failure(client, monkeypatch) -> None:
    _stub_agent(
        monkeypatch,
        RunResult(status="failed", final_text="", error="provider unavailable"),
    )
    owner = _headers(client, "member-agent-failure")
    conversation_id = "conversation-agent-failure"

    response = client.post(
        "/v1/chat/completions",
        headers=owner,
        json={
            "model": "pico-agent",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": f"【Pico-Convo:{conversation_id}】\nhello",
                }
            ],
        },
    )
    # A failed run answers 502 + machine code, never 200 with the error as text (#1195).
    assert response.status_code == 502, response.text
    err = response.json()["error"]
    assert err["code"] == "upstream_error" and err["retryable"] is True
    assert err["detail"] == "provider unavailable"

    tasks = client.get(
        "/v1/tasks",
        headers=owner,
        params={"conversation_id": conversation_id},
    )
    rows = tasks.json()["tasks"]
    assert len(rows) == 1

    runs = client.get(f"/v1/tasks/{rows[0]['id']}/runs", headers=owner)
    run_rows = runs.json()["runs"]
    assert len(run_rows) == 1
    assert run_rows[0]["status"] == "failed"
    assert run_rows[0]["error"] == "provider unavailable"


def test_failed_run_retry_creates_distinct_auditable_run(client, monkeypatch) -> None:
    _stub_agent(
        monkeypatch,
        RunResult(status="failed", final_text="", error="provider unavailable"),
    )
    owner = _headers(client, "member-retry-owner")
    outsider = _headers(client, "member-retry-outsider")
    conversation_id = "conversation-failed-retry"

    failed = client.post(
        "/v1/chat/completions",
        headers=owner,
        json={
            "model": "pico-agent",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"【Pico-Convo:{conversation_id}】\n"
                        "【Pico-Skill:skill.chat】\n请完成这个任务"
                    ),
                }
            ],
        },
    )
    assert failed.status_code == 502, failed.text

    tasks = client.get(
        "/v1/tasks",
        headers=owner,
        params={"conversation_id": conversation_id},
    ).json()["tasks"]
    assert len(tasks) == 1
    task_id = tasks[0]["id"]
    source_run = client.get(f"/v1/tasks/{task_id}/runs", headers=owner).json()["runs"][0]
    assert source_run["status"] == "failed"

    started: list[str] = []

    async def record_background_start(run_id: str, _principal) -> None:
        started.append(run_id)

    monkeypatch.setattr("app.run_service.start_run_background", record_background_start)

    response = client.post(f"/v1/runs/{source_run['id']}/retry", headers=owner)

    assert response.status_code == 200, response.text
    retry_run = response.json()["run"]
    assert response.json()["retried_from_run_id"] == source_run["id"]
    assert retry_run["id"] != source_run["id"]
    assert retry_run["task_id"] == source_run["task_id"]
    assert retry_run["status"] == "queued"
    assert retry_run["prompt"] == source_run["prompt"]
    assert retry_run["token_usage"]["skill_snapshot"] == source_run["token_usage"][
        "skill_snapshot"
    ]
    assert started == [retry_run["id"]]

    runs = client.get(f"/v1/tasks/{task_id}/runs", headers=owner).json()["runs"]
    assert {run["id"] for run in runs} == {source_run["id"], retry_run["id"]}
    assert {run["id"]: run["status"] for run in runs} == {
        source_run["id"]: "failed",
        retry_run["id"]: "queued",
    }

    source_events = client.get(
        f"/v1/runs/{source_run['id']}/events",
        headers=owner,
    ).json()["events"]
    retry_events = client.get(
        f"/v1/runs/{retry_run['id']}/events",
        headers=owner,
    ).json()["events"]
    assert source_events[-1]["type"] == "run.retry_requested"
    assert source_events[-1]["payload"] == {"retry_run_id": retry_run["id"]}
    assert len(retry_events) == 1
    assert retry_events[0]["type"] == "run.retry_created"
    assert retry_events[0]["payload"] == {"source_run_id": source_run["id"]}

    assert client.post(f"/v1/runs/{source_run['id']}/retry", headers=outsider).status_code == 404
    assert client.post(f"/v1/runs/{source_run['id']}/retry", headers=owner).json()["run"]["id"] == retry_run["id"]
    assert client.post(f"/v1/runs/{retry_run['id']}/retry", headers=owner).status_code == 409


def test_succeeded_run_retry_creates_distinct_run(client, monkeypatch) -> None:
    """H8: terminal succeeded runs may be re-run (再跑一次)."""
    _stub_agent(
        monkeypatch,
        RunResult(status="succeeded", final_text="ok", error=""),
    )
    owner = _headers(client, "member-retry-ok")
    conversation_id = "conversation-succeeded-retry"

    ok = client.post(
        "/v1/chat/completions",
        headers=owner,
        json={
            "model": "pico-agent",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"【Pico-Convo:{conversation_id}】\n"
                        "【Pico-Skill:skill.chat】\n请完成这个任务"
                    ),
                }
            ],
        },
    )
    assert ok.status_code == 200, ok.text

    tasks = client.get(
        "/v1/tasks",
        headers=owner,
        params={"conversation_id": conversation_id},
    ).json()["tasks"]
    task_id = tasks[0]["id"]
    source_run = client.get(f"/v1/tasks/{task_id}/runs", headers=owner).json()["runs"][0]
    assert source_run["status"] == "succeeded"

    started: list[str] = []

    async def record_background_start(run_id: str, _principal) -> None:
        started.append(run_id)

    monkeypatch.setattr("app.run_service.start_run_background", record_background_start)

    response = client.post(f"/v1/runs/{source_run['id']}/retry", headers=owner)
    assert response.status_code == 200, response.text
    retry_run = response.json()["run"]
    assert retry_run["id"] != source_run["id"]
    assert retry_run["status"] == "queued"
    assert started == [retry_run["id"]]


def test_skill_write_s7_records_snapshot_and_existing_change_path(client, monkeypatch) -> None:
    _stub_agent(
        monkeypatch,
        RunResult(status="succeeded", final_text="建议把一班名称改为星辰一班。"),
    )
    owner = _headers(client, "member-skill-write-s7")
    conversation_id = "conversation-skill-write-s7"

    response = client.post(
        "/v1/chat/completions",
        headers=owner,
        json={
            "model": "gpt-5.6-sol",
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "【Pico-Convo:conversation-skill-write-s7】\n"
                        "【Pico-Skill:skill.write_s7】\n"
                        "提出一个班级改名申请"
                    ),
                }
            ],
        },
    )
    assert response.status_code == 200, response.text

    tasks = client.get(
        "/v1/tasks",
        headers=owner,
        params={"conversation_id": conversation_id},
    )
    task_id = tasks.json()["tasks"][0]["id"]
    runs = client.get(f"/v1/tasks/{task_id}/runs", headers=owner)
    run = runs.json()["runs"][0]
    snapshot = run["token_usage"]["skill_snapshot"]
    assert snapshot["id"] == "skill-write-s7"
    assert snapshot["tools"] == ["pico_propose_change"]
    assert snapshot["requires_s7"] is True

    changes = client.get(
        "/v1/changes",
        headers=owner,
        params={"task_id": task_id, "status": "proposed"},
    )
    assert changes.status_code == 200, changes.text
    rows = changes.json()["changes"]
    assert len(rows) == 1
    assert rows[0]["run_id"] == run["id"]
    assert rows[0]["payload"]["skill_snapshot"]["id"] == "skill-write-s7"

    events = client.get(f"/v1/runs/{run['id']}/events", headers=owner)
    event_types = [event["type"] for event in events.json()["events"]]
    assert "skill.snapshot" in event_types
    assert "change.proposed" in event_types


@pytest.mark.asyncio
async def test_direct_stream_aclose_finalizes_run_as_cancelled(tmp_path, monkeypatch) -> None:
    db = tmp_path / "stream-aclose.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")

    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    settings = Settings()

    async def slow_stream(*_args, **_kwargs) -> AsyncIterator[str]:
        yield "partial"
        await asyncio.Event().wait()

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", slow_stream)
    token = issue_test_token(
        school_id="school-a",
        membership_id="member-stream-close",
        settings=settings,
    )
    response = await chat_completions(
        ChatCompletionRequest(
            model="gpt-5.6-sol",
            stream=True,
            messages=[
                ChatMessage(
                    role="user",
                    content="【Pico-Convo:conversation-stream-close】hello",
                )
            ],
        ),
        authorization=f"Bearer {token}",
        x_conversation_id=None,
        x_workspace_id=None,
        x_pico_membership_id=None,
        settings=settings,
    )

    iterator = response.body_iterator
    await anext(iterator)
    partial = await anext(iterator)
    assert b"partial" in partial
    await iterator.aclose()

    factory = session_factory()
    async with factory() as session:
        from sqlalchemy import select

        task = (
            await session.execute(
                select(TaskRow).where(
                    TaskRow.conversation_id == "conversation-stream-close"
                )
            )
        ).scalar_one()
        run = (
            await session.execute(select(RunRow).where(RunRow.task_id == task.id))
        ).scalar_one()
        assert run.status == "cancelled"
        assert run.cancel_requested == 1
        assert run.error == "stream disconnected"


@pytest.mark.asyncio
async def test_agent_stream_polls_ledger_cancel_request(tmp_path, monkeypatch) -> None:
    db = tmp_path / "agent-cancel-poll.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")

    from app import db as dbmod
    from sqlalchemy import select

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()

    import pico_orchestrator.runtime as rt

    async def cancel_aware_runner(*, emit, is_cancelled, **_kwargs) -> RunResult:
        factory = session_factory()
        async with factory() as session:
            run = (await session.execute(select(RunRow))).scalar_one()
            run.cancel_requested = 1
            await session.commit()
        assert await is_cancelled() is True
        await emit("run.status", {"status": "cancelled"})
        return RunResult(status="cancelled", final_text="")

    monkeypatch.setattr(rt, "_PI_IMPL", cancel_aware_runner)
    settings = Settings(
        _env_file=None,
        pico_pi_agent_runtime=True,
        pico_legacy_kimi_agent_runtime=False,
        pico_kimi_agent_runtime=False,
        pico_pi_agent_canary_membership_ids="",
    )
    token = issue_test_token(
        school_id="school-a",
        membership_id="member-agent-cancel",
        settings=settings,
    )
    response = await chat_completions(
        ChatCompletionRequest(
            model="pico-agent",
            stream=True,
            messages=[ChatMessage(role="user", content="run until cancelled")],
        ),
        authorization=f"Bearer {token}",
        x_conversation_id="conversation-agent-cancel",
        x_workspace_id=None,
        x_pico_membership_id=None,
        settings=settings,
    )

    chunks = [chunk async for chunk in response.body_iterator]
    assert any(b"data: [DONE]" in chunk for chunk in chunks)

    factory = session_factory()
    async with factory() as session:
        run = (await session.execute(select(RunRow))).scalar_one()
        assert run.cancel_requested == 1
        assert run.status == "cancelled"


@pytest.mark.asyncio
async def test_finalize_is_idempotent_and_terminal_status_is_sticky(
    tmp_path,
    monkeypatch,
) -> None:
    db = tmp_path / "finalize-idempotent.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")

    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()

    task_id = new_id()
    run_id = new_id()
    factory = session_factory()
    async with factory() as session:
        session.add(
            TaskRow(
                id=task_id,
                school_id="school-a",
                membership_id="member-finalize-idempotent",
                title="idempotent",
            )
        )
        session.add(
            RunRow(
                id=run_id,
                task_id=task_id,
                status="running",
                prompt="创建 stable.txt",
                model="gpt-5.6-sol",
            )
        )
        await session.commit()

    final_text = "done\n```file:stable.txt\nstable body\n```"
    await _finalize_run(
        run_id,
        status="succeeded",
        final_text=final_text,
        task_id=task_id,
    )
    await _finalize_run(
        run_id,
        status="succeeded",
        final_text=final_text,
        task_id=task_id,
    )
    await _finalize_run(
        run_id,
        status="failed",
        error="late failure",
        task_id=task_id,
    )

    async with factory() as session:
        from sqlalchemy import select

        run = await session.get(RunRow, run_id)
        assert run is not None
        assert run.status == "succeeded"
        assert run.error is None
        assert run.ended_at is not None

        artifacts = list(
            (
                await session.execute(
                    select(ArtifactRow).where(ArtifactRow.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        assert {(row.kind, row.title) for row in artifacts} == {
            ("file", "stable.txt"),
        }

        artifact_events = list(
            (
                await session.execute(
                    select(EventRow).where(
                        EventRow.run_id == run_id,
                        EventRow.type == "artifact.created",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(artifact_events) == 1
        assert {event.payload["artifact_id"] for event in artifact_events} == {
            artifact.id for artifact in artifacts
        }


@pytest.mark.asyncio
async def test_finalize_cancel_request_wins_over_success_and_artifacts(
    tmp_path,
    monkeypatch,
) -> None:
    db = tmp_path / "finalize-cancel-wins.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")

    from app import db as dbmod
    from sqlalchemy import select

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()

    task_id = new_id()
    run_id = new_id()
    factory = session_factory()
    async with factory() as session:
        session.add(
            TaskRow(
                id=task_id,
                school_id="school-a",
                membership_id="member-finalize-cancel",
                title="cancel wins",
            )
        )
        session.add(
            RunRow(
                id=run_id,
                task_id=task_id,
                status="running",
                prompt="创建 should-not-exist.txt",
                model="gpt-5.6-sol",
                cancel_requested=1,
            )
        )
        await session.commit()

    await _finalize_run(
        run_id,
        status="succeeded",
        final_text="done\n```file:should-not-exist.txt\nbody\n```",
        task_id=task_id,
    )

    async with factory() as session:
        run = await session.get(RunRow, run_id)
        assert run is not None
        assert run.status == "cancelled"
        assert run.error is None
        artifacts = list(
            (
                await session.execute(
                    select(ArtifactRow).where(ArtifactRow.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        assert artifacts == []
        terminal_events = list(
            (
                await session.execute(
                    select(EventRow).where(
                        EventRow.run_id == run_id,
                        EventRow.type == "run.status",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert terminal_events[-1].payload == {"status": "cancelled"}


@pytest.mark.asyncio
async def test_unknown_skill_finalize_creates_no_artifact_or_change(
    tmp_path,
    monkeypatch,
) -> None:
    db = tmp_path / "unknown-skill-finalize.db"
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{db}")

    from app import db as dbmod
    from pico_orchestrator.skill_policy import snapshot_for_skill
    from sqlalchemy import select

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()

    task_id = new_id()
    run_id = new_id()
    snapshot = snapshot_for_skill("skill-reead")
    assert snapshot is not None
    factory = session_factory()
    async with factory() as session:
        session.add(
            TaskRow(
                id=task_id,
                school_id="school-a",
                membership_id="member-unknown-skill",
                title="unknown skill",
            )
        )
        session.add(
            RunRow(
                id=run_id,
                task_id=task_id,
                status="running",
                prompt="创建 leaked.txt，内容为 should-not-exist",
                model="gpt-5.6-sol",
                token_usage_json=json.dumps({"skill_snapshot": snapshot}),
            )
        )
        await session.commit()

    await _finalize_run(
        run_id,
        status="succeeded",
        final_text="```file:leaked.txt\nshould-not-exist\n```",
        task_id=task_id,
        user_prompt="创建 leaked.txt，内容为 should-not-exist",
    )

    async with factory() as session:
        artifacts = (
            await session.execute(select(ArtifactRow).where(ArtifactRow.run_id == run_id))
        ).scalars().all()
        changes = (
            await session.execute(
                select(ChangeProposalRow).where(ChangeProposalRow.run_id == run_id)
            )
        ).scalars().all()
        artifact_events = (
            await session.execute(
                select(EventRow).where(
                    EventRow.run_id == run_id,
                    EventRow.type == "artifact.created",
                )
            )
        ).scalars().all()

        assert artifacts == []
        assert changes == []
        assert artifact_events == []


@pytest.mark.parametrize("stream", [False, True], ids=["non-stream", "stream"])
def test_finalize_paths_expose_identical_run_and_artifact_contract(
    client,
    monkeypatch,
    stream: bool,
) -> None:
    file_body = "name,score\n张三,95\n李四,88"
    final_text = f"已生成：\n```file:report.csv\n{file_body}\n```"
    _stub_provider(monkeypatch, final_text)
    owner = _headers(client, f"member-finalize-{stream}")
    conversation_id = f"conversation-finalize-{stream}"

    task_id = _complete(
        client,
        owner,
        conversation_id=conversation_id,
        stream=stream,
    )

    detail = client.get(f"/v1/tasks/{task_id}", headers=owner)
    assert detail.status_code == 200, detail.text
    artifacts = detail.json()["artifacts"]
    assert {(item["kind"], item["title"]) for item in artifacts} == {
        ("file", "report.csv"),
    }

    file_artifact = next(item for item in artifacts if item["kind"] == "file")
    assert file_artifact["inline"] == file_body
    assert file_artifact["run_id"]

    content = client.get(
        f"/v1/artifacts/{file_artifact['id']}/content",
        headers=owner,
    )
    assert content.status_code == 200, content.text
    assert content.text == file_body
    assert content.headers["content-type"].startswith("text/csv")
    assert content.headers["content-disposition"].startswith("inline;")

    download = client.get(
        f"/v1/artifacts/{file_artifact['id']}/content?download=true",
        headers=owner,
    )
    assert download.status_code == 200, download.text
    assert download.content == file_body.encode()
    assert download.headers["content-disposition"].startswith("attachment;")

    runs = client.get(f"/v1/tasks/{task_id}/runs", headers=owner)
    assert runs.status_code == 200, runs.text
    run_rows = runs.json()["runs"]
    assert len(run_rows) == 1
    assert run_rows[0]["status"] == "succeeded"
    assert run_rows[0]["error"] is None
    assert run_rows[0]["id"] == file_artifact["run_id"]

    events = client.get(f"/v1/runs/{run_rows[0]['id']}/events", headers=owner)
    assert events.status_code == 200, events.text
    artifact_events = [
        event for event in events.json()["events"] if event["type"] == "artifact.created"
    ]
    assert {(event["payload"]["kind"], event["payload"]["title"]) for event in artifact_events} == {
        ("file", "report.csv"),
    }

    outsider = _headers(client, f"outsider-{stream}")
    hidden = client.get(f"/v1/tasks/{task_id}", headers=outsider)
    assert hidden.status_code == 404
    hidden_content = client.get(
        f"/v1/artifacts/{file_artifact['id']}/content",
        headers=outsider,
    )
    assert hidden_content.status_code == 404


def test_protected_html_fence_is_not_stored_as_file_artifact(
    client,
    monkeypatch,
) -> None:
    """Fail-closed: ```file:*.html fences must not become downloadable HTML artifacts."""
    file_body = "<script>window.localStorage.clear()</script>"
    _stub_provider(
        monkeypatch,
        f"已生成：\n```file:unsafe.html\n{file_body}\n```",
    )
    owner = _headers(client, "member-active-artifact")
    task_id = _complete(
        client,
        owner,
        conversation_id="conversation-active-artifact",
        stream=False,
    )

    detail = client.get(f"/v1/tasks/{task_id}", headers=owner)
    file_artifacts = [
        item
        for item in detail.json()["artifacts"]
        if item["kind"] == "file" and str(item.get("title") or "").lower().endswith(".html")
    ]
    assert file_artifacts == [], "protected .html fence must not be ledgered as file"


def test_active_txt_artifact_is_plain_text_inline_and_attachment_on_download(
    client,
    monkeypatch,
) -> None:
    file_body = "safe-txt-body"
    _stub_provider(
        monkeypatch,
        f"已生成：\n```file:safe.txt\n{file_body}\n```",
    )
    owner = _headers(client, "member-active-artifact-txt")
    task_id = _complete(
        client,
        owner,
        conversation_id="conversation-active-artifact-txt",
        stream=False,
    )

    detail = client.get(f"/v1/tasks/{task_id}", headers=owner)
    file_artifact = next(
        item for item in detail.json()["artifacts"] if item["kind"] == "file"
    )
    assert file_artifact["title"] == "safe.txt"

    content = client.get(
        f"/v1/artifacts/{file_artifact['id']}/content",
        headers=owner,
    )
    assert content.status_code == 200, content.text
    assert content.text == file_body
    assert content.headers["content-type"].startswith("text/plain")
    assert content.headers["content-disposition"].startswith("inline;")
    assert content.headers["x-content-type-options"] == "nosniff"

    download = client.get(
        f"/v1/artifacts/{file_artifact['id']}/content?download=true",
        headers=owner,
    )
    assert download.status_code == 200, download.text
    assert download.content == file_body.encode()
    assert download.headers["content-type"].startswith("text/plain")
    assert download.headers["content-disposition"].startswith("attachment;")


class _GoneRequest:
    """Non-stream caller that has already hung up."""

    async def is_disconnected(self) -> bool:
        return True


async def _fresh_db(tmp_path, monkeypatch, name: str) -> Settings:
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / name}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    from app import db as dbmod

    get_settings.cache_clear()
    dbmod._engine = None
    dbmod._Session = None
    await init_db()
    return Settings()


@pytest.mark.asyncio
async def test_non_stream_client_gone_cancels_direct_run(tmp_path, monkeypatch) -> None:
    """#1195: a hung-up non-stream caller cancels the run and frees the slot."""
    settings = await _fresh_db(tmp_path, monkeypatch, "gone-direct.db")
    monkeypatch.setattr("app.openai_compat._CLIENT_GONE_POLL_S", 0.01)

    async def hung_stream(*_args, **_kwargs) -> AsyncIterator[str]:
        await asyncio.Event().wait()
        yield ""

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", hung_stream)
    token = issue_test_token(school_id="school-a", membership_id="member-gone", settings=settings)
    response = await asyncio.wait_for(
        chat_completions(
            ChatCompletionRequest(
                model="gpt-5.6-sol",
                stream=False,
                messages=[ChatMessage(role="user", content="【Pico-Convo:conversation-gone】hello")],
            ),
            authorization=f"Bearer {token}",
            x_conversation_id=None,
            x_workspace_id=None,
            x_pico_membership_id=None,
            settings=settings,
            request=_GoneRequest(),
        ),
        timeout=10,
    )
    assert response.status_code == 499
    from sqlalchemy import select

    async with session_factory()() as session:
        run = (await session.execute(select(RunRow))).scalar_one()
        assert run.status == "cancelled"
        assert run.cancel_requested == 1
        kinds = [
            row.type
            for row in (
                await session.execute(select(EventRow).where(EventRow.run_id == run.id))
            ).scalars()
        ]
        assert "run.client_gone" in kinds


@pytest.mark.asyncio
async def test_non_stream_direct_sends_images_in_order(tmp_path, monkeypatch) -> None:
    """#1195: json_only direct path carries every image, in caller order."""
    settings = await _fresh_db(tmp_path, monkeypatch, "direct-images.db")
    seen: dict = {}

    async def capture_stream(*_args, **kwargs) -> AsyncIterator[str]:
        seen["images"] = kwargs.get("images")
        yield '{"ok":1}'

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", capture_stream)
    monkeypatch.setattr("pico_orchestrator.provider.direct_accepts_images", lambda _m: True)
    token = issue_test_token(school_id="school-a", membership_id="member-img", settings=settings)
    pngs = [base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes([i])).decode() for i in range(3)]
    content = [{"type": "text", "text": "转写"}] + [
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}
        for data in pngs
    ]
    response = await chat_completions(
        ChatCompletionRequest(
            model="pico-fast",
            stream=False,
            messages=[ChatMessage(role="user", content=content)],
        ),
        authorization=f"Bearer {token}",
        x_conversation_id=None,
        x_workspace_id=None,
        x_pico_membership_id=None,
        x_pico_output="json_only_no_files",
        settings=settings,
    )
    assert response["choices"][0]["message"]["content"] == '{"ok":1}'
    assert [item["data"] for item in seen["images"]] == pngs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "metadata", "shell"),
    [
        ('只返回 JSON：{"ok":true}', None, False),
        ('{"output":"json_only_no_files","asked":"填表"}', None, True),
        ("填表", {"affordances": [{"id": "fill_cells", "label": "填格"}]}, True),
    ],
)
async def test_json_only_shell_is_propose_only(
    tmp_path, monkeypatch, prompt, metadata, shell
) -> None:
    """#1195: header-only json_only gets the caller's JSON, not summary/mutations."""
    settings = await _fresh_db(tmp_path, monkeypatch, f"json-shell-{shell}-{bool(metadata)}.db")
    seen: dict = {}

    async def capture_stream(*_args, **kwargs) -> AsyncIterator[str]:
        seen["system"] = kwargs.get("system") or ""
        yield '{"ok":true}'

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", capture_stream)
    token = issue_test_token(school_id="school-a", membership_id="member-json", settings=settings)
    response = await chat_completions(
        ChatCompletionRequest(
            model="pico-fast",
            stream=False,
            messages=[ChatMessage(role="user", content=prompt)],
            metadata=metadata,
        ),
        authorization=f"Bearer {token}",
        x_conversation_id=None,
        x_workspace_id=None,
        x_pico_membership_id=None,
        x_pico_output="json_only_no_files",
        settings=settings,
    )
    assert response["choices"][0]["message"]["content"] == '{"ok":true}'
    assert ("mutations" in seen["system"]) is shell


async def _json_only_call(settings, prompt: str, *, member: str = "member-replay"):
    token = issue_test_token(school_id="school-a", membership_id=member, settings=settings)
    return await chat_completions(
        ChatCompletionRequest(
            model="pico-fast",
            stream=False,
            messages=[ChatMessage(role="user", content=prompt)],
        ),
        authorization=f"Bearer {token}",
        x_conversation_id=None,
        x_workspace_id=None,
        x_pico_membership_id=None,
        x_pico_output="json_only_no_files",
        settings=settings,
    )


async def _usage_rows() -> int:
    from app.db import UsageEventRow
    from sqlalchemy import func, select

    async with session_factory()() as session:
        return int(await session.scalar(select(func.count()).select_from(UsageEventRow)))


@pytest.mark.asyncio
async def test_json_only_envelope_replays_identical_request(tmp_path, monkeypatch) -> None:
    """#1204: same envelope again → last answer, no model call, no usage row."""
    settings = await _fresh_db(tmp_path, monkeypatch, "json-replay.db")
    calls: list[str] = []

    async def counting_stream(*_args, usage_out=None, **_kwargs) -> AsyncIterator[str]:
        calls.append("x")
        if usage_out is not None:
            usage_out.update({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
        yield '{"summary":"ok","mutations":[]}'

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", counting_stream)
    envelope = '{"output":"json_only_no_files","items":[{"kicker":"待我填"}]}'

    first = await _json_only_call(settings, envelope)
    usage_after_first = await _usage_rows()
    second = await _json_only_call(settings, envelope)

    assert len(calls) == 1
    assert isinstance(second, JSONResponse)
    assert second.headers["X-Pico-Replay"] == "1"
    assert json.loads(second.body) == json.loads(json.dumps(first))
    assert await _usage_rows() == usage_after_first

    # One character off, or another member → a real call.
    await _json_only_call(settings, envelope.replace("待我填", "待我审"))
    await _json_only_call(settings, envelope, member="member-other")
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_json_only_hung_up_caller_gets_answer_on_resend(tmp_path, monkeypatch) -> None:
    """pico#1257: steward gives up at 15 s; the answer still lands for its re-send."""
    settings = await _fresh_db(tmp_path, monkeypatch, "json-kept.db")
    monkeypatch.setattr("app.openai_compat._CLIENT_GONE_POLL_S", 0.01)
    release = asyncio.Event()
    calls: list[str] = []

    async def slow_stream(*_args, usage_out=None, **_kwargs) -> AsyncIterator[str]:
        calls.append("x")
        await release.wait()
        if usage_out is not None:
            usage_out.update({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
        yield '{"items":[]}'

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", slow_stream)
    envelope = '{"output":"json_only_no_files","items":[{"kicker":"待我审"}]}'
    token = issue_test_token(school_id="school-a", membership_id="member-kept", settings=settings)
    gone = await chat_completions(
        ChatCompletionRequest(
            model="pico-fast",
            stream=False,
            messages=[ChatMessage(role="user", content=envelope)],
        ),
        authorization=f"Bearer {token}",
        x_conversation_id=None,
        x_workspace_id=None,
        x_pico_membership_id=None,
        x_pico_output="json_only_no_files",
        settings=settings,
        request=_GoneRequest(),
    )
    assert gone.status_code == 499
    from app import openai_compat

    kept = list(openai_compat._KEPT)
    assert len(kept) == 1
    release.set()
    await asyncio.wait_for(kept[0], timeout=5)

    again = await _json_only_call(settings, envelope, member="member-kept")
    assert again.headers["X-Pico-Replay"] == "1"
    assert json.loads(again.body)["choices"][0]["message"]["content"] == '{"items":[]}'
    assert len(calls) == 1
    from sqlalchemy import select

    async with session_factory()() as session:
        run = (await session.execute(select(RunRow))).scalar_one()
        assert run.status == "succeeded"
        assert run.cancel_requested == 0


@pytest.mark.asyncio
async def test_json_only_resend_while_running_joins_the_first(tmp_path, monkeypatch) -> None:
    """pico#1271 / #1259: a re-send while the first is still answering waits on it — one model call, one run."""
    settings = await _fresh_db(tmp_path, monkeypatch, "json-join.db")
    monkeypatch.setattr("app.openai_compat._CLIENT_GONE_POLL_S", 0.01)
    release = asyncio.Event()
    calls: list[str] = []

    async def slow_stream(*_args, usage_out=None, **_kwargs) -> AsyncIterator[str]:
        calls.append("x")
        await release.wait()
        yield '{"items":["joined"]}'

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", slow_stream)
    envelope = '{"output":"json_only_no_files","items":[{"kicker":"在途"}]}'
    first = asyncio.create_task(_json_only_call(settings, envelope, member="member-join"))
    for _ in range(300):
        if calls:
            break
        await asyncio.sleep(0.01)
    second = asyncio.create_task(_json_only_call(settings, envelope, member="member-join"))
    await asyncio.sleep(0.2)
    assert len(calls) == 1 and not second.done()
    release.set()
    a, b = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

    assert len(calls) == 1
    assert b.headers["X-Pico-Replay"] == "inflight"
    assert json.loads(b.body)["choices"][0]["message"]["content"] == '{"items":["joined"]}'
    assert a["choices"][0]["message"]["content"] == '{"items":["joined"]}'
    from sqlalchemy import func, select

    async with session_factory()() as session:
        assert int(await session.scalar(select(func.count()).select_from(RunRow))) == 1


@pytest.mark.asyncio
async def test_json_only_replay_skips_header_only_and_failures(tmp_path, monkeypatch) -> None:
    """#1204: exam grading re-runs on purpose; a failed answer is never replayed."""
    settings = await _fresh_db(tmp_path, monkeypatch, "json-replay-skip.db")
    calls: list[str] = []
    replies = iter(["", '{"ok":true}', '{"ok":true}', '{"ok":true}', '{"items":[1] prisoners]}', '{"items":[1]}', '{"items":[1]}'])

    async def scripted_stream(*_args, **_kwargs) -> AsyncIterator[str]:
        calls.append("x")
        yield next(replies)

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", scripted_stream)
    envelope = '{"output":"json_only_no_files","asked":"填表"}'
    failed = await _json_only_call(settings, envelope)
    assert isinstance(failed, JSONResponse) and failed.status_code >= 500
    ok = await _json_only_call(settings, envelope)
    assert ok["choices"][0]["message"]["content"] == '{"ok":true}'
    assert len(calls) == 2

    grading = '只返回 JSON：{"ok":true}'
    await _json_only_call(settings, grading)
    again = await _json_only_call(settings, grading)
    assert not isinstance(again, JSONResponse)
    assert len(calls) == 4

    # edu-core#5619: an answer that is not parseable JSON is asked again, not replayed
    broken = '{"output":"json_only_no_files","asked":"建议"}'
    await _json_only_call(settings, broken)
    fixed = await _json_only_call(settings, broken)
    assert fixed["choices"][0]["message"]["content"] == '{"items":[1]}'
    replayed = await _json_only_call(settings, broken)
    assert isinstance(replayed, JSONResponse) and replayed.headers["X-Pico-Replay"] == "1"
    assert len(calls) == 6


@pytest.mark.asyncio
async def test_direct_images_on_blind_model_is_400(tmp_path, monkeypatch) -> None:
    """#1195: never answer an image question without the image."""
    settings = await _fresh_db(tmp_path, monkeypatch, "blind-images.db")
    monkeypatch.setattr("pico_orchestrator.provider.direct_accepts_images", lambda _m: False)
    token = issue_test_token(school_id="school-a", membership_id="member-blind", settings=settings)
    data = base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode()
    content = [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
    ]
    with pytest.raises(HTTPException) as exc:
        await chat_completions(
            ChatCompletionRequest(
                model="pico-fast",
                stream=False,
                messages=[ChatMessage(role="user", content=content)],
            ),
            authorization=f"Bearer {token}",
            x_conversation_id=None,
            x_workspace_id=None,
            x_pico_membership_id=None,
            x_pico_output="json_only_no_files",
            settings=settings,
        )
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "images_unsupported"


@pytest.mark.asyncio
async def test_non_stream_client_gone_aborts_pi_run(tmp_path, monkeypatch) -> None:
    """#1195: Pi sees the ledger cancel, stops, and its spend is still metered."""
    await _fresh_db(tmp_path, monkeypatch, "gone-pi.db")
    monkeypatch.setattr("app.openai_compat._CLIENT_GONE_POLL_S", 0.01)
    import pico_orchestrator.runtime as rt

    async def until_cancelled(*, is_cancelled, **_kwargs) -> RunResult:
        while not await is_cancelled():
            await asyncio.sleep(0.01)
        return RunResult(
            status="cancelled",
            final_text="",
            token_usage={"prompt_tokens": 7000, "completion_tokens": 10, "total_tokens": 7010},
        )

    monkeypatch.setattr(rt, "_PI_IMPL", until_cancelled)
    settings = Settings(
        _env_file=None,
        pico_pi_agent_runtime=True,
        pico_legacy_kimi_agent_runtime=False,
        pico_kimi_agent_runtime=False,
        pico_pi_agent_canary_membership_ids="",
    )
    token = issue_test_token(school_id="school-a", membership_id="member-gone-pi", settings=settings)
    response = await asyncio.wait_for(
        chat_completions(
            ChatCompletionRequest(
                model="pico-agent",
                stream=False,
                messages=[ChatMessage(role="user", content="long job")],
            ),
            authorization=f"Bearer {token}",
            x_conversation_id="conversation-gone-pi",
            x_workspace_id=None,
            x_pico_membership_id=None,
            settings=settings,
            request=_GoneRequest(),
        ),
        timeout=10,
    )
    assert response.status_code == 499
    from sqlalchemy import select

    async with session_factory()() as session:
        run = (await session.execute(select(RunRow))).scalar_one()
        assert run.status == "cancelled"
        assert "7000" in (run.token_usage_json or "")


@pytest.mark.asyncio
async def test_exam_grading_ticket_rides_its_own_lane_and_bill_line(tmp_path, monkeypatch) -> None:
    """pico#1379: an ai:exam-grading ticket runs under the marking scope (own token,
    own models) and its usage row says lane=grading; a chat ticket right after does not."""
    from app.auth import EXAM_GRADING_SCOPE
    from app.db import UsageEventRow
    from pico_orchestrator.grading_models import current_grading_school
    from sqlalchemy import select

    settings = await _fresh_db(tmp_path, monkeypatch, "grading-lane.db")
    seen: list[str | None] = []

    async def capture_stream(*_args, usage_out=None, **_kwargs) -> AsyncIterator[str]:
        seen.append(current_grading_school())
        if usage_out is not None:
            usage_out.update({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
        yield '{"score":1}'

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", capture_stream)

    async def call(scopes: list[str] | None, member: str) -> None:
        token = issue_test_token(
            school_id="school-a", membership_id=member, scopes=scopes, settings=settings
        )
        response = await chat_completions(
            ChatCompletionRequest(
                model="pico-fast",
                stream=False,
                messages=[ChatMessage(role="user", content=f"评分 {member}")],
            ),
            authorization=f"Bearer {token}",
            x_conversation_id=None,
            x_workspace_id=None,
            x_pico_membership_id=None,
            x_pico_output="json_only_no_files",
            settings=settings,
        )
        assert response["choices"][0]["message"]["content"] == '{"score":1}'

    await call(["ai:run", "ai:read", "ai:school-run", EXAM_GRADING_SCOPE], "member-grade")
    await call(None, "member-chat")
    assert seen == ["school-a", None]
    async with session_factory()() as session:
        rows = {
            r.membership_id: json.loads(r.extra_json or "{}")
            for r in (await session.execute(select(UsageEventRow))).scalars()
        }
    assert rows["member-grade"].get("lane") == "grading"
    assert "lane" not in rows["member-chat"]


@pytest.mark.parametrize("photo_case", ["normal", "empty", "same_name", "same_name_after_uploads"])
def test_mobile_run_and_retry_use_exact_photos(client, monkeypatch, photo_case):
    from io import BytesIO

    from app import delivery_gate
    from app.run_service import _execute_run
    from pico_orchestrator.true_pi.runner import take_conversation_files
    from PIL import Image

    with_photos = photo_case != "empty"
    headers = _headers(client, "member-mobile")
    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner.test")
    monkeypatch.delenv("PICO_RUNNER_MEMBERSHIPS", raising=False)
    calls = []
    rest_runs = set()
    apply_gate = delivery_gate.apply_delivery_gate

    async def fake_runtime(*, caps, conversation_id, principal, artifact_store, run_id, **kwargs):
        files = take_conversation_files(principal.membership_id, conversation_id)
        calls.append((conversation_id, caps.images or [], files))
        assert kwargs["persist_pi_session"] is True
        if "history" not in kwargs:
            rest_runs.add(run_id)
        await artifact_store.write(principal, kind="file", title="notes.txt", content="成品")
        return RunResult(
            status="succeeded",
            final_text="会议纪要已整理。" if with_photos or "history" in kwargs else "",
        )

    async def check_gate(session, run, **kwargs):
        if run.id in rest_runs:
            async with session_factory()() as reader:
                assert (await reader.get(RunRow, run.id)).status == "running"
        await apply_gate(session, run, **kwargs)

    monkeypatch.setattr(delivery_gate, "apply_delivery_gate", check_gate)
    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", fake_runtime)
    monkeypatch.setattr("app.run_service.start_run_background", _execute_run)

    photos = []
    images_to_upload = [
        ("a.png", "red"), ("b.png", "blue"), ("unbound.png", "white"), ("pending.png", "green")
    ]
    if photo_case.startswith("same_name"):
        images_to_upload[:2] = [("image.jpg", "red"), ("image.jpg", "blue")]
    for index, (photo, color) in enumerate(images_to_upload):
        buf = BytesIO()
        is_jpeg = photo.endswith(".jpg")
        Image.new("RGB", (2, 2), color).save(buf, format="JPEG" if is_jpeg else "PNG")
        raw = buf.getvalue()
        encoded = base64.b64encode(raw).decode()
        upload_headers = headers
        if index == 1:
            upload_headers = {**headers, "X-Conversation-Id": "pending_mobile"}
        if photo == "pending.png":
            upload_headers = {**headers, "X-Conversation-Id": "pending_other_tab"}
        uploaded = client.post(
            "/v1/files", headers=upload_headers,
            files={"file": (photo, raw, "image/jpeg" if is_jpeg else "image/png")},
        )
        assert uploaded.status_code == 200, uploaded.text
        if with_photos and index < 2:
            photos.append((uploaded.json()["id"], photo, raw, encoded))

    submitted = client.post(
        "/v1/tasks",
        headers=headers,
        json={"prompt": "整理会议纪要", "source": "mobile", "upload_ids": [p[0] for p in photos]},
    )
    assert submitted.status_code == 200, submitted.text
    task, run = submitted.json()["task"], submitted.json()["run"]
    cid = task["conversation_id"]
    assert cid
    assert client.get(f"/v1/runs/{run['id']}", headers=headers).json()["run"]["status"] == "succeeded"
    retry = client.post(f"/v1/runs/{run['id']}/retry", headers=headers)
    assert retry.status_code == 200, retry.text
    retry_id = retry.json()["run"]["id"]
    assert retry_id != run["id"]
    assert retry.json()["run"]["task_id"] == task["id"]
    assert client.get(f"/v1/runs/{retry_id}", headers=headers).json()["run"]["status"] == "succeeded"
    assert len(calls) == 2
    expected_files = {p[1]: p[2] for p in photos}
    if photo_case.startswith("same_name"):
        expected_files = {"image.jpg": photos[0][2], "image-2.jpg": photos[1][2]}
    for run_cid, images, files in calls:
        assert run_cid == cid
        assert len(images) == len(photos)
        assert {img["data"] for img in images} == {p[3] for p in photos}
        assert dict(files) == expected_files
    artifacts = client.get("/v1/artifacts", headers=headers, params={"conversation_id": cid})
    artifact_titles = {item["id"]: item["title"] for item in artifacts.json()["artifacts"]}
    assert {p[0]: artifact_titles[p[0]] for p in photos} == {p[0]: p[1] for p in photos}
    task_artifacts = client.get(f"/v1/tasks/{task['id']}", headers=headers).json()["artifacts"]
    assert {run["id"], retry_id} == {item["run_id"] for item in task_artifacts}
    assert {item["id"] for item in task_artifacts} <= {
        item["id"] for item in artifacts.json()["artifacts"]
    }
    for rid in (run["id"], retry_id):
        events = client.get(f"/v1/runs/{rid}/events", headers=headers).json()["events"]
        finals = [event["payload"]["text"] for event in events if event["type"] == "message.final"]
        assert finals[-1:] == ["会议纪要已整理。" if with_photos else ""]

    if photo_case == "same_name_after_uploads":
        del expected_files["image.jpg"]
        photos = photos[1:]
        for index in range(7):
            name, raw = f"补充-{index}.txt", b"more notes"
            uploaded = client.post(
                "/v1/files",
                headers={**headers, "X-Conversation-Id": cid},
                files={"file": (name, raw, "text/plain")},
            )
            assert uploaded.status_code == 200, uploaded.text
            expected_files[name] = raw

    followup = client.post(
        "/v1/chat/completions",
        headers={**headers, "X-Conversation-Id": cid},
        json={
            "model": "pico-agent",
            "messages": [
                {"role": "user", "content": "整理会议纪要"},
                {"role": "assistant", "content": "会议纪要已整理。"},
                {"role": "user", "content": "把最后一段再缩短一些。"},
            ],
        },
    )
    assert followup.status_code == 200, followup.text
    tasks = client.get("/v1/tasks", headers=headers, params={"conversation_id": cid})
    succeeded = [
        item for item in tasks.json()["tasks"]
        if (item["latest_run"] or {}).get("status") == "succeeded"
    ]
    assert len(succeeded) == 2
    assert {item["source"] for item in succeeded} == {"mobile", None}
    assert len(calls) == 3
    desktop_cid, desktop_images, desktop_files = calls[-1]
    assert desktop_cid == cid
    assert {image["data"] for image in desktop_images} == {p[3] for p in photos}
    assert dict(desktop_files) == expected_files


@pytest.mark.parametrize("draft", [None, "pending_desktop"])
def test_desktop_claim_keeps_photo_bound_by_mobile_after_its_read(client, monkeypatch, draft):
    from io import BytesIO

    from app import task_create
    from app.auth import Principal
    from app.edu_files import uploads_for_conversation
    from PIL import Image

    principal = Principal("school-a", "member-mobile", ["ai:run", "ai:read"], "", "", 0, {})
    headers = _headers(client, principal.membership_id)
    if draft:
        headers["X-Conversation-Id"] = draft
    buf = BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    uploaded = client.post(
        "/v1/files", headers=headers, files={"file": ("photo.png", buf.getvalue(), "image/png")}
    )
    assert uploaded.status_code == 200, uploaded.text
    file_id = uploaded.json()["id"]

    async def no_background(*args):
        return None

    monkeypatch.setattr("app.run_service.start_run_background", no_background)

    async def interleave():
        factory = session_factory()
        async with factory() as desktop:
            file = await desktop.get(ArtifactRow, file_id)
            snapshot = await desktop.get(TaskRow, file.task_id)
            assert snapshot.conversation_id == draft
            execute = desktop.execute
            desktop_cid = new_id()
            mobile_cid = None

            async def claim_after_select(statement, *args, **kwargs):
                nonlocal mobile_cid
                result = await execute(statement, *args, **kwargs)
                if mobile_cid is None:
                    async with factory() as mobile:
                        task, _ = await task_create.create_task(
                            mobile, principal, "", "整理照片", None, "mobile", [file_id]
                        )
                        mobile_cid = task.conversation_id
                return result

            monkeypatch.setattr(desktop, "execute", claim_after_select)
            desktop_files = await uploads_for_conversation(desktop, principal, desktop_cid)
        async with factory() as session:
            persisted = await session.get(TaskRow, file.task_id)
            assert desktop_files == []
            assert persisted.conversation_id == mobile_cid

    asyncio.run(interleave())


def test_desktop_claim_keeps_photo_rebound_to_same_conversation_after_read(client, monkeypatch):
    from io import BytesIO

    from app.auth import Principal
    from app.edu_files import uploads_for_conversation
    from PIL import Image

    principal = Principal("school-a", "member-desktop", ["ai:run", "ai:read"], "", "", 0, {})
    headers = _headers(client, principal.membership_id)
    draft = "pending_desktop"
    cid = new_id()
    buf = BytesIO()
    Image.new("RGB", (2, 2)).save(buf, format="PNG")
    uploaded = client.post(
        "/v1/files",
        headers={**headers, "X-Conversation-Id": draft},
        files={"file": ("photo.png", buf.getvalue(), "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    file_id = uploaded.json()["id"]

    async def interleave():
        async with session_factory()() as desktop:
            execute = desktop.execute
            rebound = False

            async def rebind_after_select(statement, *args, **kwargs):
                nonlocal rebound
                result = await execute(statement, *args, **kwargs)
                if not rebound:
                    response = client.post(
                        "/v1/tasks/rebind-conversation",
                        headers=headers,
                        json={"from_conversation_id": draft, "to_conversation_id": cid},
                    )
                    assert response.status_code == 200, response.text
                    assert response.json()["updated"] == 1
                    rebound = True
                return result

            monkeypatch.setattr(desktop, "execute", rebind_after_select)
            desktop_files = await uploads_for_conversation(desktop, principal, cid)
            assert [row["id"] for row in desktop_files] == [file_id]

    asyncio.run(interleave())


@pytest.mark.parametrize("same_name", [False, True])
def test_desktop_native_files_keep_recency_and_workspace_bytes(client, same_name):
    from io import BytesIO

    from app.auth import Principal
    from app.edu_files import (
        native_files_from_rows,
        uploads_for_conversation,
        workspace_files_from_rows,
    )
    from openpyxl import Workbook
    from pico_orchestrator.llm_file_pass import forget_turn_files, remember_turn_files, turn_files
    from pico_orchestrator.true_pi.runtime import _box_attachments

    principal = Principal("school-a", "member-desktop", ["ai:run", "ai:read"], "", "", 0, {})
    cid = new_id()
    headers = {**_headers(client, principal.membership_id), "X-Conversation-Id": cid}
    inputs = []
    for number in range(2 if same_name else 5):
        name = "成绩.xlsx" if same_name else f"第{number + 1}份.xlsx"
        book = Workbook()
        book.active["A1"] = number
        buf = BytesIO()
        book.save(buf)
        raw = buf.getvalue()
        inputs.append((name, raw))
        uploaded = client.post(
            "/v1/files", headers=headers,
            files={"file": (name, raw, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert uploaded.status_code == 200, uploaded.text

    async def check_files():
        async with session_factory()() as session:
            rows = await uploads_for_conversation(session, principal, cid)
            native = await native_files_from_rows(session, rows)
            workspace = await workspace_files_from_rows(session, rows)
        remember_turn_files(cid, native)
        staged_native = [(file.filename, file.data) for file in turn_files(cid)]
        forget_turn_files(cid)
        if same_name:
            expected_workspace = {"成绩.xlsx": inputs[1][1], "成绩-2.xlsx": inputs[0][1]}
            assert dict(_box_attachments(workspace, staged_native)) == expected_workspace
        else:
            assert staged_native == inputs[:0:-1]
            assert workspace == inputs

    asyncio.run(check_files())
