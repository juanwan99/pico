"""#1571: repeated workspace salvage must not duplicate deliveries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.artifact_store import LedgerArtifactStore
from app.db import ArtifactRow, Base, EventRow, RunRow, TaskRow, append_event
from app.delivery_gate import apply_delivery_gate
from pico_orchestrator.delivery_policy import count_user_artifacts
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import FakeTransport
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
async def ledger(monkeypatch):
    monkeypatch.delenv("PICO_SANDBOX_DISK", raising=False)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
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


@pytest.mark.parametrize("models, live, primary_error", [
    (["primary"], False, "upstream 503"),
    (["primary", "backup"], False, "upstream 503"),
    (["primary", "backup"], False, "quota exceeded"),
    (["primary", "backup"], True, "upstream 503"),
    (["primary", "backup"], False, "wall-stop"),
])
async def test_failed_attempt_salvages_only_when_final(
    ledger, monkeypatch, tmp_path, models, live, primary_error,
):
    from pico_orchestrator import brain_ha, provider
    from pico_orchestrator.true_pi import runner, runtime

    factory, principal = ledger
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
            error = primary_error if model == "primary" else "upstream 503"
            scripted = [{"type": "agent_start"}, {"type": "turn_start"}]
            if live:
                scripted.append({"type": "thinking_delta", "delta": "Working"})
            scripted.extend([
                {"type": "message_end", "message": {
                    "role": "assistant", "content": [], "stopReason": "error", "errorMessage": error,
                }},
                {"type": "agent_end", "willRetry": False, "messages": []},
            ])
            super().__init__(scripted=scripted, assistant_text="")
            self.runner = kwargs["runner"]
            self.model = model

        def prepare_agent_home(self):
            pass

        async def start(self):
            starts.append((self.model, len(await _rows(factory, ArtifactRow))))
            await super().start()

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
    assert starts == [(model, 0) for model in expected_models]
    assert len(await _rows(factory, ArtifactRow)) == 1
    events = sorted(await _rows(factory, EventRow), key=lambda event: event.seq)
    assert len([event for event in events if event.type == "artifact.created"]) == 1
    assert [event.payload["backend_model"] for event in events if event.type == "run.model"] == [
        expected_models[-1]
    ]
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert fetch.await_count == 1
