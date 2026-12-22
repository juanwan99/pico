"""Save this conversation's files into a school field the teacher named (edu-core#11553).

Always new drafts, as the teacher: edu decides who may write where. The field stays with the
conversation: files of later turns land there by themselves (app.edu_auto_land).
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from pico_orchestrator.edu_agent_tools import _edu_root, edu_request
from pico_orchestrator.gateway import ArtifactStore, Principal, ToolError, ToolSpec
from pico_orchestrator.sandbox_s1 import current_run_id
from pico_orchestrator.sandbox_upload_files import resolve_upload_filenames

SAVE_TO_FIELD = "edu_save_to_field"
MEMBERSHIP_FIELDS = "/v1/pico/membership/fields"
MAX_FILES = 20
SAVE_TO_FIELD_DESCRIPTION = (
    "Save files of this conversation into a school field (场) the teacher named, as drafts there. "
    "Only when the teacher asks to put files into a field. Every save adds a new draft: nothing is "
    "published and files already there stay as they are (a taken name gets a number). The result lists the files saved "
    "(with links) and the ones not saved with the reason: tell the teacher exactly that. "
    "When the name matches several fields or none, the error lists them: ask which one, never pick. "
    "Later turns of this conversation then save their files to that field by themselves. "
    "Args: field (the name as the teacher said it or an id), filenames (names with extension; up to 20)."
)


def match_field(fields: list[dict[str, Any]], said: str) -> dict[str, Any]:
    """The one field this name means: its id, its full name, else the only name containing it."""
    hits = [f for f in fields if said in (f.get("id"), f.get("name"))]
    hits = hits or [f for f in fields if said in str(f.get("name") or "")]
    if len(hits) == 1:
        return hits[0]
    listed = "、".join(f"{f.get('name')}（{f.get('id')}）" for f in hits or fields) or "一个都没有"
    if hits:
        told = f"「{said}」对上 {len(hits)} 个场：{listed}。问清存到哪个再存，别替人挑。"
        raise ToolError("field.ambiguous", told)
    told = f"没有叫「{said}」的场。本人的场：{listed}。明显是同一个的，用这里的名字再存；拿不准就问。"
    raise ToolError("field.not_found", told)


async def _files_here(store: ArtifactStore, principal: Principal, run_id: str) -> str:
    from app.edu_school import _BOOKKEEPING, classify_land_kind

    from pico_orchestrator.true_pi import runner

    entry = runner.proxy_entry(run_id)
    names = [str(row.get("title") or "") for row in await store.list(principal, limit=50)]
    if entry is not None and entry.workspace_key is not None:
        in_box = await runner.list_outputs(entry.workspace_key, allow_busy=True)
        names = [*(PurePosixPath(path).name for path in in_box), *names]
    ready = [n for n in dict.fromkeys(names) if n not in _BOOKKEEPING and classify_land_kind(n)]
    return f"这段对话里的文件：{'、'.join(ready[:MAX_FILES])}" if ready else "这段对话里还没有做好的文件"


async def _stored(
    store: ArtifactStore, principal: Principal, run_id: str, name: str
) -> dict[str, Any] | None:
    """One file as the ledger stores it: this run's file or box output first, else the conversation's."""
    _, ids, box, _ = await resolve_upload_filenames(store, principal, run_id, [name])
    if box:
        return {"title": box[0]["name"], "inline": box[0]["b64"], "encoding": "base64"}
    by = {"artifact_id": ids[0], "title": None} if ids else {"artifact_id": None, "title": PurePosixPath(name).name}
    row = await store.read(principal, **by)
    if row is None:
        return None
    return {
        "title": str(row["title"]),
        "inline": row.get("content_base64") or row.get("content"),
        "encoding": row["content_encoding"],
        "artifact_id": row["artifact_id"],
    }


def _link(field_id: str, landed: dict[str, Any]) -> str:
    key = "display_page" if landed.get("kind") == "page" else "material"
    root = _edu_root().removesuffix("/api")
    return f"{root}/app?tab=fields&id={field_id}&mode=work&{key}={landed.get('edu_id')}"


def _make_save_to_field(store: ArtifactStore) -> Any:
    async def save_to_field(principal: Principal, args: dict[str, Any]) -> dict[str, Any]:
        from app.db import RunRow, TaskRow, session_factory
        from app.edu_auto_land import land_and_record
        from app.edu_school import load_named_ids, remember_named_ids

        said = str(args.get("field") or "").strip()
        given = args.get("filenames")
        names = list(dict.fromkeys(str(n).strip() for n in given or [] if str(n).strip()))
        run_id = current_run_id(principal, store)
        if not run_id:
            raise ToolError("artifact.context_invalid", "Run context not found")
        if not said or not names:
            here = await _files_here(store, principal, run_id)
            raise ToolError("tool.invalid_arguments", f"field 写场名，filenames 写要存的文件名。{here}。")
        found = await edu_request(principal, "GET", MEMBERSHIP_FIELDS)
        field = match_field(found.get("fields") or [], said)
        saved: list[dict[str, str]] = []
        late = f"一次最多存 {MAX_FILES} 份，这份没轮到"
        not_saved = [{"file": name, "reason": late} for name in names[MAX_FILES:]]
        async with session_factory()() as session:
            run = await session.get(RunRow, run_id)
            task = await session.get(TaskRow, run.task_id)
            convo = str(task.conversation_id or "").strip()
            for name in names[:MAX_FILES]:
                stored = await _stored(store, principal, run_id, name)
                if stored is None:
                    here = await _files_here(store, principal, run_id)
                    not_saved.append({"file": name, "reason": f"没找到这份；{here}"})
                    continue
                landed = await land_and_record(
                    session, run_id, principal, **stored,
                    field_id=field["id"], conversation_id=convo, task_id=task.id,
                )
                if landed["landed"]:
                    saved.append({"file": landed["saved_as"], "link": _link(field["id"], landed)})
                else:
                    not_saved.append({"file": stored["title"], "reason": landed["error"]})
            if not saved:
                why = "；".join(f"{row['file']}：{row['reason']}" for row in not_saved)
                raise ToolError("edu.not_saved", f"「{field['name']}」一份都没存上。{why}。文件还在「我的文件」。")
            if convo:
                owner = (principal.school_id, principal.membership_id, convo)
                read_ids = await load_named_ids(session, *owner)
                await remember_named_ids(session, *owner, read_ids, field["id"])
        return {
            "field": {"id": field["id"], "name": field["name"]},
            "saved": saved,
            "not_saved": not_saved,
            "note": "存上的都是新草稿，还没发布；场里已有同名的，编号存成另一份，原来那份没动。没存上的还在「我的文件」。",
        }

    return save_to_field


def register_save_to_field(gateway: Any, store: ArtifactStore) -> None:
    gateway.register(
        ToolSpec(
            name=SAVE_TO_FIELD,
            description=SAVE_TO_FIELD_DESCRIPTION,
            handler=_make_save_to_field(store),
            school_scoped=True,
        )
    )
