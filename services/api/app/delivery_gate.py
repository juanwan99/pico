"""Shared fail-closed delivery gate.

Single source of truth for ``delivery.summary`` observability and the
fail-closed checks so that retry / REST / automation runs (``_execute_run``)
cannot bypass the #375 fail-closed semantics that interactive submissions get
via ``_finalize_run``.

Used by:
- ``services/api/app/openai_compat.py`` -> ``_finalize_run`` (interactive chat)
- ``services/api/app/run_service.py``   -> ``_execute_run``  (retry / /v1/tasks / automation)

T-HARNESS-SLIM: no prompt-word supervisor. Gates compare explicit filenames
and assistant claims with actual files, and reject empty Office zips.
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any

from pico_orchestrator.delivery_policy import (
    count_user_artifacts,
    is_bookkeeping_title,
    looks_like_clarification,
    looks_like_delivery_claim,
    looks_like_redelivery_claim,
    named_outputs,
)
from pico_orchestrator.document_generators import office_shell_reason

# pico#1334: a turn that was given no tools cannot land a file, so 「…已生成」
# in its text is not a file claim. edu servers ask for 细则 / 判分 / JSON text
# with no tools; 19 of 21 live deliverable_missing_artifact (10-03～10-17) were
# those calls failed by mistake. None = not marked (judge the claim as before).
_turn_writers_visible: ContextVar[bool | None] = ContextVar(
    "pico_turn_writers_visible", default=None
)


def mark_turn_writers(visible: bool) -> None:
    """Entry points call this once per turn: could the model write a file?"""
    _turn_writers_visible.set(bool(visible))


def turn_writers(visible_tools: Any, *, membership_id: str | None) -> bool:
    """Can this Pi turn land a file (pico#1334 ②, by writer tools, not any tool)?

    No tools at all (edu 细则 / 判分 / JSON calls) → no. A box turn has Pi's own
    write / bash; otherwise one of the visible tools must write a file — a
    search-only turn that says 「已生成」 makes no file claim.
    """
    names = {str(n) for n in (visible_tools or ())}
    if not names:
        return False
    from pico_orchestrator.true_pi.runner import runner_enabled
    from pico_orchestrator.workbench_progress import WRITE_TOOLS

    return bool(names & WRITE_TOOLS) or (bool(membership_id) and runner_enabled(membership_id))


def turn_can_write() -> bool:
    return _turn_writers_visible.get() is not False


async def _prior_user_artifact_count(session: Any, run: Any) -> int:
    """User files already on this chat (other runs/tasks), not this run."""
    from sqlalchemy import select as sql_select

    from app.db import ArtifactRow, TaskRow

    task = await session.get(TaskRow, run.task_id)
    if task is None:
        return 0
    cid = str(getattr(task, "conversation_id", "") or "").strip()
    stmt = (
        sql_select(ArtifactRow.kind, ArtifactRow.title, ArtifactRow.byte_size)
        .join(TaskRow, ArtifactRow.task_id == TaskRow.id)
        .where(
            ArtifactRow.run_id != run.id,
            TaskRow.school_id == task.school_id,
            TaskRow.membership_id == task.membership_id,
        )
    )
    if cid:
        stmt = stmt.where(TaskRow.conversation_id == cid)
    else:
        stmt = stmt.where(ArtifactRow.task_id == task.id)
    rows = list((await session.execute(stmt)).all())
    return count_user_artifacts(list(rows))


async def _named_input_titles(session: Any, run: Any) -> set[str]:
    """Actual prior chat artifacts and uploads visible to this teacher."""
    from sqlalchemy import and_, or_, select

    from app.db import UPLOAD_TASK_PREFIX, ArtifactRow, TaskRow

    task = await session.get(TaskRow, run.task_id)
    if task is None:
        return set()
    stmt = select(ArtifactRow.title).join(TaskRow, ArtifactRow.task_id == TaskRow.id).where(
        TaskRow.school_id == task.school_id,
        TaskRow.membership_id == task.membership_id,
        or_(ArtifactRow.run_id != run.id, ArtifactRow.run_id.is_(None)),
        ArtifactRow.kind.notin_(("plan", "edu_excerpt", "kb_text")),
    )
    if task.conversation_id:
        stmt = stmt.where(or_(
            TaskRow.conversation_id == task.conversation_id,
            and_(TaskRow.conversation_id.is_(None), or_(
                ArtifactRow.origin == "upload",
                and_(ArtifactRow.origin == "", TaskRow.title.startswith(UPLOAD_TASK_PREFIX)),
            )),
        ))
    else:
        stmt = stmt.where(TaskRow.id == task.id)
    return {str(title) for title in (await session.execute(stmt)).scalars() if title}


def _office_shell_failure(art_list: list[tuple[Any, ...]]) -> str | None:
    """If every docx or every pptx on this run is an empty shell, fail closed."""
    from app.artifact_store import decode_artifact_payload

    by_ext: dict[str, list[str | None]] = {".docx": [], ".pptx": []}
    for kind, title, _byte_size, inline, encoding in art_list:
        title_s = str(title or "")
        if is_bookkeeping_title(title_s):
            continue
        kind_s = str(kind or "").lower()
        lower = title_s.lower()
        ext = ""
        if kind_s == "docx" or lower.endswith(".docx"):
            ext = ".docx"
        elif kind_s == "pptx" or lower.endswith(".pptx"):
            ext = ".pptx"
        else:
            continue
        try:
            raw = decode_artifact_payload(inline, encoding)
        except Exception:  # noqa: BLE001 — treat corrupt as a shell
            by_ext[ext].append("交件损坏，打不开。")
            continue
        by_ext[ext].append(office_shell_reason(raw, ext))
    for ext, reasons in by_ext.items():
        if reasons and all(reasons):
            return next(r for r in reasons if r)
    return None


async def apply_delivery_gate(
    session: Any,
    run: Any,
    *,
    final_text: str | None,
    user_prompt: str | None,
) -> None:
    """Emit ``delivery.summary`` and fail-closed when a file claim is unmet.

    Mutates ``run.status`` / ``run.error`` in place and writes events via
    ``append_event(..., commit=False)``; the caller is responsible for commit.
    """
    from sqlalchemy import select

    from app.db import ArtifactRow, EventRow, append_event

    run_id = run.id

    art_rows = await session.execute(
        select(
            ArtifactRow.kind,
            ArtifactRow.title,
            ArtifactRow.byte_size,
            ArtifactRow.inline,
            ArtifactRow.content_encoding,
        ).where(ArtifactRow.run_id == run_id)
    )
    art_list = list(art_rows.all())
    titles: list[str] = []
    seen_titles: set[str] = set()
    for _kind, title, _bs, _inline, _enc in art_list:
        if not title or is_bookkeeping_title(str(title)):
            continue
        key = str(title).strip().lower()
        if key not in seen_titles:
            seen_titles.add(key)
            titles.append(str(title))
    user_art_count = count_user_artifacts(
        [(kind, title, byte_size) for kind, title, byte_size, _inline, _enc in art_list]
    )
    prior_artifact_count = await _prior_user_artifact_count(session, run)
    existing_files: set[str] = set()
    if named_outputs(user_prompt or ""):
        existing_files.update(await _named_input_titles(session, run))
        # Runtime captures workspace files before Pi runs; the stopped box no longer
        # tells us which files existed before this turn. Ledger titles stay the source
        # for prior artifacts and uploads.
        for payload in (await session.execute(
            select(EventRow.payload_json).where(
                EventRow.run_id == run_id, EventRow.type == "run.model"
            )
        )).scalars():
            existing_files.update(json.loads(payload).get("workspace_files_before") or [])
    required_outputs = named_outputs(user_prompt or "", existing_files)
    missing = sorted(set(required_outputs) - set(titles))

    status = run.status
    if status in ("succeeded", "failed", "cancelled"):
        await append_event(
            session,
            run_id,
            "delivery.summary",
            {
                "status": status,
                "artifact_count": user_art_count,
                "min_required": len(required_outputs),
                "titles": titles[:40],
                "multi_deliverable": False,
                "pipeline": False,
                "revision": False,
                "runnable_html": False,
                "implicit_package": False,
                "structure_item_count": 0,
                "prior_artifact_count": prior_artifact_count,
                "writers_visible": _turn_writers_visible.get(),
                "ok": status == "succeeded" and not missing,
                "human_titles": titles[:40],
                "note": (
                    "Prefer run.status + delivery.summary + artifact list over "
                    "client stream timeout alone. "
                    "Scripts: scripts/wait_delivery_summary.py. "
                    "Human lens: open files in app/browser; L0≠人类可用. "
                    "min_required counts explicit filenames absent from existing inputs."
                ),
            },
            commit=False,
        )

    # Fail-closed only when the assistant claimed a file landed and none did
    # on this conversation. Restating files from an earlier turn on the same
    # chat is not fake-green (结果区 would otherwise go empty + 假红); saying
    # they were made again this turn is (#1167). A turn with no tools makes no
    # file claim at all (#1334).
    empty_turn = (
        turn_can_write()
        and status == "succeeded"
        and user_art_count == 0
        and not looks_like_clarification(final_text or "")
    )
    if status == "succeeded" and missing:
        run.status = "failed"
        run.error = f"老师点名要交的 {'、'.join(missing)} 这一轮没有。"
    elif empty_turn and prior_artifact_count == 0 and looks_like_delivery_claim(final_text or ""):
        run.status = "failed"
        run.error = (
            "本轮声称已交文件，但没有可下载的真文件。"
            "请用工具落盘后再交；纯聊天复述不能当作文件交付。"
        )
    elif empty_turn and looks_like_redelivery_claim(final_text or ""):
        run.status = "failed"
        run.error = (
            "本轮说已重新交付文件，但这一轮没有新文件落盘，结果区里还是上一版。"
            "可以让 Pico 重做这一轮。"
        )
    if run.status == "failed" and status == "succeeded":
        await append_event(
            session,
            run_id,
            "run.status",
            {
                "status": "failed",
                "reason": "deliverable_missing_artifact",
                "user_message": run.error,
                "runtime": "fail-closed",
            },
            commit=False,
        )

    # Word/PPT must open with real body (not a three-line XML zip).
    if run.status == "succeeded" and not looks_like_clarification(final_text or ""):
        shell_reason = _office_shell_failure(art_list)
        if shell_reason:
            run.status = "failed"
            run.error = shell_reason
            await append_event(
                session,
                run_id,
                "run.status",
                {
                    "status": "failed",
                    "reason": "office_body_too_thin",
                    "user_message": run.error,
                    "runtime": "fail-closed",
                },
                commit=False,
            )
