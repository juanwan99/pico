"""Member-initiated exam import: contracts, privacy gate and the existing usage ledger."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sys
import uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pico_orchestrator.teacher_text import teacher_safe
from pico_orchestrator.usage_parse import usage_extra_bits
from pydantic import BaseModel, Field, field_validator, model_validator

from app.auth import Principal, is_steward_public, payer_for, require_scope
from app.usage_ledger import record_usage_event

for package in ("exam-answer-extract", "exam-super-import"):
    path = str(Path(__file__).resolve().parents[3] / "packages" / package)
    if path not in sys.path:
        sys.path.insert(0, path)
import super_import

logger = logging.getLogger(__name__)
router = APIRouter(tags=["exam-super-import"])
PRIVATE_NUMBER = re.compile(r"(?<!\d)(?:[1-9]\d{16}[\dXx]|(?:\+?86)?1[3-9]\d{9})(?!\d)")


def bad(code: str, message: str, status: int) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})

class PrivateInput(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def privacy_gate(cls, value):
        def _has_private(v):
            if isinstance(v, (dict, list, tuple)):
                return any(map(_has_private, (*v, *v.values()) if isinstance(v, dict) else v))
            if isinstance(v, float) and math.isfinite(v) and v.is_integer():
                v = f"{v:.0f}"
            return type(v) in (str, int) and PRIVATE_NUMBER.search(str(v))
        if _has_private(value):
            raise bad("privacy.rejected", "请先移除身份证号、手机号并脱敏后再提交。", 422)
        return value

class TriageFileIn(BaseModel):
    file_id: str = Field(min_length=1, max_length=80, pattern=r"\S")
    path: str = Field(max_length=300)
    ext: str = Field(max_length=16)
    size_bytes: int = Field(ge=0)
    sheet_names: list[str] | None = Field(default=None, max_length=30)
    header_preview: list[str] | None = Field(default=None, max_length=40)
    text_preview: str | None = None
    page_count: int | None = None

    @field_validator("text_preview")
    @classmethod
    def cap_text(cls, value):
        return value[:600] if value else value

    @field_validator("header_preview")
    @classmethod
    def cap_headers(cls, value):
        return [s[:120] for s in value] if value else value

class TriageIn(PrivateInput):
    archive_name: str | None = Field(default=None, max_length=200)
    known_subjects: list[str] | None = Field(default=None, max_length=40)
    files: list[TriageFileIn] = Field(min_length=1, max_length=200)

class ExcelMapIn(PrivateInput):
    filename: str = Field(max_length=200)
    sheet_name: str | None = Field(default=None, max_length=100)
    known_subjects: list[str] | None = Field(default=None, max_length=40)
    rows: list[Annotated[list[str | int | float | None], Field(max_length=300)]] = Field(
        min_length=1, max_length=20)
    total_rows: int | None = None
    merges: list[dict[str, int]] | None = Field(default=None, max_length=200)


async def dispatch(action: str, body: PrivateInput, principal: Principal) -> dict[str, Any]:
    if not principal.membership_id or is_steward_public(principal):
        raise bad("auth.member_required", "请由学校成员发起导入。", 403)
    payload = body.model_dump()
    if action == "triage":
        ids = [f["file_id"] for f in payload["files"]]
        if len(ids) != len(set(ids)):
            raise bad("import.invalid", "file_id 不能重复。", 400)
    content_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
    spent: dict[str, Any] = {}
    try:
        return await super_import.run(action, payload, spent)
    except super_import.ex.ExtractError as exc:
        status = {"model.unconfigured": 503, "model.failed": 502, "import.empty": 422,
                  "skill.invalid": 500}.get(exc.code, 400)
        raise bad(exc.code, teacher_safe(str(exc), "这次没读成，请再试一次。"), status) from exc
    except Exception as exc:
        logger.warning("exam super import failed: %s", type(exc).__name__)
        raise bad("model.failed", "这次没读成，请再试一次。", 502) from exc
    finally:
        if getattr(principal, "school_id", None) and (spent.get("calls")
                or spent.get("total_tokens") is not None or spent.get("model")):
            await record_usage_event(
                school_id=principal.school_id, membership_id=principal.membership_id,
                kind="api", source="exam_super_import", model=spent.get("model"),
                prompt_tokens=spent.get("prompt_tokens"),
                completion_tokens=spent.get("completion_tokens"),
                total_tokens=spent.get("total_tokens"),
                tokens_unknown=spent.get("tokens_unknown") or spent.get("total_tokens") is None,
                bill_to=payer_for(principal),
                idempotency_key=f"exam_super_import:{principal.school_id}:{uuid.uuid4().hex}",
                extra={"action": action, "content_sha": content_sha, "calls": spent.get("calls"),
                       **usage_extra_bits(spent)},
            )


@router.post("/v1/exam/super-import/triage")
async def post_triage(body: TriageIn, principal: Principal = Depends(require_scope("ai:run"))):
    return await dispatch("triage", body, principal)


@router.post("/v1/exam/super-import/excel-map")
async def post_excel_map(body: ExcelMapIn, principal: Principal = Depends(require_scope("ai:run"))):
    return await dispatch("excel_map", body, principal)
