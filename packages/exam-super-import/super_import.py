"""Exam import contracts over the existing exam brain; prompts live in SKILL.md."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import extract as ex
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SKILL_PATH = Path(__file__).with_name("SKILL.md")
ENGINE = "exam-super-import/1"
class SuperImportError(ex.ExtractError):
    pass
def load_prompts(skill_text: str | None = None) -> dict[str, str]:
    text = SKILL_PATH.read_text(encoding="utf-8") if skill_text is None else skill_text
    prompts = {}
    for action in ("triage", "excel_map"):
        for role in ("system", "user"):
            name = f"{role}_{action}"
            start, end = f"<!-- prompt:{name} -->", f"<!-- /prompt:{name} -->"
            i = text.find(start)
            j = text.find(end, i + len(start)) if i >= 0 else -1
            block = ex.strip_fence(text[i + len(start):j]) if j >= 0 else ""
            if not block:
                raise SuperImportError("skill.invalid", f"SKILL.md 缺少提示块 {name}")
            prompts[name] = block
    return prompts
class Output(BaseModel):
    model_config = ConfigDict(strict=True)
class ExamMeta(Output):
    suggested_name: str | None = None
    suggested_date: str | None = None
    grade_hint: str | None = None
    @field_validator("suggested_date")
    @classmethod
    def normalize_date(cls, v):
        return v.strip() if v and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v.strip()) else None
class TriageItem(Output):
    file_id: str
    role: Literal["paper", "answer", "analysis", "paper_with_answer", "scores_total",
                  "scores_detail", "scores_mixed", "ignore"]
    subject: str | None = None
    subjects: list[str] = Field(default_factory=list)
    needs_review: bool
    reason: str
class TriageResult(Output):
    exam_meta: ExamMeta = Field(default_factory=ExamMeta)
    items: list[dict[str, Any]]
    warnings: list[str] = Field(default_factory=list)
class Ranks(Output):
    all: int | None = None
    region: int | None = None
    school: int | None = None
    class_: int | None = Field(default=None, alias="class")
class RankColumns(Output):
    raw: Ranks = Field(default_factory=Ranks)
    scaled: Ranks = Field(default_factory=Ranks)
class Identity(Output):
    name: int | None = None
    exam_no: int | None = None
    student_no: int | None = None
    class_: int | None = Field(default=None, alias="class")
    school: int | None = None
    combo: int | None = None
    track: int | None = None
class Totals(Output):
    raw: int | None = None
    scaled: int | None = None
    ranks: RankColumns = Field(default_factory=RankColumns)
class SubjectColumns(Totals):
    subject: str
    level: int | None = None
    objective: int | None = None
    subjective: int | None = None
class QuestionColumn(Output):
    col: int
    subject: str | None = None
    question_no: str | None = None
    title: str | None = None
    type: Literal["single_choice", "multi_choice", "fill_in_blank", "short_answer",
                  "objective", "subjective"]
    max_score: int | float | None = None
    @field_validator("question_no", mode="before")
    @classmethod
    def normalize_number(cls, value):
        return str(value) if type(value) is int else value
class IgnoredColumn(Output):
    col: int
    header: str
    reason: str
class ExcelMap(Output):
    sheet_kind: Literal["total", "questions", "mixed", "unknown"]
    exam_name_hint: str | None = None
    exam_date_hint: str | None = None
    track_hint: str | None = None
    subject: str | None = None
    header_rows: list[int] = Field(default_factory=list)
    data_start_row: int | None = None
    full_mark_row: int | None = None
    skip_rows: list[int] = Field(default_factory=list)
    identity_columns: Identity = Field(default_factory=Identity)
    total_columns: Totals = Field(default_factory=Totals)
    subject_columns: list[SubjectColumns] = Field(default_factory=list)
    question_columns: list[QuestionColumn] = Field(default_factory=list)
    ignored_columns: list[IgnoredColumn] = Field(default_factory=list)
    needs_review: bool = True
    warnings: list[str] = Field(default_factory=list)
def empty() -> SuperImportError:
    return SuperImportError("import.empty", "没有识别出有效内容，请核对文件或脱敏表头后重试。")
def clean_excel(value: dict, rows: list[list]) -> dict:
    result = ExcelMap.model_validate(value).model_dump(by_alias=True)
    warnings = result["warnings"]
    def index(n, limit, path):
        if n is None or 0 <= n < limit:
            return n
        warnings.append(f"{path}={n} 越界，已剔除，请核对。")
        return None
    def columns(obj, path):
        for key, val in obj.items():
            if isinstance(val, dict):
                columns(val, f"{path}.{key}")
            elif key != "subject":
                obj[key] = index(val, max_cols, f"{path}.{key}")
    max_cols = max(map(len, rows))
    for key in ("header_rows", "skip_rows"):
        result[key] = sorted({n for n in result[key] if index(n, len(rows), key) is not None})
    for key in ("data_start_row", "full_mark_row"):
        result[key] = index(result[key], len(rows), key)
    for key in ("identity_columns", "total_columns"):
        columns(result[key], key)
    for i, obj in enumerate(result["subject_columns"]):
        columns(obj, f"subject_columns[{i}]")
    for key in ("question_columns", "ignored_columns"):
        result[key] = [obj for obj in result[key]
                       if index(obj["col"], max_cols, f"{key}.col") is not None]
    for obj in result["question_columns"]:
        if obj["max_score"] is not None and obj["max_score"] <= 0:
            obj["max_score"] = None
            warnings.append(f"question_columns.col={obj['col']} 满分非正数，已置空，请核对。")
    def has_index(obj):
        return any(has_index(v) if isinstance(v, dict) else type(v) is int
                   for k, v in obj.items() if k != "subject")
    if result["sheet_kind"] != "unknown" and not (
        has_index(result["identity_columns"]) or has_index(result["total_columns"])
        or any(has_index(s) for s in result["subject_columns"]) or result["question_columns"]
    ):
        raise empty()
    return result
async def run(action: str, payload: dict, spent: dict[str, Any]) -> dict:
    prompts = load_prompts()
    messages = [{"role": "system", "content": prompts[f"system_{action}"]},
                {"role": "user", "content": prompts[f"user_{action}"]
                 .replace("{{payload}}", json.dumps(payload, ensure_ascii=False))
                 .replace("{{missing}}", "[]")}]
    model_out = {}
    async def complete(messages, **kwargs):
        before = int(spent.get("calls") or 0)
        res = await ex.model_complete(messages, **kwargs)
        if int(spent.get("calls") or 0) == before:
            spent["calls"] = before + 1
            spent["tokens_unknown"] = True
        return res
    try:
        for attempt in range(2 if action == "triage" else 1):
            try:
                raw = await ex._complete_with_retry(complete, messages, thinking=False,
                                                    usage=spent, model_out=model_out)
            finally:
                if model_out:
                    spent.update(model_out)
            raw_json = ex.escape_latex(ex.strip_fence(raw))
            try:
                value = json.loads(raw_json)
            except ValueError:
                start, end = raw_json.find("{"), raw_json.rfind("}")
                if not 0 <= start < end:
                    raise empty()
                value = json.loads(raw_json[start:end + 1])
            if not isinstance(value, dict) or not value:
                raise empty()
            if action == "excel_map":
                result = clean_excel(value, payload["rows"])
                break
            value = TriageResult.model_validate(value).model_dump()
            ids = [f["file_id"] for f in payload["files"]]
            items = {}
            for item in value.get("items", []):
                if isinstance(item, dict) and item.get("file_id") in ids:
                    parsed = TriageItem.model_validate(item).model_dump()
                    subject = parsed["subject"]
                    subjects = parsed["subjects"] + ([subject] if subject else [])
                    parsed["subjects"] = list(dict.fromkeys(subjects))
                    if parsed["role"] == "ignore":
                        parsed.update(subject=None, subjects=[])
                    items[parsed["file_id"]] = parsed
            missing = [fid for fid in ids if fid not in items]
            if missing:
                if attempt or len(missing) > len(ids) / 2:
                    raise empty()
                messages.extend([{"role": "assistant", "content": raw}, {"role": "user", "content":
                    prompts["user_triage"]
                    .replace("{{payload}}", json.dumps(payload, ensure_ascii=False))
                    .replace("{{missing}}", json.dumps(missing))}])
                continue
            result = {"exam_meta": value["exam_meta"],
                      "items": [items[fid] for fid in ids], "warnings": value["warnings"]}
            break
    except (ValueError, ValidationError) as exc:
        raise empty() from exc
    return {"ok": True, "engine": ENGINE, "action": action,
            "model": model_out.get("model"), **result}
