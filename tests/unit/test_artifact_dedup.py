"""#1571: repeated workspace salvage must not duplicate deliveries."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.artifact_store import LedgerArtifactStore
from app.db import ArtifactRow, Base, EventRow, RunRow, TaskRow, append_event
from app.delivery_gate import apply_delivery_gate
from pico_orchestrator.delivery_policy import count_user_artifacts
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport, TruePiClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
async def ledger(monkeypatch, tmp_path):
    monkeypatch.delenv("PICO_SANDBOX_DISK", raising=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ledger.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    principal = SimpleNamespace(school_id="school-a", membership_id="member-a", scopes=["ai:run"])
    async with factory.begin() as session:
        session.add(TaskRow(
            id="task-a", school_id=principal.school_id, membership_id=principal.membership_id,
            runs=[RunRow(id="run-a", status="succeeded"), RunRow(id="run-b", status="succeeded")],
        ))
        session.add(TaskRow(
            id="task-b", school_id=principal.school_id, membership_id="member-b",
            runs=[RunRow(id="other-owner", status="succeeded")],
        ))
    try:
        yield factory, principal
    finally:
        await engine.dispose()


async def _rows(factory, model, run_id="run-a"):
    async with factory() as session:
        return list((await session.scalars(select(model).where(model.run_id == run_id))).all())


async def _summary(factory, run_id="run-a"):
    async with factory.begin() as session:
        run = await session.get(RunRow, run_id)
        await apply_delivery_gate(session, run, final_text="", user_prompt="")
    events = await _rows(factory, EventRow, run_id)
    return next(event.payload for event in events if event.type == "delivery.summary")


@pytest.fixture
async def artifact_api(ledger, monkeypatch):
    from app import db
    from app.auth import issue_test_token
    from app.main import app
    from app.settings import Settings, get_settings
    from httpx import ASGITransport, AsyncClient

    factory, _principal = ledger
    settings = Settings.model_construct()

    async def session_override():
        async with factory() as session:
            yield session

    def auth(school="school-a", member="member-a", scopes=None):
        token = issue_test_token(
            school_id=school, membership_id=member, scopes=scopes or ["ai:read"],
            settings=settings,
        )
        return {"Authorization": f"Bearer {token}"}

    monkeypatch.setitem(app.dependency_overrides, db.get_session, session_override)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    async with factory.begin() as session:
        task = await session.get(TaskRow, "task-a")
        task.conversation_id = "conversation-a"
        other = await session.get(TaskRow, "task-b")
        other.conversation_id = task.conversation_id
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, auth


@pytest.mark.parametrize("url", [
    "/v1/tasks/task-a", "/v1/artifacts?conversation_id=conversation-a",
])
@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
async def test_api_version_selection_and_download_after_restore(ledger, artifact_api, url, binary):
    factory, principal = ledger
    client, auth = artifact_api
    title = "Report.bin" if binary else "Report.txt"
    contents = [b"original", b"revision", b"new revision"] if binary else [
        "original", "revision", "new revision",
    ]
    store = LedgerArtifactStore(factory, run_id="run-a")
    original = await store.write(principal, title=title, content=contents[0], kind="txt")
    revision = await store.write(principal, title=title, content=contents[1], kind="txt")
    appendix = await store.write(principal, title="Appendix.txt", content="appendix", kind="txt")
    dates = {row.id: row.created_at.isoformat() for row in await _rows(factory, ArtifactRow)}

    async def check_current(expected, content, expected_ids):
        response = await client.get(url, headers=auth())
        assert response.status_code == 200, response.text
        artifacts = response.json()["artifacts"]
        assert [item["id"] for item in artifacts] == expected_ids
        # usePicoTaskLedger's latestArtifactsByFilename keeps the first same-name item.
        selected = next(item for item in artifacts if item["title"].strip().lower() == title.lower())
        assert selected["id"] == expected["artifact_id"]
        downloaded = await client.get(selected["download_path"], headers=auth())
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == (content if binary else content.encode())
        assert downloaded.headers["x-pico-content-sha256"] == expected["content_sha256"]
        for item in artifacts:
            if item["id"] in dates:
                assert item["created_at"] == dates[item["id"]]

    original_id, revision_id = original["artifact_id"], revision["artifact_id"]
    appendix_id = appendix["artifact_id"]
    await check_current(revision, contents[1], [appendix_id, revision_id, original_id])
    restored = await store.write(principal, title=title, content=contents[0], kind="txt")
    assert restored == original
    await check_current(original, contents[0], [original_id, appendix_id, revision_id])
    # A later selection and then a new version must each become current.
    await store.write(principal, title=title, content=contents[1], kind="txt")
    await check_current(revision, contents[1], [revision_id, original_id, appendix_id])
    newest = await store.write(principal, title=title, content=contents[2], kind="txt")
    await check_current(newest, contents[2], [
        newest["artifact_id"], revision_id, original_id, appendix_id,
    ])
    assert len([e for e in await _rows(factory, EventRow) if e.type == "artifact.created"]) == 4


@pytest.mark.parametrize("original_title, revision_title", [
    ("Report.docx", "report.docx"),
    (" Report.docx ", "report.docx"),
    ("Report.docx", " report.docx "),
    ("\tReport.docx\n", "\rreport.docx\t"),
])
@pytest.mark.parametrize("surface", ["list", "task", "conversation"])
async def test_restoring_normalized_title_selects_original_on_all_surfaces(
    ledger, artifact_api, original_title, revision_title, surface,
):
    from docx import Document

    factory, principal = ledger
    client, auth = artifact_api
    contents = []
    for text in ("original", "revision"):
        document = Document()
        document.add_paragraph(text)
        buffer = BytesIO()
        document.save(buffer)
        contents.append(buffer.getvalue())
    store = LedgerArtifactStore(factory, run_id="run-a")
    original = await store.write(
        principal, title=original_title, content=contents[0], kind="docx",
    )
    revision = await store.write(
        principal, title=revision_title, content=contents[1], kind="docx",
    )
    assert revision["artifact_id"] != original["artifact_id"]
    assert (await store.list(principal, limit=10))[0]["artifact_id"] == revision["artifact_id"]
    restored = await store.write(
        principal, title=original_title, content=contents[0], kind="docx",
    )
    assert restored == original
    if surface == "list":
        artifacts = await store.list(principal, limit=10)
        assert [item["artifact_id"] for item in artifacts] == [
            original["artifact_id"], revision["artifact_id"],
        ]
    else:
        url = (
            "/v1/tasks/task-a" if surface == "task"
            else "/v1/artifacts?conversation_id=conversation-a"
        )
        response = await client.get(url, headers=auth())
        assert response.status_code == 200, response.text
        artifacts = response.json()["artifacts"]
        assert [item["id"] for item in artifacts] == [
            original["artifact_id"], revision["artifact_id"],
        ]
        downloaded = await client.get(artifacts[0]["download_path"], headers=auth())
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == contents[0]
        assert downloaded.headers["x-pico-content-sha256"] == original["content_sha256"]
    assert len(await _rows(factory, ArtifactRow)) == 2
    events = sorted(await _rows(factory, EventRow), key=lambda event: event.seq)
    assert [event.type for event in events] == [
        "artifact.created", "artifact.created", "artifact.selected",
    ]
    assert events[-1].payload == {"artifact_id": original["artifact_id"]}
    assert [event.seq for event in events] == [1, 2, 3]
    await store.write(principal, title=original_title, content=contents[0], kind="docx")
    assert len(await _rows(factory, EventRow)) == 3


async def test_api_selection_is_owned_and_empty_lists_stay_empty(ledger, artifact_api):
    factory, principal = ledger
    client, auth = artifact_api
    task_url = "/v1/tasks/task-a"
    conversation_url = "/v1/artifacts?conversation_id=conversation-a"
    for url in (task_url, conversation_url):
        response = await client.get(url, headers=auth())
        assert response.status_code == 200
        assert response.json()["artifacts"] == []
    store = LedgerArtifactStore(factory, run_id="run-a")
    original = await store.write(principal, title="Report.txt", content="original", kind="txt")
    await store.write(principal, title="Report.txt", content="revision", kind="txt")
    await store.write(principal, title="Report.txt", content="original", kind="txt")
    other = SimpleNamespace(school_id="school-a", membership_id="member-b", scopes=["ai:run"])
    other_file = await LedgerArtifactStore(factory, run_id="other-owner").write(
        other, title="Report.txt", content="other owner's file", kind="txt",
    )
    for scopes in (["ai:read"], ["ai:read", "ai:admin"]):
        for url in (task_url, conversation_url):
            response = await client.get(url, headers=auth(scopes=scopes))
            assert response.status_code == 200
            artifacts = response.json()["artifacts"]
            assert artifacts[0]["id"] == original["artifact_id"]
            assert other_file["artifact_id"] not in {item["id"] for item in artifacts}
    own_other = await client.get(conversation_url, headers=auth(member="member-b"))
    assert [item["id"] for item in own_other.json()["artifacts"]] == [other_file["artifact_id"]]
    for headers in (auth(member="member-b"), auth(school="school-b")):
        assert (await client.get(task_url, headers=headers)).status_code == 404
        assert (await client.get(original["download_path"], headers=headers)).status_code == 404
    cross_school = await client.get(conversation_url, headers=auth(school="school-b"))
    assert cross_school.json()["artifacts"] == []


@pytest.mark.parametrize("content", ["report body", b"report bytes"])
async def test_same_run_title_and_digest_reuses_row_and_event(ledger, content):
    factory, principal = ledger
    store = LedgerArtifactStore(factory, run_id="run-a")
    first = await store.write(principal, title="Report.txt", content=content, kind="txt")
    # A fresh store instance is what a second model attempt receives.
    second = await LedgerArtifactStore(factory, run_id="run-a").write(
        principal, title="Report.txt", content=content, kind="txt"
    )
    assert second == first
    assert len(await _rows(factory, ArtifactRow)) == 1
    events = await _rows(factory, EventRow)
    assert [event.type for event in events] == ["artifact.created"]
    assert events[0].payload["artifact_id"] == first["artifact_id"]
    assert events[0].seq == 1


async def test_changed_content_keeps_versions_but_one_summary_title(ledger):
    factory, principal = ledger
    store = LedgerArtifactStore(factory, run_id="run-a")
    first = await store.write(principal, title="Report.txt", content="draft", kind="txt")
    second = await store.write(principal, title="Report.txt", content="final", kind="txt")
    assert first["artifact_id"] != second["artifact_id"]
    assert first["content_sha256"] != second["content_sha256"]
    assert len(await _rows(factory, ArtifactRow)) == 2
    assert len(await _rows(factory, EventRow)) == 2
    summary = await _summary(factory)
    assert summary["titles"] == summary["human_titles"] == ["Report.txt"]
    assert summary["artifact_count"] == 1


async def test_new_run_redelivers_identical_file(ledger):
    factory, principal = ledger
    results = []
    for run_id in ("run-a", "run-b"):
        store = LedgerArtifactStore(factory, run_id=run_id)
        results.append(await store.write(principal, title="Report.txt", content="final", kind="txt"))
        assert len(await _rows(factory, ArtifactRow, run_id)) == 1
        assert len(await _rows(factory, EventRow, run_id)) == 1
    assert results[0]["artifact_id"] != results[1]["artifact_id"]


@pytest.mark.parametrize("original, revision", [("original", "revision"), (b"original", b"revision")])
async def test_restoring_content_selects_reused_version_and_updates_disk(
    ledger, monkeypatch, tmp_path, original, revision,
):
    from pico_orchestrator.sandbox_persist import read_owner_disk_file

    factory, principal = ledger
    monkeypatch.setenv("PICO_SANDBOX_DISK", str(tmp_path / "teacher-disk"))
    store = LedgerArtifactStore(factory, run_id="run-a")
    first = await store.write(principal, title="Report.docx", content=original, kind="docx")
    changed = await store.write(principal, title="Report.docx", content=revision, kind="docx")
    restored = await store.write(principal, title="Report.docx", content=original, kind="docx")
    assert restored == first
    assert changed["artifact_id"] != restored["artifact_id"]
    current = await store.read(principal, artifact_id=None, title="Report.docx")
    assert current["artifact_id"] == restored["artifact_id"]
    assert current["content_sha256"] == first["content_sha256"]
    assert (await store.list(principal, limit=10))[0]["artifact_id"] == first["artifact_id"]
    assert await store.list_run_titles(principal, run_id="run-a") == {
        "Report.docx": first["artifact_id"],
    }
    assert read_owner_disk_file("school-a", "member-a", "Report.docx") == (
        original.encode() if isinstance(original, str) else original
    )
    assert len(await _rows(factory, ArtifactRow)) == 2
    events = sorted(await _rows(factory, EventRow), key=lambda event: event.seq)
    assert [event.type for event in events] == [
        "artifact.created", "artifact.created", "artifact.selected",
    ]
    assert events[-1].payload == {"artifact_id": first["artifact_id"]}
    assert [event.seq for event in events] == [1, 2, 3]
    # Repeating the already selected version changes neither ledger nor selection.
    assert await store.write(principal, title="Report.docx", content=original, kind="docx") == first
    assert len(await _rows(factory, EventRow)) == 3


async def test_concurrent_duplicate_writes_share_record_and_event(ledger):
    factory, principal = ledger
    results = await asyncio.gather(*(
        LedgerArtifactStore(factory, run_id="run-a").write(
            principal, title="Report.txt", content="same content", kind="txt",
        ) for _ in range(4)
    ))
    assert all(result == results[0] for result in results)
    assert len(await _rows(factory, ArtifactRow)) == 1
    assert [event.type for event in await _rows(factory, EventRow)] == ["artifact.created"]


@pytest.mark.parametrize("restore", [False, True], ids=["repeat", "restore"])
async def test_cross_day_reuse_preserves_creation_dates_and_daily_counts(
    ledger, monkeypatch, restore,
):
    from app import db
    from app.workbench_daily import school_workbench_daily

    factory, principal = ledger
    store = LedgerArtifactStore(factory, run_id="run-a")
    first = await store.write(principal, title="Report.txt", content="original", kind="txt")
    async with factory.begin() as session:
        row = await session.get(ArtifactRow, first["artifact_id"])
        row.created_at = datetime(2026, 12, 4, 4, tzinfo=UTC).replace(tzinfo=None)
    if restore:
        revision = await store.write(principal, title="Report.txt", content="revision", kind="txt")
        async with factory.begin() as session:
            row = await session.get(ArtifactRow, revision["artifact_id"])
            row.created_at = datetime(2026, 12, 5, 4, tzinfo=UTC).replace(tzinfo=None)
    before_dates = {row.id: row.created_at for row in await _rows(factory, ArtifactRow)}
    async with factory() as session:
        before_daily = await school_workbench_daily(
            date="2026-12-06", days=3, principal=principal, session=session,
        )
    assert [day["artifacts_created"] for day in before_daily["by_day"]] == [1, int(restore), 0]

    monkeypatch.setattr(db, "_utcnow", lambda: datetime(2026, 12, 6, 4, tzinfo=UTC).replace(tzinfo=None))
    reused = await store.write(principal, title="Report.txt", content="original", kind="txt")
    assert reused == first
    assert {row.id: row.created_at for row in await _rows(factory, ArtifactRow)} == before_dates
    async with factory() as session:
        after_daily = await school_workbench_daily(
            date="2026-12-06", days=3, principal=principal, session=session,
        )
    assert after_daily == before_daily
    # A fresh adapter must agree with the reused ID without changing creation history.
    store = LedgerArtifactStore(factory, run_id="run-a")
    current = await store.read(principal, artifact_id=None, title="Report.txt")
    assert current["artifact_id"] == first["artifact_id"]
    assert current["created_at"] == before_dates[first["artifact_id"]].isoformat()
    assert (await store.list(principal, limit=1))[0]["artifact_id"] == first["artifact_id"]
    assert await store.list_run_titles(principal, run_id="run-a") == {"Report.txt": first["artifact_id"]}
    events = await _rows(factory, EventRow)
    assert len([event for event in events if event.type == "artifact.created"]) == 1 + int(restore)


async def test_write_without_run_still_creates_each_record(ledger):
    factory, principal = ledger
    store = LedgerArtifactStore(factory, task_id="task-a")
    first = await store.write(principal, title="Report.txt", content="final", kind="txt")
    second = await store.write(principal, title="Report.txt", content="final", kind="txt")
    assert first["artifact_id"] != second["artifact_id"]
    assert len(await _rows(factory, ArtifactRow, None)) == 2


async def test_reuse_still_checks_owner(ledger):
    factory, principal = ledger
    store = LedgerArtifactStore(factory, run_id="run-a")
    await store.write(principal, title="Report.txt", content="final", kind="txt")
    other = SimpleNamespace(school_id="school-a", membership_id="member-b", scopes=["ai:run"])
    with pytest.raises(ToolError, match="owner mismatch"):
        await store.write(other, title="Report.txt", content="final", kind="txt")
    own_store = LedgerArtifactStore(factory, run_id="other-owner")
    await own_store.write(other, title="Report.txt", content="final", kind="txt")
    assert len(await _rows(factory, ArtifactRow, "other-owner")) == 1


@pytest.mark.parametrize("titles, expected", [
    (["Report.docx", "report.docx", " Report.docx ", "Appendix.txt", "回复摘要", "工具产物"],
     ["Report.docx", "Appendix.txt"]),
    ([], []),
    (["回复摘要", "工具产物"], []),
])
async def test_summary_normalizes_titles_in_first_seen_order(ledger, titles, expected):
    factory, _principal = ledger
    # Existing ledger rows may predate write deduplication; summary must handle all of them.
    async with factory.begin() as session:
        for title in titles:
            session.add(ArtifactRow(
                task_id="task-a", run_id="run-a", kind="txt", title=title, byte_size=4,
            ))
    summary = await _summary(factory)
    assert summary["titles"] == summary["human_titles"] == expected
    assert summary["artifact_count"] == len(expected) == count_user_artifacts([
        ("txt", title, 4) for title in titles
    ])


@pytest.mark.parametrize("models, live, primary_error, failure_at", [
    (["primary"], False, "upstream 503", None),
    (["primary", "backup"], False, "upstream 503", None),
    (["primary", "backup"], False, "quota exceeded", None),
    (["primary", "backup"], True, "upstream 503", None),
    (["primary", "backup"], False, "wall-stop", None),
    (["primary", "backup"], False, "upstream 503", "construct"),
    (["primary", "backup"], False, "upstream 503", "prepare"),
    (["primary", "backup"], False, "upstream 503", "start"),
    (["primary", "backup"], False, "upstream 503", "prompt"),
    (["primary"], False, "upstream 503", "start"),
    (["primary"], False, "upstream 503", "prompt"),
    (["primary", "backup"], False, "quota exceeded", "auto_retry"),
    (["primary", "backup"], False, "No available channel for model", "auto_retry"),
    (["primary"], False, "quota exceeded", "auto_retry"),
    (["primary", "backup"], False, "upstream 503", "stall"),
])
async def test_failed_attempt_salvages_only_when_final(
    ledger, monkeypatch, tmp_path, models, live, primary_error, failure_at,
):
    from app import db
    from pico_orchestrator import brain_ha, provider
    from pico_orchestrator.true_pi import runner, runtime

    factory, principal = ledger
    monkeypatch.setattr(db, "session_factory", lambda: factory)
    if primary_error == "wall-stop":
        from pico_orchestrator import run_caps

        monkeypatch.setattr(run_caps, "wall_expired", lambda *args: True)
    store = LedgerArtifactStore(factory, run_id="run-a")
    config = provider.ProviderConfig(
        name="openai", base_url="https://gateway.example/v1", api_key="test", model="primary",
    )
    monkeypatch.setattr(provider, "resolve_provider", lambda: config)
    monkeypatch.setattr(runtime, "resolve_provider", lambda: config)
    monkeypatch.setattr(brain_ha, "brain_candidates", lambda *a, **kw: models)
    if failure_at == "stall":
        monkeypatch.setattr(brain_ha, "pi_stall_switch_s", lambda: 0.01)
    monkeypatch.setattr(runtime, "box_mode_for", lambda *a, **kw: True)
    monkeypatch.setattr(runtime, "persist_memory_dir", lambda **kw: None)
    monkeypatch.setattr(runtime.ToolServer, "start", AsyncMock(return_value="https://tools.example"))
    monkeypatch.setattr(runtime.ToolServer, "stop", AsyncMock())
    # A restart's output is in the initial snapshot but belongs to this run (outputs_since).
    monkeypatch.setattr(runner, "list_outputs", AsyncMock(return_value={
        "outputs/Report.txt": {"sha256": "digest", "mtime": 2},
    }))
    fetch = AsyncMock(return_value=b"saved before the failure")
    monkeypatch.setattr(runner, "fetch_output", fetch)
    starts = []

    class Attempt(FakeTransport):
        def __init__(self, **kwargs):
            model = kwargs["model"]
            if failure_at == "construct" and model == models[-1]:
                raise RuntimeError("runner construction failed")
            error = primary_error if model == "primary" or failure_at == "auto_retry" else "upstream 503"
            scripted = [{"type": "agent_start"}, {"type": "turn_start"}]
            if live:
                scripted.append({"type": "thinking_delta", "delta": "Working"})
            scripted.extend([
                {"type": "message_end", "message": {
                    "role": "assistant", "content": [], "stopReason": "error", "errorMessage": error,
                }},
                {"type": "agent_end", "willRetry": False, "messages": []},
            ])
            if failure_at == "auto_retry":
                # Pi is about to retry; runtime aborts before message_end/agent_end.
                scripted = scripted[:2] + [{
                    "type": "auto_retry_start", "attempt": 1, "maxAttempts": 5,
                    "delayMs": 3000, "errorMessage": error,
                }]
            if failure_at == "stall" and model == "primary":
                scripted = scripted[:2]
            super().__init__(scripted=scripted, assistant_text="")
            self.runner = kwargs["runner"]
            self.model = model

        def prepare_agent_home(self):
            if failure_at == "prepare" and self.model == models[-1]:
                raise RuntimeError("runner preparation failed")

        async def start(self):
            starts.append((self.model, len(await _rows(factory, ArtifactRow))))
            if failure_at == "start" and self.model == models[-1]:
                raise TruePiClientError("runner start failed")
            await super().start()

        async def send(self, command):
            if failure_at == "stall" and self.model == "primary" and command.get("type") == "prompt":
                from pico_orchestrator import upstream

                upstream.run_state("run-a").track_llm_request(lambda: None)
            if (failure_at == "prompt" and self.model == models[-1]
                    and command.get("type") == "prompt"):
                raise TruePiClientError("prompt RPC failed")
            await super().send(command)

    monkeypatch.setattr(runner, "RunnerTransport", Attempt)

    async def emit(kind, payload):
        async with factory() as session:
            await append_event(session, "run-a", kind, payload)

    async def not_cancelled():
        return False

    result = await runtime.run_true_pi_agent(
        prompt="Continue the report", principal=principal, emit=emit, is_cancelled=not_cancelled,
        artifact_store=store, run_id="run-a", session_dir=tmp_path,
        caps=RunCaps(backend_model="primary", max_seconds=10, outputs_since=1),
    )
    assert result.status == ("succeeded" if primary_error == "wall-stop" else "failed")
    if primary_error == "wall-stop":
        from pico_orchestrator.user_errors import wall_stop_teacher_text

        assert result.final_text == wall_stop_teacher_text(max_seconds=10, has_deliverable=True)
    expected_models = models[:1] if live or primary_error == "wall-stop" else models
    started_models = expected_models[:-1] if failure_at in {"construct", "prepare"} else expected_models
    assert starts == [(model, 0) for model in started_models]
    assert len(await _rows(factory, ArtifactRow)) == 1
    events = sorted(await _rows(factory, EventRow), key=lambda event: event.seq)
    assert len([event for event in events if event.type == "artifact.created"]) == 1
    assert [event.payload["backend_model"] for event in events if event.type == "run.model"] == (
        [] if failure_at in {"construct", "prepare", "start"} else [expected_models[-1]]
    )
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert fetch.await_count == 1
