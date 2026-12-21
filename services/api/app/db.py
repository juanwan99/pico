"""Pico unique AI ledger — Task / Run / Event / Artifact / ChangeProposal / Workspace."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pico_orchestrator.sandbox_session_event import public_tool_args
from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateIndex

from app.settings import get_settings

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def new_id() -> str:
    return str(uuid.uuid4())


RUN_OWNER_ID = new_id()


class Base(DeclarativeBase):
    pass


class WorkspaceRow(Base):
    """Managed execution boundary (browser-safe; not local full-disk)."""

    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    kind: Mapped[str] = mapped_column(String(32), default="managed")
    note: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(512), default="")
    conversation_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    workspace_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    runs: Mapped[list[RunRow]] = relationship(back_populates="task", cascade="all, delete-orphan")
    artifacts: Mapped[list[ArtifactRow]] = relationship(
        back_populates="task", cascade="all, delete-orphan"
    )


_TASKS_MEMBER_SOURCE_CREATED = Index(
    "ix_tasks_member_source_created",
    TaskRow.school_id,
    TaskRow.membership_id,
    TaskRow.source,
    TaskRow.created_at.desc(),
    TaskRow.id.desc(),
)


class RunRow(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_usage_json: Mapped[str] = mapped_column(Text, default="{}")
    cancel_requested: Mapped[int] = mapped_column(Integer, default=0)
    owner_id: Mapped[str | None] = mapped_column(String(36), default=RUN_OWNER_ID)
    request_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    task: Mapped[TaskRow] = relationship(back_populates="runs")
    events: Mapped[list[EventRow]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="EventRow.seq"
    )


_RUNS_TERMINAL_DONE_AT = Index(
    "ix_runs_terminal_done_at",
    RunRow.status,
    func.coalesce(RunRow.ended_at, RunRow.created_at),
    sqlite_where=text("status IN ('succeeded','failed','cancelled')"),
).ddl_if(dialect="sqlite")


class EventRow(Base):
    __tablename__ = "events"
    __table_args__ = (UniqueConstraint("run_id", "seq", name="uq_events_run_id_seq"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, index=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    run: Mapped[RunRow] = relationship(back_populates="events")

    @property
    def payload(self) -> dict[str, Any]:
        try:
            return json.loads(self.payload_json or "{}")
        except json.JSONDecodeError:
            return {}


_EVENTS_RUN_TYPE = Index("ix_events_run_type", EventRow.run_id, EventRow.type)


UPLOAD_TASK_PREFIX = "edu-read · "


def is_teacher_material(origin: str | None, task_title: str | None) -> bool:
    """pico#1298: only the teacher's own files are library material; Pico's drafts are not."""
    o = str(origin or "")
    if o:
        return o == "upload"
    return str(task_title or "").startswith(UPLOAD_TASK_PREFIX)


class ArtifactRow(Base):
    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id"), index=True)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(64), default="doc")
    title: Mapped[str] = mapped_column(String(512), default="")
    # Payload storage: utf8 text OR base64(binary). Never force binary through UTF-8.
    inline: Mapped[str] = mapped_column(Text, default="")
    content_encoding: Mapped[str] = mapped_column(String(16), default="utf8")
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    byte_size: Mapped[int] = mapped_column(Integer, default=0)
    folder_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    # pico#1298: "pico" = Pico made it, "upload" = the teacher's own file,
    # "" = before #1298 (an upload's task title starts with UPLOAD_TASK_PREFIX).
    origin: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    task: Mapped[TaskRow] = relationship(back_populates="artifacts")


class HtmlPageRow(Base):
    """Published HTML artifact (public GET + collect). Not a second ledger."""

    __tablename__ = "html_pages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String(36), index=True)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    task_id: Mapped[str] = mapped_column(String(36), default="")
    folder_id: Mapped[str] = mapped_column(String(36), default="")
    status: Mapped[str] = mapped_column(String(16), default="live", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ChangeProposalRow(Base):
    """S7 minimal human-confirm path — no silent business write."""

    __tablename__ = "change_proposals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128))
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    title: Mapped[str] = mapped_column(String(512), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(32), default="proposed")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    audit_json: Mapped[str] = mapped_column(Text, default="[]")


class AutomationRow(Base):
    """Scheduled trigger config (browser product; server-side runner)."""

    __tablename__ = "automations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    schedule_kind: Mapped[str] = mapped_column(String(32), default="periodic")  # periodic|interval|once
    schedule_json: Mapped[str] = mapped_column(Text, default="{}")
    workspace_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    enabled: Mapped[int] = mapped_column(Integer, default=1)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class AuditRow(Base):
    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    subject_type: Mapped[str] = mapped_column(String(64), default="")
    subject_id: Mapped[str] = mapped_column(String(64), default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class UsageEventRow(Base):
    """Product usage meter — statistics/management only. No price/currency/billing."""

    __tablename__ = "usage_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_usage_events_idempotency"),
        Index("ix_usage_events_tenant_created", "school_id", "membership_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_unknown: Mapped[int] = mapped_column(Integer, default=0)
    estimated: Mapped[int] = mapped_column(Integer, default=0)
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    source: Mapped[str] = mapped_column(String(64), default="")
    extra_json: Mapped[str] = mapped_column(Text, default="{}")
    idempotency_key: Mapped[str] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class EduSsoJtiRow(Base):
    """One-time edu web SSO tickets. jti is consumed on first successful use."""

    __tablename__ = "edu_sso_jti"

    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    school_id: Mapped[str] = mapped_column(String(128), default="")
    membership_id: Mapped[str] = mapped_column(String(128), default="")
    exp: Mapped[int] = mapped_column(Integer, default=0)
    consumed_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class EduNamedBindRow(Base):
    """Named school item ids for this membership / conversation. Ids only, no bodies."""

    __tablename__ = "edu_named_bind"
    __table_args__ = (
        UniqueConstraint(
            "school_id",
            "membership_id",
            "conversation_id",
            name="edu_named_bind_convo_uniq",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    conversation_id: Mapped[str] = mapped_column(String(128), default="")
    item_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    field_id: Mapped[str] = mapped_column(String(36), default="")
    archive_folder_id: Mapped[str] = mapped_column(String(36), default="")
    search_school: Mapped[int] = mapped_column(Integer, default=0)
    search_field_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class PersonalFolderRow(Base):
    """Membership folders inside 「我的文件」. Not a school library."""

    __tablename__ = "personal_folders"
    __table_args__ = (
        UniqueConstraint(
            "school_id",
            "membership_id",
            "parent_id",
            "name",
            name="personal_folders_parent_name_uniq",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    school_id: Mapped[str] = mapped_column(String(128), index=True)
    membership_id: Mapped[str] = mapped_column(String(128), index=True)
    parent_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    name: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class UserModelEndpointRow(Base):
    """Teacher's own OpenAI-compatible model endpoint (pico#1331 「我的接口」).

    One row per membership; only that membership's turns ever read it. The
    key is Fernet-encrypted (``PICO_ENDPOINT_SECRET``); this table never
    holds a plaintext key.
    """

    __tablename__ = "user_model_endpoint"

    school_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    membership_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    base_url: Mapped[str] = mapped_column(String(512), default="")
    model: Mapped[str] = mapped_column(String(128), default="")
    api_key_enc: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class SchemaMetaRow(Base):
    __tablename__ = "schema_meta"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


# Runs that ended before the seen_at upgrade count as seen; rows are never backfilled (#1926).
RUNS_SEEN_AT_CUTOFF_KEY = "runs_seen_at_cutoff"

_engine = None
_Session: async_sessionmaker[AsyncSession] | None = None
_engine_url: str | None = None


def _sqlite_base_dir() -> Path:
    """Stable base for relative sqlite paths (never follow process cwd).

    Concurrent agent work may chdir into workspaces; resolving `./data/pico.db`
    against Path.cwd() caused intermittent "unable to open database file".
    Prefer /app (container), else nearest repo/package root with data|services.
    """
    app_root = Path("/app")
    if app_root.is_dir():
        return app_root
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "data").is_dir() or (parent / "services").is_dir():
            return parent
    return Path.cwd()


def _normalize_url(url: str) -> str:
    def _abs_sqlite_file(raw: str) -> str:
        if not raw or raw.startswith(":"):
            return raw
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = (_sqlite_base_dir() / path).resolve()
        else:
            path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path.as_posix()

    if url.startswith("sqlite:///"):
        path = url.removeprefix("sqlite:///")
        if path and not path.startswith(":"):
            path = _abs_sqlite_file(path)
            return f"sqlite+aiosqlite:///{path}"
        return url.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
    if url.startswith("sqlite+aiosqlite:///"):
        raw = url.split("sqlite+aiosqlite:///", 1)[-1]
        # strip query if any
        file_part = raw.split("?", 1)[0]
        if file_part and not file_part.startswith(":"):
            abs_path = _abs_sqlite_file(file_part)
            suffix = raw[len(file_part) :]
            return f"sqlite+aiosqlite:///{abs_path}{suffix}"
        return url
    return url


def _migrate_sqlite_seen_at(conn) -> None:
    # sqlite3 autocommits DDL unless a transaction is open: lock, recheck, and commit
    # right away so the index / event scans that follow never hold the write lock.
    conn.exec_driver_sql("BEGIN IMMEDIATE")
    if "seen_at" not in {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(runs)")}:
        conn.exec_driver_sql("ALTER TABLE runs ADD COLUMN seen_at DATETIME")
        conn.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            text("INSERT OR IGNORE INTO schema_meta (key, value) VALUES (:k, :v)"),
            {"k": RUNS_SEEN_AT_CUTOFF_KEY, "v": _utcnow().isoformat()},
        )
    conn.exec_driver_sql("COMMIT")


async def _migrate_postgres_seen_at(conn) -> None:
    await conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext('pico_runs_seen_at_v1'))")
    found = await conn.exec_driver_sql(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'runs' AND column_name = 'seen_at'"
    )
    if found.first() is None:
        await conn.exec_driver_sql("ALTER TABLE runs ADD COLUMN seen_at TIMESTAMP")
        await conn.execute(
            text(
                "INSERT INTO schema_meta (key, value) VALUES (:k, :v) ON CONFLICT (key) DO NOTHING"
            ),
            {"k": RUNS_SEEN_AT_CUTOFF_KEY, "v": _utcnow().isoformat()},
        )


async def get_runs_seen_at_cutoff(session: AsyncSession) -> datetime | None:
    row = await session.get(SchemaMetaRow, RUNS_SEEN_AT_CUTOFF_KEY)
    if row is None:
        return None
    cutoff = datetime.fromisoformat(row.value)
    return cutoff.astimezone(UTC).replace(tzinfo=None) if cutoff.tzinfo else cutoff


def _migrate_sqlite_sync(conn) -> None:
    run_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(runs)")}
    if "owner_id" not in run_columns:
        conn.exec_driver_sql("ALTER TABLE runs ADD COLUMN owner_id VARCHAR(36)")

    if "request_message_id" not in run_columns:
        conn.exec_driver_sql("ALTER TABLE runs ADD COLUMN request_message_id TEXT")

    if "seen_at" not in run_columns:
        _migrate_sqlite_seen_at(conn)

    run_indexes = {row[1] for row in conn.exec_driver_sql("PRAGMA index_list(runs)")}
    if _RUNS_TERMINAL_DONE_AT.name not in run_indexes:
        conn.execute(CreateIndex(_RUNS_TERMINAL_DONE_AT, if_not_exists=True))
        # Keep the legacy plan probe on the existing table estimates.
        conn.exec_driver_sql("ANALYZE ix_runs_terminal_done_at")

    try:
        rows = conn.execute(text("PRAGMA table_info(tasks)")).fetchall()
    except Exception:  # noqa: BLE001
        return
    tcols = {r[1] for r in rows}
    if "conversation_id" not in tcols:
        conn.execute(text("ALTER TABLE tasks ADD COLUMN conversation_id VARCHAR(128)"))
    if "workspace_id" not in tcols:
        conn.execute(text("ALTER TABLE tasks ADD COLUMN workspace_id VARCHAR(36)"))
    if "source" not in tcols:
        conn.execute(text("ALTER TABLE tasks ADD COLUMN source VARCHAR(16)"))

    task_indexes = {row[1] for row in conn.exec_driver_sql("PRAGMA index_list(tasks)")}
    if _TASKS_MEMBER_SOURCE_CREATED.name not in task_indexes:
        conn.execute(CreateIndex(_TASKS_MEMBER_SOURCE_CREATED, if_not_exists=True))
        conn.exec_driver_sql("ANALYZE ix_tasks_member_source_created")

    event_indexes = {row[1] for row in conn.exec_driver_sql("PRAGMA index_list(events)")}
    if _EVENTS_RUN_TYPE.name not in event_indexes:
        conn.execute(CreateIndex(_EVENTS_RUN_TYPE, if_not_exists=True))
        conn.exec_driver_sql("ANALYZE ix_events_run_type")

    try:
        art_rows = conn.execute(text("PRAGMA table_info(artifacts)")).fetchall()
    except Exception:  # noqa: BLE001
        art_rows = []
    acols = {r[1] for r in art_rows}
    if acols:
        if "content_encoding" not in acols:
            conn.execute(
                text(
                    "ALTER TABLE artifacts ADD COLUMN content_encoding VARCHAR(16) DEFAULT 'utf8'"
                )
            )
        if "content_sha256" not in acols:
            conn.execute(
                text("ALTER TABLE artifacts ADD COLUMN content_sha256 VARCHAR(64) DEFAULT ''")
            )
        if "byte_size" not in acols:
            conn.execute(text("ALTER TABLE artifacts ADD COLUMN byte_size INTEGER DEFAULT 0"))
        if "folder_id" not in acols:
            conn.execute(text("ALTER TABLE artifacts ADD COLUMN folder_id VARCHAR(36) DEFAULT ''"))
        if "origin" not in acols:
            conn.execute(text("ALTER TABLE artifacts ADD COLUMN origin VARCHAR(16) DEFAULT ''"))

    try:
        named_rows = conn.execute(text("PRAGMA table_info(edu_named_bind)")).fetchall()
    except Exception:  # noqa: BLE001
        named_rows = []
    ncols = {r[1] for r in named_rows}
    if ncols and "field_id" not in ncols:
        conn.execute(text("ALTER TABLE edu_named_bind ADD COLUMN field_id VARCHAR(36) DEFAULT ''"))
    if ncols and "archive_folder_id" not in ncols:
        conn.execute(
            text("ALTER TABLE edu_named_bind ADD COLUMN archive_folder_id VARCHAR(36) DEFAULT ''")
        )
    if ncols and "search_school" not in ncols:
        conn.execute(text("ALTER TABLE edu_named_bind ADD COLUMN search_school INTEGER DEFAULT 0"))
    if ncols and "search_field_ids_json" not in ncols:
        conn.execute(
            text("ALTER TABLE edu_named_bind ADD COLUMN search_field_ids_json TEXT DEFAULT '[]'")
        )

    try:
        pf_rows = conn.execute(text("PRAGMA table_info(personal_folders)")).fetchall()
    except Exception:  # noqa: BLE001
        pf_rows = []
    pfcols = {r[1] for r in pf_rows}
    if pfcols and "parent_id" not in pfcols:
        conn.execute(
            text("ALTER TABLE personal_folders ADD COLUMN parent_id VARCHAR(36) DEFAULT ''")
        )
    if pfcols:
        conn.execute(text("DROP INDEX IF EXISTS personal_folders_name_uniq"))
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS personal_folders_parent_name_uniq "
                "ON personal_folders (school_id, membership_id, parent_id, name)"
            )
        )

    duplicate_runs = conn.execute(
        text("SELECT run_id FROM events GROUP BY run_id, seq HAVING COUNT(*) > 1")
    ).scalars()
    for run_id in set(duplicate_runs):
        event_ids = conn.execute(
            text(
                "SELECT id FROM events WHERE run_id = :run_id "
                "ORDER BY seq, created_at, id"
            ),
            {"run_id": run_id},
        ).scalars()
        for seq, event_id in enumerate(event_ids, start=1):
            conn.execute(
                text("UPDATE events SET seq = :seq WHERE id = :event_id"),
                {"seq": seq, "event_id": event_id},
            )
    conn.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS uq_events_run_id_seq ON events (run_id, seq)")
    )


def _scrub_usage_events_sync(conn) -> None:
    from app.usage_ledger import scrub_dirty_usage_events_sync

    # SQLite's user_version records the completed historical ledger cleanup.
    if conn.exec_driver_sql("PRAGMA user_version").scalar_one() >= 1:
        return
    stats = scrub_dirty_usage_events_sync(conn)
    conn.exec_driver_sql("PRAGMA user_version=1")
    if stats.get("estimated") or stats.get("ui_lane"):
        logger.info("usage_events scrub %s", stats)


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    # Concurrent cancel + emit under aiosqlite needs WAL + longer wait (prod #165 lock).
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=60000")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.close()


async def init_db() -> None:
    global _engine, _Session, _engine_url
    settings = get_settings()
    url = _normalize_url(settings.pico_database_url)
    # 建表 / 迁移每个进程只跑一次。每次对话都重跑会抢 sqlite 写锁排队：
    # 11-01 考试阅卷一次 DeepSeek 1–2 秒，经 Pico 要 30–100 秒（edu-core#4503）。
    if _Session is not None and _engine_url == url:
        return
    engine_kwargs: dict[str, Any] = {"echo": False}
    if "sqlite" in url:
        # aiosqlite + default QueuePool can surface "unable to open database file"
        # under overlapping runs/cancel (stage #256 concurrent window).
        # NullPool: one connection per checkout; WAL + busy_timeout handle locks.
        engine_kwargs["poolclass"] = NullPool
        engine_kwargs["connect_args"] = {
            "timeout": 30.0,
            "check_same_thread": False,
        }
    _engine = create_async_engine(url, **engine_kwargs)
    if "sqlite" in url:
        event.listen(_engine.sync_engine, "connect", _enable_sqlite_foreign_keys)
    _Session = async_sessionmaker(_engine, expire_on_commit=False)
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if "sqlite" in url:
            await conn.run_sync(_migrate_sqlite_sync)
            await conn.run_sync(_scrub_usage_events_sync)
        elif conn.dialect.name == "postgresql":
            await conn.exec_driver_sql(
                "ALTER TABLE runs ADD COLUMN IF NOT EXISTS request_message_id TEXT"
            )
            await _migrate_postgres_seen_at(conn)
    _engine_url = url


async def get_session() -> AsyncIterator[AsyncSession]:
    if _Session is None:
        await init_db()
    assert _Session is not None
    async with _Session() as session:
        yield session


def session_factory() -> async_sessionmaker[AsyncSession]:
    if _Session is None:
        raise RuntimeError("DB not initialized — call init_db() first")
    return _Session


async def lock_sqlite_writer(session: AsyncSession) -> None:
    # A recovery scan reads status before writing it. Serialize it with live cancels.
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(text("BEGIN IMMEDIATE"))


async def append_event(
    session: AsyncSession,
    run_id: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    commit: bool = True,
) -> EventRow:
    # One INSERT that reads max(seq) itself (#1135, 32 boxes): a SELECT first and
    # then an INSERT upgrades a read snapshot to a write, which SQLite WAL refuses
    # at once — no busy_timeout — whenever another run committed in between. A
    # write as the transaction's first statement waits its turn instead. A caller's
    # read-only snapshot is closed first for the same reason; commit=True commits
    # its work anyway.
    if commit and session.in_transaction():
        await session.commit()
    if event_type == "tool.call" and isinstance(payload.get("arguments"), dict):
        # Typed text / form values never land in the ledger, whatever runtime emitted it.
        payload = {
            **payload,
            "arguments": public_tool_args(str(payload.get("tool") or ""), payload["arguments"]),
        }
    payload_json = json.dumps(payload, ensure_ascii=False)
    next_seq = (
        select(func.coalesce(func.max(EventRow.seq), 0) + 1)
        .where(EventRow.run_id == run_id)
        .scalar_subquery()
    )
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            row_id = new_id()
            async with session.begin_nested():
                await session.execute(
                    insert(EventRow).values(
                        id=row_id,
                        run_id=run_id,
                        seq=next_seq,
                        type=event_type,
                        payload_json=payload_json,
                        created_at=_utcnow(),
                    )
                )
            row = await session.get(EventRow, row_id)
            assert row is not None
            if commit:
                await session.commit()
            return row
        except IntegrityError as exc:
            last_err = exc
            if attempt >= 4:
                raise
            await session.rollback()
        except OperationalError as exc:
            last_err = exc
            # sqlite locked / unable to open under concurrent cancel/emit
            if attempt >= 4:
                raise
            await session.rollback()
            await asyncio.sleep(0.2 * (attempt + 1))
    raise RuntimeError(f"event sequence allocation exhausted: {last_err!r}")
