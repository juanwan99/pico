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
from typing import Any, NamedTuple

from pico_orchestrator.delivery_policy import (
    count_user_artifacts,
    looks_like_clarification,
    looks_like_delivery_claim,
    looks_like_redelivery_claim,
    missing_named_outputs,
    named_output_parts,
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
# A turn adverb heads the action (optionally after its subject). A time
# inside a condition or a reference to the teacher's request does not.
_TURN = re.compile(
    r"^(?:我们?)?在?(?:(?P<prior>上一?[轮次]|之前|此前|先前)|[本这]一?[轮次])"
    r"(?=\s*(?:$|我|已|按|根据|为|共|又|再|另|附上|交了|" + _NUM + r"\s*份))"
)
_NEGATED_ACTION = re.compile(
    r"(?:未|没|无法|无[需须]|不(?!同))(?:能|有)?(?:(?:按|根据)[^已下后并而]*|[^已的下后并而]*)$"
)
_COPY_QUANTITY = re.compile(r"(?:^|" + _TOTAL + r"\s*)" + _NUM + r"\s*份")
_COPY_COMPLEMENT = re.compile(r"供|给|用于|用作|[：:]")
# In 「N 份 X 的 Y」 only a description of Y moves the count past 的.
# Check the modifier as a whole: 带… / 含… introduce features, degree
# and modal adverbs introduce predicates. A following possessive still
# binds the quantity to the source (e.g. 不同的材料的对比表).
_COPY_ATTRIBUTE = re.compile(
    r"(?:带|含|附|配|有|包含|按|适合|面向|针对|可|能|不|各|更|最|较|很).+"
    r"|(?:独立|完整|详细|精简|全新|简洁|清晰|相同|一致|单独|相互独立)"
    r"|.+(?:过|化|完毕)"
)
_MD_ITALIC = re.compile(r"(?<!\w)\*([^*\n]+?)\*(?!\w)|(?<!\w)_([^_\n]+?)_(?!\w)")


def _strip_md_emphasis(text: str) -> str:
    clean = text.replace("**", "").replace("__", "")
    return _MD_ITALIC.sub(lambda m: m.group(1) or m.group(2), clean)


def _num(raw: str) -> int:
    return int(raw) if raw.isdigit() else _CN_NUM.get(raw, 0)


class DeliveryClause(NamedTuple):
    text: str
    prior: bool | None
    delivered: bool
    counts: tuple[int, ...]

    @property
    def explicit(self) -> bool:
        return bool(self.counts) or (self.delivered and self.prior is not None)


def _delivered_objects(clause: str, question: bool) -> Iterator[str]:
    """Yield the object of each completed action, even if it has no quantity."""
    verbs = list(_DELIVERY_VERB.finditer(clause))
    start = 0
    for i, verb in enumerate(verbs):
        prefix = clause[start:verb.start()]
        start = verb.end()
        end = verbs[i + 1].start() if i + 1 < len(verbs) else len(clause)
        tail = clause[start:end].strip()
        if _NEGATED_ACTION.search(prefix) or re.search(r"是否|要不要|如(?:果)?需", prefix):
            continue
        # 请附上… asks the teacher for material, it delivers nothing.
        if re.search(r"(?:请|麻烦|烦请)(?:您|你|老师)?$", prefix.strip()):
            continue
        completed = "已" in prefix
        # 附上…后，我再核对 sets a condition; 已生成…后 / 生成了…后 still report one.
        if not completed and not tail.startswith("了") and re.search(r"后$", tail):
            continue
        if question and (
            clause.endswith(("？", "?"))
            or (not completed and re.search(r"需要|要我|希望|想要|可以|能否", prefix))
        ):
            continue
        if completed and re.fullmatch(r"(?:完毕|完成|好)?了?", tail):
            yield prefix.partition("已")[0]
        elif (
            completed or verb.group() in ("附上", "交了")
            or tail.startswith("了") or re.search(_TOTAL + r"\s*$", prefix)
        ):
            yield re.sub(r"^了?\s*(?:(?:以下|如下)\s*)?", "", tail)


def _object_counts(phrase: str) -> Iterator[int]:
    for quantity in _COPY_QUANTITY.finditer(phrase):
        obj = _COPY_COMPLEMENT.split(phrase[quantity.end():], maxsplit=1)[0].strip()
        modifier, _, _ = obj.rpartition("的")
        if modifier and ("的" in modifier or not _COPY_ATTRIBUTE.fullmatch(modifier.strip())):
            continue
        count = _num(quantity[1])
        if count:
            yield count


def delivery_clauses(answer: str) -> Iterator[DeliveryClause]:
    """Keep a total or a file list with its action until another action starts."""
    for sentence in re.split(r"[。；;！!]|(?<=[？?])", _strip_md_emphasis(answer)):
        question = sentence.rstrip().endswith(("？", "?"))
        prior = None
        pending = False
        delivered = False
        for part in re.split(r"[，,\n]", sentence):
            clause = part.strip()
            if not clause:
                continue
            verb = _DELIVERY_VERB.search(clause)
            prefix = clause[:verb.start()] if verb else clause
            turn = _TURN.match(clause)
            if turn and not re.search(r"已.*的.*已", prefix):
                prior = bool(turn["prior"])
                clause = clause[turn.end():].strip()
                pending = not clause
                delivered = False
                if pending:
                    continue
            elif not pending and verb:
                prior = None
            pending = False
            if (
                delivered and re.match(_TOTAL, clause) and not verb
                and not re.search(r"未|没|无法", clause)
            ):
                objects = [clause]
            else:
                objects = list(_delivered_objects(clause, question))
            delivered = bool(objects)
            counts = tuple(n for obj in objects for n in _object_counts(obj))
            yield DeliveryClause(clause, prior, delivered, counts)


def _is_source(part: DeliveryClause, m: re.Match[str]) -> bool:
    """A name before this turn's action is its source, not its output."""
    verb = _DELIVERY_VERB.search(part.text)
    return not part.prior and verb is not None and m.end() <= verb.start()


def cites_source(answer: str) -> bool:
    """Whether this turn's action names an existing file it worked from."""
    return any(
        _is_source(part, m) for part in delivery_clauses(answer) for m in _NAMED_FILE.finditer(part.text)
    )


def names_a_file(answer: str) -> bool:
    return _NAMED_FILE.search(_strip_md_emphasis(answer)) is not None


def has_explicit_delivery(answer: str) -> bool:
    return any(part.explicit for part in delivery_clauses(answer))


def answer_claims_files(answer: str) -> bool:
    """Whether the answer could draw a fact when outputs/ got nothing new this turn.

    With no new or changed file, ``self_check_facts`` only speaks to a delivery
    claim or a named file; an answer with neither needs no box check (edu-core#5227).
    """
    text = (answer or "").strip()
    if has_explicit_delivery(text):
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
    prior_titles: Collection[str] = (),
    input_titles: Collection[str] = (),
    required_outputs: Collection[str] | None = None,
    quoted_outputs: Collection[str] = (),
    saved_names: Collection[str] = (),
) -> list[str]:
    """Chinese fact lines when the answer and delivered files disagree. Empty = fine.

    ``asked`` is this turn's original message. Named outputs are checked even if
    the answer is empty or asks for clarification. Runtime passes requirements
    computed against the workspace / ledger before the model started.
    """
    text = (answer or "").strip()
    files = [f for f in report.get("files") or [] if isinstance(f, Mapping)]
    box_names = {str(n) for n in report.get("names") or []}
    names = box_names | set(artifact_titles)
    others = {str(n) for n in report.get("others") or []}
    delivered = {str(f.get("name") or "") for f in files} | set(artifact_titles)
    previous = (names - delivered) | set(prior_titles)
    required, quoted = (
        named_output_parts(asked, others | (names - delivered))
        if required_outputs is None else (required_outputs, quoted_outputs)
    )
    missing = missing_named_outputs(required, delivered, exact=quoted)
    facts: list[str] = []
    if missing:
        facts.append(
            f"老师点名要交的 {'、'.join(missing)} 这一轮没有"
            "（缺的细节按合理默认补上，并在回答里说明假设）。"
        )
    # A follow-up question does not cancel an explicit delivery claim.
    # Compare each quantity independently. One combined file remains a choice.
    clauses = list(delivery_clauses(text))
    copies = {n for part in clauses if not part.prior for n in part.counts}
    if copies:
        count = count_user_artifacts([{"title": title} for title in delivered])
        for claimed in sorted(copies):
            if 2 <= count < claimed:
                facts.append(f"这一轮有 {count} 个新文件，回答说 {claimed} 份。")
    # A recap only substantiates its own action. Other completed actions
    # in a mixed answer still need a new file even without a quantity.
    clarification = looks_like_clarification(text)
    if not delivered:
        recap = any(part.prior and part.delivered for part in clauses)
        missing_claim = any(
            (part.explicit or (recap and part.delivered))
            and (not part.prior or not had_files_before)
            for part in clauses
        )
        missing_file = not clarification and (
            (looks_like_delivery_claim(text) and not had_files_before)
            or looks_like_redelivery_claim(text)
        )
        if missing_claim or missing_file:
            facts.append("回答说交了文件，但这一轮 outputs 里没有新文件，也没有改过的文件。")
    if not text or clarification:
        return facts
    missing_names: dict[str, str] = {}
    for part in clauses:
        available = names
        if part.prior:
            available = previous
        elif part.prior is False:
            available = delivered
        for m in _NAMED_FILE.finditer(part.text):
            name = os.path.basename(m.group(1) or m.group(2))
            if _is_source(part, m):
                # A quoted source may be an earlier file or upload; an outputs/ path must be there.
                allowed = box_names if m.group(1) else names | previous | set(input_titles)
            else:
                allowed = available
            # A quoted name may also be an input or what a school field called the file; an outputs/ path cannot.
            if name in allowed or (
                not m.group(1) and (name in others or name in saved_names or name in (asked or ""))
            ):
                continue
            missing_names[name] = (
                f"回答提到的 {name} 不在此前交付的文件里。" if part.prior
                else f"回答提到的 {name} 在 outputs 里没有。"
            )
    facts.extend(missing_names.values())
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
