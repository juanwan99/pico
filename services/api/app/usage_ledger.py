"""Product usage ledger — statistics/management only. Never billing.

Write path is retryable and must not break the main Run path.
See docs/USAGE-LEDGER.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from pico_orchestrator import upstream
from pico_orchestrator.grading_models import LANE_TAG, current_grading_school
from pico_orchestrator.usage_parse import (
    add_usage,
    billed_model_id,
    is_ui_lane,
    parse_usage_blob,
    usage_extra_bits,
)
from sqlalchemy import and_, case, func, or_, select, text, tuple_, union
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import Principal
from app.db import RunRow, TaskRow, UsageEventRow, new_id, session_factory

logger = logging.getLogger(__name__)

USAGE_KINDS = frozenset({"llm", "search", "sandbox", "image", "api", "other"})
# extra.status on llm rows (edu-core#5295); a row without it succeeded.
USAGE_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
USAGE_EXPORT_SCHEMA = "pico.usage.v1"
USAGE_PAGE_SIZE = 50
BILLING_COLUMN_NAMES = frozenset(
    {
        "price",
        "currency",
        "cost",
        "charge",
        "amount",
        "billing",
        "payment",
        "package",
        "debit",
        "invoice",
    }
)
_FORMULA_EXTRA_KEYS = frozenset(
    {
        "millipoints",
        "rate",
        "scale",
        "formula",
        "per_token",
        "multiplier",
        "per_token_milli",
        "tokens_per_point",
    }
)
_FORBIDDEN_EXTRA_KEYS = BILLING_COLUMN_NAMES | _FORMULA_EXTRA_KEYS
_TEACHER_HIDDEN_EVENT_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "tokens_unknown",
        "estimated",
    }
)
_TEACHER_EXTRA_DROP = frozenset(
    {
        "cached_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "cacheRead",
        "cacheWrite",
        "cache_read",
        "cache_write",
        "totalTokens",
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "channel_id",
        "error",
    }
)
_PUBLIC_RUN_USAGE_KEEP = frozenset({"skill_snapshot", "durable_checkpoint"})


@dataclass(frozen=True)
class TokenFields:
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    tokens_unknown: bool
    estimated: bool

    @classmethod
    def unknown(cls) -> TokenFields:
        return cls(None, None, None, True, False)


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def extract_token_fields(usage: dict[str, Any] | None) -> TokenFields:
    """Map provider/run usage dicts onto ledger token columns.

    Honest unknown: missing keys, uninitialized all-zero counters, or
    char/4 ``estimated`` blobs. Never invent a billing-grade zero.
    """
    parsed = parse_usage_blob(usage) if isinstance(usage, dict) else None
    if not parsed or parsed.get("estimated"):
        return TokenFields.unknown()
    return TokenFields(
        prompt_tokens=_int_or_none(parsed.get("prompt_tokens")),
        completion_tokens=_int_or_none(parsed.get("completion_tokens")),
        total_tokens=_int_or_none(parsed.get("total_tokens")),
        tokens_unknown=False,
        estimated=False,
    )


def _strip_money_keys(extra: dict[str, Any] | None) -> dict[str, Any]:
    if not extra:
        return {}
    return {k: v for k, v in extra.items() if str(k).lower() not in _FORBIDDEN_EXTRA_KEYS}


def _row_extra(row: UsageEventRow) -> dict[str, Any]:
    try:
        extra = json.loads(row.extra_json or "{}")
    except json.JSONDecodeError:
        extra = {}
    return extra if isinstance(extra, dict) else {}


def _missing_failure_fields(current: dict[str, Any], failure: dict[str, Any]) -> dict[str, Any]:
    """A later settlement or idempotent emit may complete, never reclassify, the failure."""
    return {
        key: failure[key]
        for key in ("status", "error_code", "http_status", "error")
        if current.get(key) in (None, "") and failure.get(key) not in (None, "")
    }


def _usage_with_run_status():
    return select(UsageEventRow, RunRow.status).outerjoin(RunRow, UsageEventRow.run_id == RunRow.id)


def _row_meter_kwargs(row: UsageEventRow, run_status: str | None = None) -> dict[str, Any]:
    extra = _strip_money_keys(_row_extra(row))
    # Tools predate the outcome. Pass it only to the meter, never into the event payload.
    if run_status == "failed":
        extra["status"] = run_status
    return {
        "tokens_unknown": bool(row.tokens_unknown),
        "total_tokens": row.total_tokens,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "extra": extra,
        "kind": row.kind,
        "model": row.model,
    }


def usage_event_dict(row: UsageEventRow, run_status: str | None = None) -> dict[str, Any]:
    extra = _strip_money_keys(_row_extra(row))
    if extra.get("bill_to") not in {"school", "member", "personal"}:
        extra["bill_to"] = "member"
    from app.points_meter import points_from_row

    points = points_from_row(**_row_meter_kwargs(row, run_status))
    return {
        "id": row.id,
        "school_id": row.school_id,
        "membership_id": row.membership_id,
        "kind": row.kind,
        "model": row.model,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "total_tokens": row.total_tokens,
        "tokens_unknown": bool(row.tokens_unknown),
        "estimated": bool(row.estimated),
        "task_id": row.task_id,
        "run_id": row.run_id,
        "source": row.source,
        "extra": extra,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "points": points,
        "billing": False,
        "schema": USAGE_EXPORT_SCHEMA,
    }


def teacher_usage_event_dict(row: UsageEventRow, run_status: str | None) -> dict[str, Any]:
    """Teacher-facing row: derived points only. No token columns, no formula keys."""
    body = usage_event_dict(row, run_status)
    for key in _TEACHER_HIDDEN_EVENT_KEYS:
        body.pop(key, None)
    extra = body.get("extra") if isinstance(body.get("extra"), dict) else {}
    body["extra"] = {
        k: v
        for k, v in extra.items()
        if str(k) not in _TEACHER_EXTRA_DROP and str(k).lower() not in _FORBIDDEN_EXTRA_KEYS
    }
    return body


def public_run_usage_blob(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Run JSON for teachers: keep skill/checkpoint, never token/cost meter fields."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in _PUBLIC_RUN_USAGE_KEEP}


def schema_has_billing_columns() -> bool:
    cols = {c.name.lower() for c in UsageEventRow.__table__.columns}
    return bool(cols & BILLING_COLUMN_NAMES)


def _backend_from_payload(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    backend = str(payload.get("backend_model") or "").strip()
    if backend and not is_ui_lane(backend):
        return backend
    return None


def scrub_dirty_usage_events_sync(conn) -> dict[str, int]:
    """Drop char/4 token numbers and UI-lane model ids. Keep who/when/kind.

    Idempotent. Historical identity stays; fake integers do not. Do not guess
    today's backend for old pico-fast rows unless ``run.model`` recorded one.
    """
    from sqlalchemy import text

    stats = {"estimated": 0, "ui_lane": 0, "backend_recovered": 0}
    tables = {
        str(r[0])
        for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
    }
    if "usage_events" not in tables:
        return stats
    rows = conn.execute(
        text(
            "SELECT id, model, estimated, extra_json, run_id "
            "FROM usage_events"
        )
    ).fetchall()
    have_events = "events" in tables
    for row in rows:
        event_id, model, estimated, extra_raw, run_id = row
        try:
            extra = json.loads(extra_raw or "{}")
        except json.JSONDecodeError:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        extra = _strip_money_keys(extra)
        if int(estimated or 0) == 1:
            extra["scrubbed"] = "estimated_char4"
            extra.pop("rejected_estimate", None)
            conn.execute(
                text(
                    "UPDATE usage_events SET prompt_tokens=NULL, completion_tokens=NULL, "
                    "total_tokens=NULL, tokens_unknown=1, estimated=0, extra_json=:extra "
                    "WHERE id=:id"
                ),
                {"extra": json.dumps(extra, ensure_ascii=False), "id": event_id},
            )
            stats["estimated"] += 1
        model_n = (model or "").strip() or None
        if not is_ui_lane(model_n):
            continue
        extra.setdefault("ui_model", model_n)
        backend = None
        if have_events and run_id:
            ev = conn.execute(
                text(
                    "SELECT payload_json FROM events "
                    "WHERE run_id=:rid AND type='run.model' "
                    "ORDER BY seq DESC LIMIT 1"
                ),
                {"rid": run_id},
            ).fetchone()
            if ev:
                backend = _backend_from_payload(ev[0])
        if backend:
            extra.pop("scrubbed_model", None)
            conn.execute(
                text(
                    "UPDATE usage_events SET model=:model, extra_json=:extra WHERE id=:id"
                ),
                {
                    "model": backend,
                    "extra": json.dumps(extra, ensure_ascii=False),
                    "id": event_id,
                },
            )
            stats["backend_recovered"] += 1
            stats["ui_lane"] += 1
        else:
            extra["scrubbed_model"] = "ui_lane"
            conn.execute(
                text(
                    "UPDATE usage_events SET model=NULL, extra_json=:extra WHERE id=:id"
                ),
                {"extra": json.dumps(extra, ensure_ascii=False), "id": event_id},
            )
            stats["ui_lane"] += 1
    return stats


def _resolve_bill_to(explicit: str | None) -> str:
    """school only from school-run bind or explicit emit arg. extra_json cannot raise it."""
    if (explicit or "").strip().lower() == "school":
        return "school"
    # pico#1331「我的接口」: the model call rode the teacher's own endpoint —
    # zero Pico points (see milli_from_row). Explicit only; never inferred.
    if (explicit or "").strip().lower() == "personal":
        return "personal"
    try:
        from pico_orchestrator.usage_hook import current_usage_bind
    except ImportError:
        return "member"
    bind = current_usage_bind()
    if bind is not None and getattr(bind, "bill_to", None) == "school":
        return "school"
    return "member"


def _resolve_entry() -> str:
    try:
        from pico_orchestrator.usage_hook import current_usage_entry
    except ImportError:  # swallow-ok: 只装了 api 没装编排包（单测 / 老镜像），入口记 unknown，和上面 bill_to 记 member 同理
        return "unknown"
    return current_usage_entry()


def _personal_bill_clause():
    """Teacher/personal reads skip school-billed rows. Missing tag = member (old rows)."""
    col = func.json_extract(UsageEventRow.extra_json, "$.bill_to")
    return or_(col.is_(None), col != "school")


async def record_usage_event(
    *,
    school_id: str,
    membership_id: str,
    kind: str,
    model: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    total_tokens: int | None = None,
    tokens_unknown: bool = False,
    estimated: bool = False,
    task_id: str | None = None,
    run_id: str | None = None,
    source: str = "",
    extra: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    bill_to: str | None = None,
) -> UsageEventRow | None:
    """Persist one usage row. Never raises to the caller (Run path stays up)."""
    try:
        return await _record_usage_event_inner(
            school_id=school_id,
            membership_id=membership_id,
            kind=kind,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            tokens_unknown=tokens_unknown,
            estimated=estimated,
            task_id=task_id,
            run_id=run_id,
            source=source,
            extra=extra,
            idempotency_key=idempotency_key,
            bill_to=bill_to,
        )
    except Exception:
        logger.exception("usage_events write failed; run path continues")
        return None


async def _record_usage_event_inner(
    *,
    school_id: str,
    membership_id: str,
    kind: str,
    model: str | None,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    total_tokens: int | None,
    tokens_unknown: bool,
    estimated: bool,
    task_id: str | None,
    run_id: str | None,
    source: str,
    extra: dict[str, Any] | None,
    idempotency_key: str | None,
    bill_to: str | None = None,
) -> UsageEventRow | None:
    kind_n = (kind or "").strip().lower()
    if kind_n not in USAGE_KINDS:
        logger.warning("usage_events rejected unknown kind=%r", kind)
        return None
    school = (school_id or "").strip()
    member = (membership_id or "").strip()
    if not school or not member:
        logger.warning("usage_events missing tenant identity")
        return None
    key = (idempotency_key or "").strip() or f"{kind_n}:{new_id()}"
    extra_clean = _strip_money_keys(extra if isinstance(extra, dict) else None)
    extra_clean.pop("bill_to", None)
    extra_clean["bill_to"] = _resolve_bill_to(bill_to)
    # edu-core#5288: entry comes from the ticket (or tool bind), never from the caller's extra.
    extra_clean["entry"] = _resolve_entry()
    model_n = (model or "").strip() or None
    if is_ui_lane(model_n):
        extra_clean.setdefault("ui_model", model_n)
        model_n = None
    if estimated or (
        prompt_tokens is None and completion_tokens is None and total_tokens is None
    ):
        if estimated:
            extra_clean["rejected_estimate"] = True
        prompt_tokens = None
        completion_tokens = None
        total_tokens = None
        tokens_unknown = True
        estimated = False
    if not tokens_unknown:
        from app.points_meter import normalize_token_counts

        norm = normalize_token_counts(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            cached_tokens=extra_clean.get("cached_tokens"),
            cache_write_tokens=extra_clean.get("cache_write_tokens")
            or extra_clean.get("cacheWrite"),
        )
        prompt_tokens = norm["prompt_tokens"]
        completion_tokens = norm["completion_tokens"]
        total_tokens = norm["total_tokens"]
        if norm["cached_tokens"]:
            extra_clean["cached_tokens"] = norm["cached_tokens"]
        if norm["cache_write_tokens"]:
            extra_clean["cache_write_tokens"] = norm["cache_write_tokens"]
    factory = session_factory()
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            async with factory() as session:
                row = UsageEventRow(
                    id=new_id(),
                    school_id=school,
                    membership_id=member,
                    kind=kind_n,
                    model=model_n,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    total_tokens=total_tokens,
                    tokens_unknown=1 if tokens_unknown else 0,
                    estimated=1 if estimated else 0,
                    task_id=task_id,
                    run_id=run_id,
                    source=(source or "")[:64],
                    extra_json=json.dumps(extra_clean, ensure_ascii=False),
                    idempotency_key=key[:160],
                )
                session.add(row)
                await session.commit()
                await session.refresh(row)
                return row
        except IntegrityError:
            # Retry of the same idempotency key — already recorded.
            async with factory() as session:
                existing = await session.execute(
                    select(UsageEventRow).where(UsageEventRow.idempotency_key == key[:160])
                )
                found = existing.scalar_one_or_none()
                if found is not None:
                    if extra_clean.get("status") == "failed":
                        current = _row_extra(found)
                        missing = _missing_failure_fields(current, extra_clean)
                        if missing:
                            found.extra_json = json.dumps({**current, **missing}, ensure_ascii=False)
                            await session.commit()
                    return found
            return None
        except OperationalError as exc:
            last_err = exc
            if attempt >= 4:
                raise
            await asyncio.sleep(0.05 * (attempt + 1))
        except RuntimeError:
            # DB not initialized — still must not break Run.
            logger.exception("usage_events write skipped (db not ready)")
            return None
    raise RuntimeError(f"usage_events write exhausted: {last_err!r}")


async def _backend_model_from_events(session: AsyncSession, run_id: str) -> str | None:
    from sqlalchemy import select

    from app.db import EventRow

    result = await session.execute(
        select(EventRow.payload_json)
        .where(EventRow.run_id == run_id, EventRow.type == "run.model")
        .order_by(EventRow.seq.desc())
        .limit(1)
    )
    raw = result.scalar_one_or_none()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    backend = str(payload.get("backend_model") or "").strip()
    return backend or None


async def _calls_before_restart(session: AsyncSession, run_id: str) -> int | None:
    """Relay calls earlier processes answered for this run; None if it never moved process."""
    from app.db import EventRow

    rows = (
        await session.execute(
            select(EventRow.payload_json).where(
                EventRow.run_id == run_id, EventRow.type == "run.interrupted"
            )
        )
    ).scalars().all()
    if not rows:
        return None
    return sum(int(json.loads(raw).get("calls") or 0) for raw in rows)


async def emit_llm_usage_after_run(
    run_id: str,
    *,
    token_usage: dict[str, Any] | None = None,
    prompt: str | None = None,
    completion: str | None = None,
    source: str = "",
    school_id: str | None = None,
    membership_id: str | None = None,
    model: str | None = None,
    task_id: str | None = None,
    estimate_if_missing: bool = False,
    bill_to: str | None = None,
    failure: dict[str, Any] | None = None,
) -> None:
    """Best-effort llm event for a finished Run. Safe to call after commit.

    Default is honest unknown when the provider did not return usage.
    ``estimate_if_missing`` is ignored — char/4 is never stored.
    A run that did not succeed gets ``extra.status``; a failed one also gets the
    caller's ``failure`` (error_code / http_status / error, edu-core#5295).
    """
    from app.db import RunRow

    rid = (run_id or "").strip()
    if not rid:
        return
    school = school_id
    member = membership_id
    model_id = model
    ui_model: str | None = None
    tid = task_id
    usage = token_usage
    backend_from_event: str | None = None
    run_status: str | None = None
    committed_failure: dict[str, Any] = {}
    calls_before_restart: int | None = None
    try:
        factory = session_factory()
        async with factory() as session:
            run = await session.get(RunRow, rid)
            if run is None and (school is None or member is None):
                return
            if run is not None:
                tid = tid or run.task_id
                ui_model = (run.model or "").strip() or None
                model_id = model_id or ui_model
                run_status = (run.status or "").strip() or None
                backend_from_event = await _backend_model_from_events(session, rid)
                calls_before_restart = await _calls_before_restart(session, rid)
                if run_status == "failed":
                    committed_failure = await _failure_extra_for_run(session, rid, run)
                if usage is None:
                    try:
                        parsed = json.loads(run.token_usage_json or "{}")
                        usage = parsed if isinstance(parsed, dict) else None
                    except json.JSONDecodeError:
                        usage = None
                if school is None or member is None:
                    task = await session.get(TaskRow, run.task_id)
                    if task is None:
                        return
                    school = school or task.school_id
                    member = member or task.membership_id
    except Exception:
        logger.exception("usage_events could not load run %s", rid)
        return

    if not school or not member:
        return
    usage_dict = usage if isinstance(usage, dict) else None
    fields = extract_token_fields(usage_dict)
    _ = prompt, completion, estimate_if_missing
    billed = billed_model_id(model_id, backend_from_event)
    extra = usage_extra_bits(usage_dict)
    if ui_model and is_ui_lane(ui_model):
        extra.setdefault("ui_model", ui_model)
    if current_grading_school() is not None:
        # Exam marking is its own line on the bill (pico#1379, edu-core#4576).
        extra["lane"] = LANE_TAG
    calls = upstream.answered_calls(rid)
    if calls is not None or calls_before_restart is not None:
        # Requests the relay answered for this run = New API log rows (edu-core#4350),
        # plus those earlier processes left on run.interrupted (#1825).
        extra["calls"] = (calls_before_restart or 0) + (calls or 0)
    if run_status and run_status != "succeeded":
        extra["status"] = run_status
        if run_status == "failed":
            # The terminal event has the runtime code. The HTTP caller may only
            # have a broad classification derived from the error text.
            extra.update({k: v for k, v in (failure or {}).items() if v not in (None, "")})
            extra.update(_missing_failure_fields(extra, committed_failure))
    if fields.tokens_unknown:
        extra.setdefault("reason", "provider_usage_missing")
        if run_status == "failed":
            extra.setdefault("fail_without_usage", True)
    try:
        from app.channel_rates import load_rate_card

        rate = load_rate_card().find(kind="llm", model=billed)
        if rate is not None:
            extra.setdefault("channel_id", rate.id)
    except Exception:
        logger.debug("llm channel_id lookup skipped", exc_info=True)
    await record_usage_event(
        school_id=school,
        membership_id=member,
        kind="llm",
        model=billed,
        prompt_tokens=fields.prompt_tokens,
        completion_tokens=fields.completion_tokens,
        total_tokens=fields.total_tokens,
        tokens_unknown=fields.tokens_unknown,
        estimated=fields.estimated,
        task_id=tid,
        run_id=rid,
        source=source or "llm",
        extra=extra or None,
        idempotency_key=f"llm:{rid}",
        bill_to=bill_to,
    )


def _tenant_filter(principal: Principal, membership_id: str | None) -> tuple[str, str]:
    """Return (school_id, membership_id) the caller is allowed to read."""
    school = principal.school_id
    want = (membership_id or "").strip() or principal.membership_id
    if want != principal.membership_id and "ai:admin" not in principal.scopes:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "usage.forbidden", "message": "cannot read another account"},
        )
    return school, want


async def last_known_billable_milli(
    session: AsyncSession,
    principal: Principal,
    conversation_id: str | None = None,
) -> int | None:
    """Latest weighted millipoints for this conversation. New chats do not borrow."""
    from app.points_meter import milli_from_row

    school, member = _tenant_filter(principal, None)
    cid = (conversation_id or "").strip()
    if not cid or cid.lower() in {"new", "search"}:
        return None
    q = (
        select(UsageEventRow)
        .join(TaskRow, UsageEventRow.task_id == TaskRow.id)
        .outerjoin(RunRow, UsageEventRow.run_id == RunRow.id)
        .where(
            UsageEventRow.school_id == school,
            UsageEventRow.membership_id == member,
            TaskRow.conversation_id == cid,
            _personal_bill_clause(),
            or_(RunRow.status.is_(None), RunRow.status != "failed"),
        )
        .order_by(UsageEventRow.created_at.desc())
        .limit(20)
    )
    rows = list((await session.execute(q)).scalars().all())
    for row in rows:
        if _row_extra(row).get("status") == "failed":
            continue
        milli = milli_from_row(**_row_meter_kwargs(row))
        if milli is not None:
            return milli
    return None


async def quote_points_for_principal(
    session: AsyncSession,
    principal: Principal,
    input_chars: int,
    conversation_id: str | None = None,
) -> str:
    """Composer 预计: this conversation's last weighted bill, else resident floor."""
    from app.points_meter import quote_points_from_input_len

    last = await last_known_billable_milli(session, principal, conversation_id)
    return quote_points_from_input_len(input_chars, resident_milli=last)


_SHANGHAI = timezone(timedelta(hours=8))


def shanghai_day_bounds_utc(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Today in Asia/Shanghai as naive-UTC [start, end) — the school day the
    allowance resets on (owner 2026-09-16). No DST in CN."""
    current = (now or datetime.now(UTC)).astimezone(_SHANGHAI)
    start_local = current.replace(hour=0, minute=0, second=0, microsecond=0)
    start = start_local.astimezone(UTC).replace(tzinfo=None)
    return start, start + timedelta(days=1)


async def used_millipoints_today(session: AsyncSession, principal: Principal) -> int:
    """This person's priced usage today (member-billed rows only). Not a wallet:
    the sum is recomputed from usage_events every call."""
    from app.points_meter import milli_from_row

    start, end = shanghai_day_bounds_utc()
    q = select(UsageEventRow).outerjoin(RunRow, UsageEventRow.run_id == RunRow.id).where(
        UsageEventRow.school_id == principal.school_id,
        UsageEventRow.membership_id == principal.membership_id,
        UsageEventRow.created_at >= start,
        UsageEventRow.created_at < end,
        _personal_bill_clause(),
        or_(RunRow.status.is_(None), RunRow.status != "failed"),
    )
    rows = list((await session.execute(q)).scalars().all())
    total = 0
    for row in rows:
        milli = milli_from_row(**_row_meter_kwargs(row))
        if milli:
            total += int(milli)
    return total


async def enforce_allowance(
    session: AsyncSession,
    principal: Principal,
    *,
    quote_milli: int = 0,
) -> dict[str, Any] | None:
    """Gate a new turn on the JWT allowance (#1042). None = no allowance claim, no
    gate. A turn already running is never cut; only the next one is refused."""
    from fastapi import HTTPException, status
    from pico_orchestrator.features import allowance_millipoints

    allowance = allowance_millipoints(principal)
    if allowance is None:
        return None
    used = await used_millipoints_today(session, principal)
    if used + max(0, int(quote_milli)) > allowance:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "points.exhausted",
                "message": "今日积分已用完，明天 0 点恢复，或充值后再试。",
            },
        )
    return {"allowance_milli": allowance, "used_milli": used}


def _day_bounds(day: str) -> tuple[datetime, datetime]:
    """One Beijing calendar day as naive-UTC [start, end) — the school's day (edu-core#4350)."""
    try:
        y, m, d = (int(p) for p in day.strip().split("-"))
        start = datetime(y, m, d, tzinfo=_SHANGHAI).astimezone(UTC).replace(tzinfo=None)
    except ValueError as exc:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "usage.bad_day", "message": "day must be YYYY-MM-DD"},
        ) from exc
    return start, start + timedelta(days=1)


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    """One Beijing calendar month (YYYY-MM) as naive-UTC [start, end)."""
    try:
        y, m = (int(p) for p in month.strip().split("-"))
        start = datetime(y, m, 1, tzinfo=_SHANGHAI)
        end = datetime(y + m // 12, m % 12 + 1, 1, tzinfo=_SHANGHAI)
    except ValueError as exc:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "usage.bad_month", "message": "month must be YYYY-MM"},
        ) from exc
    return (
        start.astimezone(UTC).replace(tzinfo=None),
        end.astimezone(UTC).replace(tzinfo=None),
    )


def _beijing_day(at: datetime) -> str:
    """Naive-UTC timestamp → its Beijing calendar day."""
    return (at + timedelta(hours=8)).strftime("%Y-%m-%d")


def _row_bill_to(row: UsageEventRow) -> str:
    """Who pays the row; old rows without a tag are the teacher's own."""
    return str(_row_extra(row).get("bill_to") or "member")


def _row_entry(row: UsageEventRow) -> str:
    """Which AI place the row came from; rows before edu-core#5288 are unknown."""
    return str(_row_extra(row).get("entry") or "unknown")


def _row_calls(row: UsageEventRow) -> int:
    """Upstream requests behind the row, the way usage-reconcile counts them (edu-core#4350):
    a chat run carries its answered count (0 allowed); other rows that record ``calls``
    (exam answer-extract retries) count them, at least one; rows without it are one call."""
    calls = _row_extra(row).get("calls")
    if not isinstance(calls, int) or isinstance(calls, bool) or calls < 0:
        return 1
    return calls if row.kind == "llm" else max(1, calls)


def _rollup(rows: list[tuple[UsageEventRow, str | None]], key: Any) -> dict[Any, dict[str, Any]]:
    """Group rows and price each one on its own model and cache split (#1173),
    the way 实际 and the edu export do — never a summed-token guess."""
    from app.points_meter import milli_from_row

    groups: dict[Any, dict[str, Any]] = {}
    for row, run_status in rows:
        g = groups.setdefault(
            key(row),
            {"event_count": 0, "calls": 0, "total_tokens": None, "unknown_count": 0, "milli": None},
        )
        g["event_count"] += 1
        g["calls"] += _row_calls(row)
        g["unknown_count"] += int(bool(row.tokens_unknown))
        if row.total_tokens is not None:
            g["total_tokens"] = (g["total_tokens"] or 0) + int(row.total_tokens)
        milli = milli_from_row(**_row_meter_kwargs(row, run_status))
        if milli is not None:
            g["milli"] = (g["milli"] or 0) + milli
    return groups


def _rollup_points(group: dict[str, Any]) -> str | None:
    from app.points_meter import format_millipoints

    return None if group["milli"] is None else format_millipoints(group["milli"])


async def owner_usage_today(session: AsyncSession) -> dict[str, Any]:
    """School-blind today rollup for the owner gateway page. No membership ids."""
    start, end = shanghai_day_bounds_utc()
    today = _beijing_day(start)
    q = _usage_with_run_status().where(
        UsageEventRow.created_at >= start, UsageEventRow.created_at < end
    )
    rows = list((await session.execute(q)).all())
    groups = _rollup(rows, lambda row: row.kind)
    kinds = [
        {
            "kind": kind,
            "event_count": g["event_count"],
            "total_tokens": g["total_tokens"],
            "unknown_count": g["unknown_count"],
            "points": _rollup_points(g),
        }
        for kind, g in sorted(groups.items())
    ]
    entries = [
        {
            "entry": entry,
            "event_count": g["event_count"],
            "calls": g["calls"],
            "total_tokens": g["total_tokens"],
            "points": _rollup_points(g),
        }
        for entry, g in sorted(_rollup(rows, _row_entry).items())
    ]
    return {
        "ok": True,
        "billing": False,
        "source": "pico_usage_events",
        "day": today,
        "kinds": kinds,
        "entries": entries,
        "note": "老师用量。管道成本在 New API。钱在 edu-core。",
    }


async def list_usage_events(
    session: AsyncSession,
    principal: Principal,
    *,
    kind: str | None = None,
    day: str | None = None,
    membership_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[tuple[UsageEventRow, str | None]]:
    school, member = _tenant_filter(principal, membership_id)
    # School-billed rows are this teacher's too, tagged bill_to (edu-core#4350).
    q = _usage_with_run_status().where(
        UsageEventRow.school_id == school,
        UsageEventRow.membership_id == member,
    )
    if kind:
        kind_n = kind.strip().lower()
        if kind_n not in USAGE_KINDS:
            from fastapi import HTTPException, status

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "usage.bad_kind", "message": f"kind must be one of {sorted(USAGE_KINDS)}"},
            )
        q = q.where(UsageEventRow.kind == kind_n)
    if day:
        start, end = _day_bounds(day)
        q = q.where(UsageEventRow.created_at >= start, UsageEventRow.created_at < end)
    if status:
        status_n = status.strip().lower()
        if status_n not in USAGE_STATUSES:
            from fastapi import HTTPException
            from fastapi import status as http_status

            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail={"code": "usage.bad_status", "message": f"status must be one of {sorted(USAGE_STATUSES)}"},
            )
        col = func.json_extract(UsageEventRow.extra_json, "$.status")
        # llm rows that did not succeed carry extra.status since #5295; no status = succeeded.
        q = q.where(or_(col.is_(None), col == "succeeded") if status_n == "succeeded" else col == status_n)
    cap = max(1, min(int(limit or 50), 200))
    off = max(0, int(offset or 0))
    q = q.order_by(UsageEventRow.created_at.desc()).offset(off).limit(cap)
    result = await session.execute(q)
    return list(result.all())


@dataclass(frozen=True)
class UsagePage:
    rows: list[tuple[UsageEventRow, str | None]]
    total: int
    options: dict[str, list[str]]
    order: tuple[str, str] | None
    number: int
    previous_id: str | None
    next_id: str | None


async def list_usage_page(
    session: AsyncSession,
    principal: Principal,
    *,
    filters: dict[str, list[str]],
    sort: str | None = None,
    direction: str | None = None,
    page: int = 1,
    before_id: str | None = None,
    after_id: str | None = None,
) -> UsagePage:
    """Page the current account's details and query its unfiltered facet values."""
    school, member = _tenant_filter(principal, None)
    tenant = (UsageEventRow.school_id == school, UsageEventRow.membership_id == member)
    raw_payer = func.json_extract(UsageEventRow.extra_json, "$.bill_to")
    columns = {
        "kind": UsageEventRow.kind,
        # Match the teacher view: missing payer tags on old rows belong to the member.
        "bill_to": case((raw_payer.in_(("school", "personal")), raw_payer), else_="member"),
        "model": func.coalesce(UsageEventRow.model, ""),
    }
    predicates = [
        column.in_(filters[key]) for key, column in columns.items() if filters.get(key)
    ]
    count = select(func.count()).select_from(UsageEventRow).where(*tenant, *predicates)
    sort_columns = {"created_at": UsageEventRow.created_at, "kind": UsageEventRow.kind}
    if sort in sort_columns and direction in ("asc", "desc"):
        order = (sort, direction)
    else:
        order = None
    column = sort_columns[order[0]] if order else UsageEventRow.created_at
    ascending = order is not None and order[1] == "asc"
    tie = UsageEventRow.id
    key = tuple_(column, tie)
    # Page one starts at the top, including links that still carry a backwards cursor.
    backwards = bool(before_id) and page > 1
    forwards = bool(after_id) and not before_id
    fetching_ascending = ascending != backwards
    ordering = (column.asc(), tie.asc()) if fetching_ascending else (column.desc(), tie.desc())
    details = _usage_with_run_status().where(*tenant, *predicates).order_by(*ordering)
    # A savepoint starts a physical SQLite read transaction even in legacy driver mode.
    async with session.begin_nested():
        options = {
            key: list(await session.scalars(
                select(value).where(*tenant).distinct().order_by(value)
            ))
            for key, value in columns.items()
        }
        total = (await session.execute(count)).scalar_one()
        last_page = max(1, (total + USAGE_PAGE_SIZE - 1) // USAGE_PAGE_SIZE)
        number = min(page, last_page)
        query = details.offset((number - 1) * USAGE_PAGE_SIZE)
        if boundary_id := before_id or after_id:
            boundary = (await session.execute(
                select(column, tie).where(*tenant, tie == boundary_id)
            )).one_or_none()
            if boundary is None:
                from fastapi import HTTPException

                raise HTTPException(
                    status_code=400,
                    detail={"code": "usage.bad_cursor", "message": "invalid usage page cursor"},
                )
            if backwards or forwards:
                cursor = tuple_(*boundary)
                query = details.where(key > cursor if fetching_ascending else key < cursor)
        window = list((await session.execute(query.limit(USAGE_PAGE_SIZE + 1))).all())
        if forwards and not window and total:
            number = last_page
            query = details.offset((number - 1) * USAGE_PAGE_SIZE).limit(USAGE_PAGE_SIZE)
            window = list((await session.execute(query)).all())
        more = len(window) > USAGE_PAGE_SIZE
        rows = window[:USAGE_PAGE_SIZE]
        has_next = more
        if backwards and rows:
            rows.reverse()
            last, _ = rows[-1]
            last_key = tuple_(getattr(last, column.key), last.id)
            after_last = key > last_key if ascending else key < last_key
            has_next = await session.scalar(
                details.with_only_columns(tie).where(after_last).limit(1)
            ) is not None
    previous_id = rows[0][0].id if rows and number > 1 and (not backwards or more) else None
    next_id = rows[-1][0].id if rows and has_next else None
    return UsagePage(rows, total, options, order, number, previous_id, next_id)


async def list_usage_events_for_run(
    session: AsyncSession,
    principal: Principal,
    run_id: str,
) -> list[UsageEventRow]:
    school, member = _tenant_filter(principal, None)
    # A run has a handful of rows, a teacher's history tens of thousands. With the tenant in
    # the WHERE, SQLite walks the history (pico#2030: 11 s cold), so check the tenant here.
    q = (
        select(UsageEventRow)
        .where(UsageEventRow.run_id == run_id)
        .order_by(UsageEventRow.created_at.asc())
    )
    rows = (await session.execute(q)).scalars()
    return [r for r in rows if r.school_id == school and r.membership_id == member]


def _points_view_from_rows(run_id: str, rows: list[UsageEventRow]) -> dict[str, Any]:
    from app.points_meter import format_millipoints, milli_from_row

    known = 0
    saw_known = False
    for row in rows:
        milli = milli_from_row(**_row_meter_kwargs(row))
        if milli is None:
            continue
        saw_known = True
        known += milli
    if saw_known:
        return {
            "phase": "settled",
            "points": format_millipoints(known),
            "wallet": False,
            "run_id": run_id,
        }
    return {
        "phase": "pending",
        "points": None,
        "wallet": False,
        "run_id": run_id,
    }


async def _backfill_run_tokens(
    session: AsyncSession,
    principal: Principal,
    run_id: str,
    run: Any,
    rows: list[UsageEventRow],
) -> list[UsageEventRow]:
    """If events missed tokens, copy native usage from the run blob into the ledger."""
    try:
        blob = json.loads(getattr(run, "token_usage_json", None) or "{}")
    except json.JSONDecodeError:
        blob = None
    fields = extract_token_fields(blob if isinstance(blob, dict) else None)
    if fields.tokens_unknown:
        return rows
    llm_row = next((row for row in rows if (row.kind or "") == "llm"), None)
    if llm_row is None:
        found = (
            await session.execute(
                select(UsageEventRow).where(UsageEventRow.idempotency_key == f"llm:{run_id}")
            )
        ).scalar_one_or_none()
        if found is not None:
            llm_row = found
    current = _row_extra(llm_row) if llm_row is not None else {}
    failure_bits = _missing_failure_fields(current, await _failure_extra_for_run(session, run_id, run))
    if llm_row is not None and not llm_row.tokens_unknown and llm_row.run_id == run_id:
        if failure_bits:
            llm_row.extra_json = json.dumps({**current, **failure_bits}, ensure_ascii=False)
            await session.commit()
            return await list_usage_events_for_run(session, principal, run_id)
        return rows
    # Price the run's real backend with its cache split, not a GPT default (#1173).
    billed = billed_model_id(getattr(run, "model", None), await _backend_model_from_events(session, run_id))
    bits = {**usage_extra_bits(blob if isinstance(blob, dict) else None), **failure_bits}
    if llm_row is not None:
        llm_row.tokens_unknown = 0
        llm_row.estimated = 0
        llm_row.prompt_tokens = fields.prompt_tokens
        llm_row.completion_tokens = fields.completion_tokens
        llm_row.total_tokens = fields.total_tokens
        llm_row.run_id = run_id
        llm_row.model = llm_row.model or billed
        if bits:
            llm_row.extra_json = json.dumps({**current, **bits}, ensure_ascii=False)
        await session.commit()
        return await list_usage_events_for_run(session, principal, run_id)
    await record_usage_event(
        school_id=principal.school_id,
        membership_id=principal.membership_id,
        kind="llm",
        model=billed,
        extra=bits or None,
        prompt_tokens=fields.prompt_tokens,
        completion_tokens=fields.completion_tokens,
        total_tokens=fields.total_tokens,
        tokens_unknown=False,
        estimated=False,
        task_id=getattr(run, "task_id", None),
        run_id=run_id,
        source="settle-backfill",
        idempotency_key=f"llm:{run_id}",
    )
    return await list_usage_events_for_run(session, principal, run_id)


async def _failure_extra_for_run(
    session: AsyncSession, run_id: str, run: Any
) -> dict[str, Any]:
    """Carry terminal failure metadata when points backfills before the emitter."""
    if (getattr(run, "status", "") or "").strip() != "failed":
        return {}
    extra: dict[str, Any] = {"status": "failed"}
    error = str(getattr(run, "error", "") or "").strip()
    if error:
        extra["error"] = error[:200]
    from app.db import EventRow

    result = await session.execute(
        select(EventRow.payload_json)
        .where(EventRow.run_id == run_id, EventRow.type == "run.status")
        .order_by(EventRow.seq.desc())
        .limit(1)
    )
    raw = result.scalar_one_or_none()
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}
    if isinstance(payload, dict):
        code = payload.get("code") or payload.get("error_code")
        if not code and payload.get("runtime") == "fail-closed":
            code = payload.get("reason")
        if code:
            extra["error_code"] = str(code)
        http_status = payload.get("http_status")
        if isinstance(http_status, int):
            extra["http_status"] = http_status
    return extra


_ACTIVE_RUN = frozenset({"queued", "preparing", "running"})
# A finished run writes its llm row just after the terminal status (#1171).
_LLM_ROW_GRACE = timedelta(seconds=60)


async def _spent_usage_so_far(session: AsyncSession, run_id: str) -> dict[str, Any] | None:
    """Sum the last running total from each owner segment (#1171, #1582)."""
    from app.db import EventRow
    from app.run_resume import REASON as RESTART_REASON

    result = await session.execute(
        select(EventRow.type, EventRow.payload_json)
        .where(
            EventRow.run_id == run_id,
            EventRow.type.in_(("agent.step", "run.resume")),
        )
        .order_by(EventRow.seq.asc())
    )
    total: dict[str, Any] | None = None
    segment: dict[str, Any] | None = None
    for event_type, raw in result.all():
        if event_type == "run.resume":
            try:
                payload = json.loads(raw) if raw else {}
            except (json.JSONDecodeError, AttributeError):
                payload = {}
            if isinstance(payload, dict) and payload.get("reason") == RESTART_REASON:
                total = add_usage(total, segment)
                segment = None
            continue
        try:
            usage = json.loads(raw).get("usage") if raw else None
        except (json.JSONDecodeError, AttributeError):
            usage = None
        if isinstance(usage, dict):
            segment = usage
    result = add_usage(total, segment)
    if result:
        result.pop("input_tokens", None)
        result.pop("output_tokens", None)
    return result


def sum_non_llm_millipoints(rows: list[UsageEventRow]) -> tuple[int, bool]:
    """Sum metered millipoints for non-llm rows using the shared rate card."""
    from app.points_meter import milli_from_row

    milli = 0
    saw = False
    for row in rows:
        if (row.kind or "").strip().lower() == "llm":
            continue
        one = milli_from_row(**_row_meter_kwargs(row))
        if one is not None:
            milli += one
            saw = True
    return milli, saw


async def run_tool_millipoints(principal: Principal, run_id: str) -> int | None:
    """Metered non-llm millipoints recorded so far for one tenant-scoped run."""
    rid = (run_id or "").strip()
    if not rid:
        return None
    school = str(getattr(principal, "school_id", "") or "").strip()
    member = str(getattr(principal, "membership_id", "") or "").strip()
    if not school or not member:
        return None
    from app.db import session_factory

    factory = session_factory()
    async with factory() as session:
        rows = await list_usage_events_for_run(session, principal, rid)
    milli, saw = sum_non_llm_millipoints(rows)
    return milli if saw else None


async def _live_points_view(
    session: AsyncSession, run: Any, rows: list[UsageEventRow]
) -> dict[str, Any]:
    """积分 while the run goes: model spend so far + tool rows already metered."""
    from app.points_meter import format_millipoints, milli_from_row

    milli, saw = sum_non_llm_millipoints(rows)
    usage = await _spent_usage_so_far(session, run.id)
    fields = extract_token_fields(usage)
    if not fields.tokens_unknown:
        billed = billed_model_id(run.model, await _backend_model_from_events(session, run.id))
        one = milli_from_row(
            tokens_unknown=False,
            total_tokens=fields.total_tokens,
            prompt_tokens=fields.prompt_tokens,
            completion_tokens=fields.completion_tokens,
            extra=usage_extra_bits(usage),
            kind="llm",
            model=billed,
        )
        if one is not None:
            milli += one
            saw = True
    return {
        "phase": "live",
        "points": format_millipoints(milli) if saw else None,
        "wallet": False,
        "run_id": run.id,
    }


async def settle_points_for_run(
    session: AsyncSession,
    principal: Principal,
    run_id: str,
) -> dict[str, Any] | None:
    """Same number edu should debit. No wallet. Unknown ≠ 0."""
    from app.run_service import get_run_for_principal

    run = await get_run_for_principal(session, run_id, principal)
    if run is None:
        return None
    rows = await list_usage_events_for_run(session, principal, run_id)
    if run.status == "failed":
        # The deep runner uses this view: same zero as edu export, even when
        # tool usage was written before the failure. Keep native token backfill.
        await _backfill_run_tokens(session, principal, run_id, run, rows)
        return {"phase": "settled", "points": "0.000", "wallet": False, "run_id": run_id}
    has_llm = any((row.kind or "") == "llm" for row in rows)
    if not has_llm and (run.status or "") in _ACTIVE_RUN:
        return await _live_points_view(session, run, rows)
    if not has_llm:
        rows = await _backfill_run_tokens(session, principal, run_id, run, rows)
    if not any((row.kind or "") == "llm" for row in rows) and _recently_finished(run):
        # A search row alone is not this run's 实际 yet.
        return {"phase": "pending", "points": None, "wallet": False, "run_id": run_id}
    view = _points_view_from_rows(run_id, rows)
    if view["phase"] == "settled":
        return view
    rows = await _backfill_run_tokens(session, principal, run_id, run, rows)
    return _points_view_from_rows(run_id, rows)


def _recently_finished(run: Any) -> bool:
    ended = getattr(run, "ended_at", None) or getattr(run, "created_at", None)
    if not isinstance(ended, datetime):
        return False
    now = datetime.now(UTC).replace(tzinfo=None)
    return now - ended.replace(tzinfo=None) < _LLM_ROW_GRACE


async def settle_points_for_conversation(
    session: AsyncSession,
    principal: Principal,
    conversation_id: str,
) -> list[dict[str, Any]]:
    """Oldest-first settled/pending views for this conversation's runs."""
    from app.run_service import list_runs_for_task, list_tasks

    cid = (conversation_id or "").strip()
    if not cid or cid.lower() in {"new", "search"}:
        return []
    tasks = await list_tasks(session, principal, conversation_id=cid)
    runs: list[Any] = []
    for task in tasks:
        runs.extend(await list_runs_for_task(session, task.id))
    runs.sort(key=lambda row: (getattr(row, "created_at", None) is None, getattr(row, "created_at", None)))
    out: list[dict[str, Any]] = []
    for run in runs:
        view = await settle_points_for_run(session, principal, run.id)
        if view is None:
            continue
        out.append(view)
    return out


async def get_usage_event_for_principal(
    session: AsyncSession,
    event_id: str,
    principal: Principal,
) -> tuple[UsageEventRow, str | None] | None:
    q = _usage_with_run_status().where(
        UsageEventRow.id == event_id, UsageEventRow.school_id == principal.school_id
    )
    if "ai:admin" not in principal.scopes:
        q = q.where(UsageEventRow.membership_id == principal.membership_id)
    return (await session.execute(q)).one_or_none()


async def summarize_usage(
    session: AsyncSession,
    principal: Principal,
    *,
    kind: str | None = None,
    day: str | None = None,
    membership_id: str | None = None,
) -> dict[str, Any]:
    school, member = _tenant_filter(principal, membership_id)
    # Every row of this teacher, split by who pays; the allowance alone stays
    # member-only (used_millipoints_today). Days are Beijing days (edu-core#4350).
    q = _usage_with_run_status().where(
        UsageEventRow.school_id == school,
        UsageEventRow.membership_id == member,
    )
    if kind:
        kind_n = kind.strip().lower()
        if kind_n in USAGE_KINDS:
            q = q.where(UsageEventRow.kind == kind_n)
    if day:
        start, end = _day_bounds(day)
        q = q.where(UsageEventRow.created_at >= start, UsageEventRow.created_at < end)
    rows = list((await session.execute(q)).all())
    groups = _rollup(
        rows, lambda row: (_beijing_day(row.created_at), row.kind, _row_bill_to(row))
    )
    days = [
        {
            "day": day_key,
            "kind": kind_key,
            "bill_to": bill_key,
            "event_count": g["event_count"],
            "calls": g["calls"],
            "points": _rollup_points(g),
        }
        for (day_key, kind_key, bill_key), g in sorted(groups.items())
    ]
    days.sort(key=lambda row: row["day"], reverse=True)
    return {
        "billing": False,
        "schema": USAGE_EXPORT_SCHEMA,
        "school_id": school,
        "membership_id": member,
        "days": days,
    }


async def school_month_usage(
    session: AsyncSession, principal: Principal, *, month: str
) -> dict[str, Any]:
    """Admin read: the school's Beijing month per account × payer × kind, with tokens
    (known rows only) and upstream calls — the numbers New API logs (edu-core#4350)."""
    if "ai:admin" not in principal.scopes:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "usage.forbidden", "message": "admin only"},
        )
    start, end = _month_bounds(month)
    extra = UsageEventRow.extra_json
    bill = func.coalesce(func.json_extract(extra, "$.bill_to"), "member")
    # Same count as _row_calls: chat runs their answered calls, other rows max(1, calls).
    own = func.json_extract(extra, "$.calls")
    calls = case(
        (
            and_(func.json_type(extra, "$.calls") == "integer", own >= 0),
            case((UsageEventRow.kind == "llm", own), else_=func.max(own, 1)),
        ),
        else_=1,
    )
    q = (
        select(
            UsageEventRow.membership_id,
            bill,
            UsageEventRow.kind,
            func.count(),
            func.sum(calls),
            func.sum(UsageEventRow.prompt_tokens),
            func.sum(UsageEventRow.completion_tokens),
            func.sum(UsageEventRow.total_tokens),
            func.sum(case((UsageEventRow.tokens_unknown, 1), else_=0)),
        )
        .where(
            UsageEventRow.school_id == principal.school_id,
            UsageEventRow.created_at >= start,
            UsageEventRow.created_at < end,
        )
        .group_by(UsageEventRow.membership_id, bill, UsageEventRow.kind)
        .order_by(UsageEventRow.membership_id, bill, UsageEventRow.kind)
    )
    rows = [
        {
            "membership_id": mid,
            "bill_to": bt,
            "kind": kind,
            "event_count": int(n or 0),
            "calls": int(c or 0),
            "prompt_tokens": int(p or 0),
            "completion_tokens": int(o or 0),
            "total_tokens": int(t or 0),
            "unknown_count": int(u or 0),
        }
        for mid, bt, kind, n, c, p, o, t, u in (await session.execute(q)).all()
    ]
    # edu-core#5288: the same month by AI place (workbench / sidebar / brain / exam).
    entry = func.coalesce(func.json_extract(extra, "$.entry"), "unknown")
    eq = (
        select(entry, func.count(), func.sum(calls), func.sum(UsageEventRow.total_tokens))
        .where(
            UsageEventRow.school_id == principal.school_id,
            UsageEventRow.created_at >= start,
            UsageEventRow.created_at < end,
        )
        .group_by(entry)
        .order_by(entry)
    )
    entries = [
        {"entry": e, "event_count": int(n or 0), "calls": int(c or 0), "total_tokens": int(t or 0)}
        for e, n, c, t in (await session.execute(eq)).all()
    ]
    return {
        "billing": False,
        "schema": USAGE_EXPORT_SCHEMA,
        "school_id": principal.school_id,
        "month": month.strip(),
        "tz": "Asia/Shanghai",
        "rows": rows,
        "entries": entries,
    }


def _parse_since(since: str | None) -> datetime | None:
    raw = (since or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone(UTC).replace(tzinfo=None)
        return dt
    except ValueError as exc:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "usage.bad_since", "message": "since must be ISO-8601"},
        ) from exc


def _usage_ids_released_since(floor: datetime):
    """Candidate ids for release_at >= floor, read from the two time indexes.

    release_at spans two tables, so filtering on it alone walks every usage row
    and its run (prompts included) on each poll.
    """
    def usage_of(*run_conditions):
        runs = select(RunRow.id).where(*run_conditions)
        return select(UsageEventRow.id).where(UsageEventRow.run_id.in_(runs))

    return union(
        select(UsageEventRow.id).where(UsageEventRow.created_at >= floor),
        # Literal statuses: SQLite matches the partial index ix_runs_terminal_done_at by text.
        usage_of(
            text("runs.status IN ('succeeded','failed','cancelled')"),
            func.coalesce(RunRow.ended_at, RunRow.created_at) >= floor,
        ),
        usage_of(RunRow.status == "paused", RunRow.ended_at >= floor),
    )


async def export_usage_events(
    session: AsyncSession,
    *,
    school_id: str | None = None,
    kind: str | None = None,
    since: str | None = None,
    after_id: str | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """Export released events for edu-core; RunRow is the outcome/time source."""
    cap = max(1, min(int(limit or 200), 1000))
    release_at = case(
        (RunRow.ended_at > UsageEventRow.created_at, RunRow.ended_at),
        else_=UsageEventRow.created_at,
    )
    q = (
        _usage_with_run_status().add_columns(release_at)
        .where(or_(
            UsageEventRow.run_id.is_(None),
            RunRow.status.in_(("succeeded", "failed", "cancelled", "paused")),
        ))
    )
    school = (school_id or "").strip()
    if school:
        q = q.where(UsageEventRow.school_id == school)
    if kind:
        kind_n = kind.strip().lower()
        if kind_n not in USAGE_KINDS:
            from fastapi import HTTPException, status

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "usage.bad_kind", "message": f"kind must be one of {sorted(USAGE_KINDS)}"},
            )
        q = q.where(UsageEventRow.kind == kind_n)
    since_dt = _parse_since(since)
    floor = since_dt
    if since_dt is not None:
        q = q.where(release_at >= since_dt)
    after = (after_id or "").strip()
    if after:
        anchor = (await session.execute(
            select(release_at, UsageEventRow.created_at)
            .outerjoin(RunRow, UsageEventRow.run_id == RunRow.id)
            .where(UsageEventRow.id == after)
        )).one_or_none()
        if anchor is not None:
            released, created = anchor
            # Preserve the saved boundary even when a paused anchor resumes
            # and moves forward again. Replayed events retain their ids.
            anchor_at = min(since_dt, released) if since_dt is not None else created
            q = q.where(tuple_(release_at, UsageEventRow.id) > tuple_(anchor_at, after))
            if floor is None:
                floor = created
    if floor is not None:
        q = q.where(UsageEventRow.id.in_(_usage_ids_released_since(floor)))
    q = q.order_by(release_at.asc(), UsageEventRow.id.asc()).limit(cap + 1)
    rows = list((await session.execute(q)).all())
    has_more = len(rows) > cap
    page = rows[:cap]
    next_cursor = None
    if has_more and page:
        last, _, released = page[-1]
        next_cursor = {"after_id": last.id, "since": released.isoformat()}
    events = [usage_event_dict(row, run_status) for row, run_status, _ in page]
    return {
        "schema": USAGE_EXPORT_SCHEMA,
        "billing": False,
        "count": len(page),
        "events": events,
        "next": next_cursor,
    }
