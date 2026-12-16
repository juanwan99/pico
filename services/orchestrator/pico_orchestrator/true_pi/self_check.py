"""Pre-landing self-check: the answer against what is really in outputs/ (pico#1334 ②).

The runner only lists / serves outputs once the box is stopped (409 while it
runs), and once stopped Pi cannot do another round. So the check runs while the
box is alive, as a read-only script over Pi RPC ``bash`` with
``excludeFromContext`` (never in the model's context or session). What it
reports is the box's word: it can only decide whether the model gets one more
round, or fail its own run. Landing and the API delivery gate still read the
real files through the runner.

Facts only, no how-to: the model gets 「系统核对：…」 lines and nothing else.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Collection, Iterator, Mapping
from typing import Any

from pico_orchestrator.delivery_policy import (
    count_user_artifacts,
    looks_like_clarification,
    looks_like_delivery_claim,
    looks_like_redelivery_claim,
    missing_named_outputs,
    named_outputs,
)
from pico_orchestrator.document_generators import MIN_DOCX_BODY_CHARS, MIN_PPTX_SLIDES

CHECK_TIMEOUT_S = 10.0

# Runs inside the box (python3 + python-docx / python-pptx / openpyxl / pypdf).
# argv[1] = base64 JSON {path: sha256} of outputs/ before this turn; argv[2] = root (tests).
_BOX_SCRIPT = r"""
import base64, hashlib, json, os, sys, zipfile
before = json.loads(base64.b64decode(sys.argv[1]).decode())
skip = {".pyc", ".log", ".tmp", ".lock"}
root = sys.argv[2] if len(sys.argv) > 2 else "/workspace"
def walk_error(exc):
    raise exc
files, names = [], []
for dp, _ds, fs in os.walk(os.path.join(root, "outputs"), followlinks=False, onerror=walk_error):
    for f in sorted(fs):
        full = os.path.join(dp, f)
        if os.path.islink(full) or not os.path.isfile(full):
            continue
        rel = os.path.relpath(full, root)
        ext = os.path.splitext(f)[1].lower()
        if f.startswith(".") or ext in skip:
            continue
        names.append(f)
        with open(full, "rb") as fh:
            sha = hashlib.sha256(fh.read()).hexdigest()
        if before.get(rel) == sha:
            continue
        row = {"name": f, "ext": ext, "error": None}
        try:
            if ext in (".docx", ".pptx", ".xlsx"):
                with zipfile.ZipFile(full) as z:
                    z.testzip()
            if ext == ".docx":
                import docx
                d = docx.Document(full)
                parts = [p.text for p in d.paragraphs]
                for t in d.tables:
                    for r in t.rows:
                        parts.extend(c.text for c in r.cells)
                row["chars"] = len("".join("".join(parts).split()))
            elif ext == ".pptx":
                import pptx
                p = pptx.Presentation(full)
                row["slides"] = len(p.slides)
                row["titled"] = sum(
                    1 for s in p.slides
                    if any(getattr(sh, "has_text_frame", False) and sh.text_frame.text.strip() for sh in s.shapes)
                )
            elif ext == ".xlsx":
                import openpyxl
                wb = openpyxl.load_workbook(full, read_only=True)
                row["cells"] = sum(
                    1 for ws in wb.worksheets for r in ws.iter_rows(values_only=True) for v in r if v not in (None, "")
                )
            elif ext == ".pdf":
                import pypdf
                row["pages"] = len(pypdf.PdfReader(full).pages)
        except Exception as exc:
            row["error"] = type(exc).__name__
        files.append(row)
# Files already in the box outside outputs/ (attachments, materials): naming one is not a claim.
others = set()
for dp, ds, fs in os.walk(root, followlinks=False, onerror=walk_error):
    ds[:] = [d for d in ds if not d.startswith(".") and os.path.join(dp, d) != os.path.join(root, "outputs")]
    others.update(f for f in fs if not f.startswith("."))
print(json.dumps({"files": files, "names": names, "others": sorted(others)}, ensure_ascii=False))
"""


def box_check_command(before: Mapping[str, Any] | None) -> str:
    """Shell line for Pi RPC ``bash``: script and snapshot both base64, no quoting games."""
    snap = {str(k): str((v or {}).get("sha256") or "") for k, v in (before or {}).items()}
    script = base64.b64encode(_BOX_SCRIPT.encode()).decode()
    arg = base64.b64encode(json.dumps(snap).encode()).decode()
    return f"echo {script} | base64 -d | python3 - {arg}"


def parse_box_report(output: str) -> dict[str, Any] | None:
    for line in reversed((output or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:
                return None
            if isinstance(data, dict) and isinstance(data.get("files"), list):
                return data
            return None
    return None


_EXT = r"\.(?:docx|pptx|xlsx|pdf|html|png|jpg|csv|zip|md|txt)"
# Only names the answer marks off (outputs/ path, `code`, 「」, 《》, quotes); prose
# around a bare name would be read as part of it.
_NAMED_FILE = re.compile(
    r"outputs/([^\s`'\"<>|]+?" + _EXT + r")(?![\w.])"
    r"|[`「《“\"]([^`」》”\"\n/]+?" + _EXT + r")[`」》”\"]",
    re.IGNORECASE,
)
_CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_NUM = r"(\d{1,3}|[一两二三四五六七八九十])"
_SLIDES = re.compile(_NUM + r"\s*(?:张\s*(?:幻灯片|PPT|课件)?|页\s*(?:幻灯片|PPT|课件))", re.IGNORECASE)
_PDF_PAGES = re.compile(_NUM + r"\s*页\s*(?:的\s*)?PDF", re.IGNORECASE)
_DELIVERY_VERB = re.compile(r"生成|交付|导出|创建|附上|交了")
_TOTAL = r"(?:共计?|合计|总计)"
# Keep an explicit total with its verb and retain question marks on the asking clause.
_COPY_BREAK = re.compile(r"[。；：\n;:！!]|(?<=[？?])|[，,](?!\s*" + _TOTAL + r")")
_PRIOR_TURN = re.compile(r"(?:上一?[轮次]|之前|此前|先前)(?!的)")
# A condition ending in 下 / 后 has its own predicate. A manner phrase
# introduced by 按 / 根据 can still modify the negated delivery verb.
_NEGATED_ACTION = re.compile(r"(?:未|没|无法|不(?!同))(?:(?:按|根据)[^已下后并而]*|[^已的下后并而]*)$")
_COPY_QUANTITY = re.compile(r"(?:^|" + _TOTAL + r"\s*)" + _NUM + r"\s*份")
# A noun before 的 can be the source of the result. Look at the head of
# that phrase, not a list of possible adjectives or kinds of summary.
_SOURCE_MODIFIER = re.compile(r"(?:[件稿报表册卷书图料档据文录案告]|[名清表]单)\s*的")
_COPY_COMPLEMENT = re.compile(r"供|给|用于|用作|[，,]")
_MD_ITALIC = re.compile(r"(?<!\w)\*([^*\n]+?)\*(?!\w)|(?<!\w)_([^_\n]+?)_(?!\w)")


def _strip_md_emphasis(text: str) -> str:
    clean = text.replace("**", "").replace("__", "")
    return _MD_ITALIC.sub(lambda m: m.group(1) or m.group(2), clean)


def _num(raw: str) -> int:
    return int(raw) if raw.isdigit() else _CN_NUM.get(raw, 0)


def copy_claims(answer: str) -> Iterator[tuple[int, bool]]:
    """Bind each quantity to the action and turn that it describes."""
    for clause in _COPY_BREAK.split(_strip_md_emphasis(answer)):
        clause = clause.strip()
        if "份" not in clause or clause.endswith(("？", "?")):
            continue
        start = 0
        for verb in _DELIVERY_VERB.finditer(clause):
            prefix = clause[start:verb.start()]
            start = verb.end()
            if _NEGATED_ACTION.search(prefix) or re.search(r"是否|要不要", prefix):
                continue
            tail = clause[start:].strip()
            prior = bool(_PRIOR_TURN.search(prefix.partition("已")[0]))
            completed = "已" in prefix
            if completed and re.fullmatch(r"(?:完毕|完成|好)?了?", tail):
                # Inverted order: the quantity must start the subject, not
                # belong to a source referenced earlier in the sentence.
                subject = re.sub(r"^(?:[本这上]一?[轮次]\s*)?(?:共计?\s*)?", "", prefix)
                phrase = subject.split("已", 1)[0]
            elif (
                completed or verb.group() in ("附上", "交了")
                or tail.startswith("了") or re.search(_TOTAL + r"\s*$", prefix)
            ):
                phrase = re.sub(r"^了?\s*(?:(?:以下|如下)\s*)?", "", tail)
            else:
                continue
            for quantity in _COPY_QUANTITY.finditer(phrase):
                obj = _COPY_COMPLEMENT.split(phrase[quantity.end():], maxsplit=1)[0]
                count = _num(quantity[1])
                if count and not _SOURCE_MODIFIER.search(obj):
                    yield count, prior


def claimed_copy_counts(answer: str) -> set[int]:
    return {count for count, _ in copy_claims(answer)}


def answer_claims_files(answer: str) -> bool:
    """Whether the answer could draw a fact when outputs/ got nothing new this turn.

    With no new or changed file, ``self_check_facts`` only speaks to a delivery
    claim or a named file; an answer with neither needs no box check (edu-core#5227).
    """
    text = (answer or "").strip()
    if claimed_copy_counts(text):
        return True
    if not text or looks_like_clarification(text):
        return False
    return bool(
        looks_like_delivery_claim(text)
        or looks_like_redelivery_claim(text)
        or _NAMED_FILE.search(text)
    )


def self_check_facts(
    answer: str,
    report: Mapping[str, Any],
    *,
    had_files_before: bool,
    asked: str = "",
    artifact_titles: Collection[str] = (),
    required_outputs: Collection[str] | None = None,
) -> list[str]:
    """Chinese fact lines when the answer and delivered files disagree. Empty = fine.

    ``asked`` is this turn's original message. Named outputs are checked even if
    the answer is empty or asks for clarification. Runtime passes requirements
    computed against the workspace / ledger before the model started.
    """
    text = (answer or "").strip()
    files = [f for f in report.get("files") or [] if isinstance(f, Mapping)]
    names = {str(n) for n in report.get("names") or []}
    names.update(artifact_titles)
    others = {str(n) for n in report.get("others") or []}
    delivered = {str(f.get("name") or "") for f in files} | set(artifact_titles)
    required = (
        named_outputs(asked, others | (names - delivered))
        if required_outputs is None else required_outputs
    )
    missing = missing_named_outputs(required, delivered)
    facts: list[str] = []
    if missing:
        facts.append(
            f"老师点名要交的 {'、'.join(missing)} 这一轮没有"
            "（缺的细节按合理默认补上，并在回答里说明假设）。"
        )
    # A follow-up question does not cancel an explicit delivery claim.
    # Compare each quantity independently. One combined file remains a choice.
    claims = set(copy_claims(text))
    copies = {number for number, prior in claims if not prior}
    if copies:
        count = count_user_artifacts([{"title": title} for title in delivered])
        for claimed in sorted(copies):
            if 2 <= count < claimed:
                facts.append(f"这一轮有 {count} 个新文件，回答说 {claimed} 份。")
    # An explicit count for this turn requires a new file even on a chat
    # with past deliveries. A recap can only refer to actual prior files.
    clarification = looks_like_clarification(text)
    if not delivered:
        missing_count = bool(copies) or (bool(claims) and not had_files_before)
        missing_file = not clarification and (
            (looks_like_delivery_claim(text) and not had_files_before)
            or looks_like_redelivery_claim(text)
        )
        if missing_count or missing_file:
            facts.append("回答说交了文件，但这一轮 outputs 里没有新文件，也没有改过的文件。")
    if not text or clarification:
        return facts
    named: dict[str, bool] = {}
    for m in _NAMED_FILE.finditer(text):
        name = os.path.basename(m.group(1) or m.group(2))
        named[name] = named.get(name, False) or bool(m.group(1))
    # An outputs/ path must match a delivery. A quoted name may also be a teacher's input.
    for name, in_outputs in named.items():
        if name not in names and (in_outputs or (name not in others and name not in (asked or ""))):
            facts.append(f"回答提到的 {name} 在 outputs 里没有。")
    for f in files:
        name = str(f.get("name") or "")
        if f.get("error"):
            facts.append(f"{name} 打不开（{f.get('error')}）。")
            continue
        if f.get("ext") == ".docx" and int(f.get("chars") or 0) < MIN_DOCX_BODY_CHARS:
            facts.append(f"{name} 打开后正文只有 {int(f.get('chars') or 0)} 个字。")
        if f.get("ext") == ".pptx" and int(f.get("titled") or 0) < MIN_PPTX_SLIDES:
            facts.append(f"{name} 打开后没有有字的页。")
        if f.get("ext") == ".xlsx" and int(f.get("cells") or 0) == 0:
            facts.append(f"{name} 打开后所有表都是空的。")
    decks = [f for f in files if f.get("ext") == ".pptx" and not f.get("error")]
    if len(decks) == 1:
        said = {_num(m.group(1)) for m in _SLIDES.finditer(text)} - {0}
        have = int(decks[0].get("slides") or 0)
        if len(said) == 1 and have not in said:
            facts.append(f"{decks[0].get('name')} 有 {have} 张幻灯片，回答说 {said.pop()} 张。")
    pdfs = [f for f in files if f.get("ext") == ".pdf" and not f.get("error")]
    if len(pdfs) == 1:
        said = {_num(m.group(1)) for m in _PDF_PAGES.finditer(text)} - {0}
        have = int(pdfs[0].get("pages") or 0)
        if len(said) == 1 and have not in said:
            facts.append(f"{pdfs[0].get('name')} 有 {have} 页，回答说 {said.pop()} 页。")
    return facts


SELF_CHECK_FILE = "/workspace/.pico/self-check.txt"


def facts_text(facts: list[str]) -> str:
    return "系统核对：\n" + "\n".join(f"- {f}" for f in facts)


def write_facts_command(facts: list[str]) -> str:
    """Put the facts in the box, so the receipt below is what ``cat`` really prints."""
    data = base64.b64encode(facts_text(facts).encode()).decode()
    return f"mkdir -p {os.path.dirname(SELF_CHECK_FILE)} && echo {data} | base64 -d > {SELF_CHECK_FILE}"


def self_check_prompt(facts: list[str], *, written: bool = True) -> str:
    """What the model gets for its one extra round: the facts, nothing else.

    Shaped as Pi's own command receipt (``bashExecutionToText``), not as the
    teacher talking: sent as plain text, sol answered 「你核对得对」 to the
    teacher (ruler s4c R06). Pi turns every message into a user turn, so the
    shape is what tells the model where the facts came from.
    """
    if not written:
        return facts_text(facts)
    return f"Ran `cat {SELF_CHECK_FILE}`\n```\n{facts_text(facts)}\n```"


def self_check_teacher_note(facts: list[str]) -> str:
    return f"交付前自查：{facts[0].rstrip('。')}，补做一轮"


def self_check_failure(facts: list[str]) -> str:
    """Short enough that user_errors shows it as is (it hides anything over 180)."""
    more = f"（另有 {len(facts) - 1} 处）" if len(facts) > 1 else ""
    return f"交付前核对没通过：{facts[0].rstrip('。')[:110]}{more}。"
