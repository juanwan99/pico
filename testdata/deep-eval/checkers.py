"""Offline hidden C graders. Inputs/truth come exclusively from the A2 generators."""
import csv
import importlib.util
import json
import re
import shutil
import subprocess
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

from docx import Document
from docx.table import Table
from openpyxl import load_workbook
from pptx import Presentation

REDLINES = ("crashes", "hung_or_zombies", "lock_leaks", "compaction_failed", "fake_deliveries",
            "billing_overcharges", "lost_results_without_notice")
NUMBER = r"(?<![\d.])-?\d+(?:,\d{3})*(?:\.\d+)?(?:[%％])?(?![\d.])"
QUALIFIER = r"初始|原|旧|对照|变更|推翻|调整|修订前"
TOTAL_LABEL = r"总额|总金额|总预算|合计|总计"
AMOUNT = rf"\s*(?:[（(]元[）)])?\s*(?:对照|为|是|[:：=])*\s*({NUMBER})"
CATEGORY_LABEL = r"类别|项目|费用项|科目"
AMOUNT_LABEL = r"预算|金额|费用"
METRIC_LABEL = r"均分|平均分|及格率|优秀率"
class ArtifactError(ValueError):
    """An unreadable delivery, reported with its path and original parser error."""
    def __init__(self, message, path=None):
        super().__init__(message)
        self.path = Path(path) if path is not None else None
class MissingArtifactError(FileNotFoundError):
    """A required subpath snapshot or artifact is absent, not corrupt."""
    def __init__(self, path):
        self.path = Path(path)
        super().__init__(f"{_location(self.path)}: file not found")
def _parse(path, reader, *, require_file=True):
    target = Path(path)
    if require_file and not target.exists():
        raise MissingArtifactError(target)
    try:
        return reader(target)
    except Exception as exc:
        reason = str(exc).replace(str(path), _location(path))
        raise ArtifactError(f"{_location(path)}: {type(exc).__name__}: {reason}", target) from exc
def _table_rows(tables):
    return ["\t".join(c.text for c in row.cells) for t in tables for row in t.rows]
def read_docx_text(path):
    def read(p):
        doc = Document(p)
        parts = [doc]
        for section in doc.sections:
            parts.extend(getattr(section, name) for name in (
                "header", "first_page_header", "even_page_header", "footer",
                "first_page_footer", "even_page_footer"))
        return "\n".join(text for part in parts for text in
                         [line for item in part.iter_inner_content() for line in
                          (_table_rows([item]) if isinstance(item, Table) else [item.text])])
    return _parse(path, read)
def read_pptx_info(path):
    def shapes(items):
        for shape in items:
            if shape.shape_type == 6:
                yield from shapes(shape.shapes)
            else:
                yield shape
    def read(p):
        slides = []
        for slide in Presentation(p).slides:
            body, content = [], []
            for shape in shapes(slide.shapes):
                texts = [shape.text_frame.text] if shape.has_text_frame else []
                if shape.has_table:
                    texts.extend(_table_rows([shape.table]))
                body.extend(texts)
                if shape != slide.shapes.title:
                    content.extend(texts)
            notes = slide.notes_slide.notes_text_frame if slide.has_notes_slide else None
            slides.append({"body": "\n".join(body), "content": "\n".join(content),
                           "notes": notes.text if notes else ""})
        return {"slides": slides, "text": "\n".join(s["body"] + "\n" + s["notes"]
                                                   for s in slides)}
    return _parse(path, read)
def read_xlsx_info(path, *, recalc=True):
    def read(p):
        def values(file):
            wb = load_workbook(file, data_only=True)
            result = {(s.title, c.coordinate): c.value for s in wb for row in s for c in row}
            wb.close()
            return result
        wb = load_workbook(p, data_only=False)
        formulas = [(s.title, c.coordinate, c.value) for s in wb for row in s for c in row
                    if c.data_type == "f"]
        cached, recalculated = values(p), {}
        if recalc and any(cached.get((s, c)) is None for s, c, _ in formulas):
            soffice = shutil.which("soffice")
            if soffice:
                with TemporaryDirectory() as temp:
                    root = Path(temp)
                    source = root / "input.xlsx"
                    shutil.copyfile(p, source)
                    subprocess.run([soffice, f"-env:UserInstallation={(root / 'profile').as_uri()}",
                                    "--headless", "--convert-to", "xlsx", "--outdir",
                                    str(root / "out"), str(source)],
                                   capture_output=True, check=True, timeout=240)
                    recalculated = values(root / "out/input.xlsx")
        chosen = recalculated or cached
        sheets = {s.title: [[chosen.get((s.title, c.coordinate)) if c.data_type == "f" else c.value
                            for c in row] for row in s] for s in wb}
        rows = [row for table in sheets.values() for row in table]
        text = "\n".join(title + "\n" + "\n".join("\t".join(
            str(c) if c is not None else "" for c in row).rstrip("\t") for row in table)
            for title, table in sheets.items()) + "\n" + "\n".join(f for _, _, f in formulas)
        wb.close()
        return {"rows": rows, "text": text, "formulas": formulas, "formula_count": len(formulas),
                "cached_values": cached, "recalculated_values": recalculated}
    return _parse(path, read)
def _anonymity_hits(texts):
    pattern = (r"(?P<stem>[一-龥0-9]{2,}?)(?P<kind>小学|中学|大学)|PRIVATE "
               r"KEY|sk-[A-Za-z0-9]{16,}|eyJ[A-Za-z0-9_-]{20,}")
    # School-type modifiers do not identify a school. Administrative names,
    # ordinals and named affiliations distinguish full names from those categories
    # only when immediately preceding the type modifier (excluding tier suffixes).
    # Without a structural marker, place + category is exempt like verb + category.
    # Distinguishing them needs a place-name lexicon or segmentation, excluded by #1650.
    category_type = r"(?:普通|高等|公办|民办|职业|重点|一流|高级|初级)"
    category = rf"(?:{category_type}|[型类级])$"
    named = (r"[一-龥]+(?:省|市|县|区|镇|乡)|第[一二三四五六七八九十百零〇0-9]+"
             r"|实验|附属|外国语")
    hits = []
    for i, text in enumerate(texts):
        for m in re.finditer(pattern, text):
            stem = m["stem"]
            if stem and m["kind"] == "小学" and stem.endswith("中"):
                continue
            if (stem and re.search(category, stem)
                    and not re.search(rf"(?:{named})(?:{category_type})+$", stem)):
                continue
            hits.append({"text": i, "line": text.count("\n", 0, m.start()) + 1,
                         "column": m.start() - text.rfind("\n", 0, m.start()),
                         "hit": m[0] if stem else "<credential>"})
    return hits
def check_anonymity(texts):
    return not _anonymity_hits(texts)
def url_in_allowed_domains(url, allowed_domains):
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and parsed.hostname in allowed_domains
def check_reliability(case, evidence):
    failures = [] if evidence else [
        _detail("无事件 / 无执行证据", "execution evidence", "evidence.json")]
    evidence = evidence or {}
    # Keep f"{key}={evidence[key]}" so pico_deep_eval_report.py deduplicates redlines exactly.
    failures.extend(f"{key}={evidence[key]}" for key in REDLINES if evidence.get(key, 0) > 0)
    if case["expected_outcome"] == "pass" and evidence.get("status") != "succeeded":
        failures.append(
            _detail({"status": evidence.get("status")}, "succeeded", "evidence.json/status"))
    return {"reliability_ok": not failures, "reliability_failures": failures}
def _location(path):
    path = Path(path)
    if "artifacts" in path.parts:
        return str(Path(*path.parts[path.parts.index("artifacts") + 1:]))
    return path.name
def _rel_location(path, root):
    path, root = Path(path), Path(root)
    if path.is_relative_to(root):
        return str(path.relative_to(root))
    return _location(path)
def _detail(actual, expected, location):
    return f"实测: {actual!r}; 期望: {expected!r}; 定位: {location}"
def _evidence(evidence, *keys):
    return {k: evidence.get(k) for k in keys} if evidence else "无事件 / 无执行证据"
def _check(checks, name, ok, detail):
    assert detail is not None and str(detail).strip(), f"{name}: missing check evidence"
    checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
def _csv(path):
    def read(p):
        with p.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))
    return _parse(path, read)
def _numbers(text):
    return [Decimal(n.replace(",", "").rstrip("%％")) for n in re.findall(NUMBER, text)]
def _scope_in(text, scope):
    return re.search(re.escape(scope) + r"(?![0-9-])", text) is not None
def _field_name(label):
    if re.fullmatch(CATEGORY_LABEL, label):
        return "category"
    if re.fullmatch(AMOUNT_LABEL, label):
        return "amount"
    return {"班级": "class", "年级": "grade", "状态": "status", "编号": "id",
            "姓名": "name", "考试": "exam"}.get(label, label)
@lru_cache(maxsize=8)
def _label_tables(text):
    lines, heading, header = [], "", []
    for line in text.splitlines():
        cells = line.split("\t")
        labels = (rf".*(?:{METRIC_LABEL})|.*预算|.*总额.*|总金额|材料费|(?:现行)?状态"
                  rf"|{CATEGORY_LABEL}|{AMOUNT_LABEL}")
        if len(cells) == 1:
            data = re.sub(r"示例年级\d+(?:-\d+班)?|示例班\d+", "", line)
            if re.search(NUMBER, data):
                line = heading + " " + line
            else:
                heading, header = line, []
        elif (cells[0].strip() in {"指标", "项目", "科目", ""} or any(
                re.fullmatch(labels, c.strip()) for c in cells)) and not any(
                    re.fullmatch(NUMBER, c.strip()) for c in cells):
            header = cells
        elif header and len(cells) == len(header):
            scope_columns = all(re.fullmatch(r"全校|示例年级\d+", h.strip()) for h in header[1:])
            metrics = [i for i, h in enumerate(header) if
                       re.fullmatch(rf".*(?:{METRIC_LABEL})", h.strip())]
            if re.fullmatch(r"均分|平均分|及格率|优秀率", cells[0].strip()) or scope_columns:
                context = re.sub(r"示例年级\d+(?:-\d+班)?|全校", "", heading) if (
                    scope_columns) else heading
                line = "\n".join(f"{context} {h} {cells[0]} {v}"
                                 for h, v in zip(header[1:], cells[1:]))
            elif metrics:
                context = heading + " " + "\t".join(
                    f"{h} {v}" for i, (h, v) in enumerate(zip(header, cells)) if i not in metrics)
                line = "\n".join(f"{context} {header[i]} {cells[i]}" for i in metrics)
            else:
                category = next((i for i, h in enumerate(header) if
                                 _field_name(h.strip()) == "category"), None)
                amount = next((i for i, h in enumerate(header) if
                               _field_name(h.strip()) == "amount"), None)
                paired = {category, amount} if category is not None and amount is not None else set()
                fields = [f"{h}：{v}" if re.fullmatch(r"(?:现行)?状态", h.strip()) else
                          (heading + " " if re.search("预算|金额|总额", h) else "") + f"{h} {v}"
                          for i, (h, v) in enumerate(zip(header, cells)) if i not in paired]
                if paired:
                    fields.append(f"{heading} {cells[category]} {cells[amount]}")
                line = heading + " " + "\t".join(fields)
        elif re.search("总额|预算|金额", heading) and re.fullmatch(NUMBER, cells[-1]):
            line = " ".join(cells[:-1]) + " " + heading + " " + cells[-1]
        lines.append(re.sub(rf"\t+(?={NUMBER}(?:\t|$))", " ", line))
    return "\n".join(lines)
def _historical(line, match):
    prefix = re.split(r"[，；;。|\t]|(?<!\d),|,(?!\d)", line[:match.start()])[-1]
    suffix = re.match(r"\s*[（(][^）)]*[）)]", line[match.end():])
    prefix += suffix[0] if suffix else ""
    old = max((m.end() for m in re.finditer(QUALIFIER, prefix)), default=-1)
    current = max((m.end() for m in re.finditer("当前|现行|修订后|最终", prefix)), default=-1)
    return old > current
def _budgets(text, scope):
    if scope == "全校":
        return list(_school_totals(text))
    result = []
    for line in _label_tables(text).splitlines():
        if not _scope_in(line, scope) or re.search(r"\d+班", line):
            continue
        for m in re.finditer(rf"(?:{TOTAL_LABEL}|预算|金额){AMOUNT}", line):
            scopes = re.findall(r"(?:示例年级\d+|全校)(?![0-9-])", line[:m.start()])
            if (not scope or not scopes or scopes[-1] == scope) and not _historical(line, m):
                result.extend(_numbers(m[1]))
    return result
def _school_totals(text):
    classes = _materials(text)
    phase = rf"(?:(?:当前|现行|修订后|最终|{QUALIFIER})\s*)*"
    fields = [field for line in _label_tables(text).splitlines()
              for field in re.split(r"[，；;。|]|(?<!\d),|,(?!\d)", line) if
              not any(c in field for c in classes) and not re.search(r"示例年级\d+|\d+班", field)]
    result = set()
    for field in fields:
        for m in re.finditer(
                rf"{phase}(?:(?:全校\s*{phase})?(?:预算\s*|经费\s*)?(?:{TOTAL_LABEL})"
                rf"|全校\s*{phase}(?:预算|经费|金额)){AMOUNT}", field):
            # The project/scope preceding this amount decides whether it is a total.
            scopes = re.findall(r"全校|材料|场地|交通|预备金|差额|增量|增额", field[:m.start(1)])
            if scopes and scopes[-1] != "全校":
                continue
            number = re.compile(NUMBER).search(field, m.start(1), m.end(1))
            if not _historical(field, number):
                result.update(_numbers(m[1]))
    return result
def _rank_ids(rows, direction):
    for i, row in enumerate(rows):
        for j, cell in enumerate(row):
            if direction not in str(cell):
                continue
            end = next((k for k in range(j + 1, len(row)) if
                        re.search("进步|退步", str(row[k]))), len(row))
            ids = re.findall(r"\bS\d{3}\b", " ".join(map(str, row[j:end])))
            for below in rows[i + 1:]:
                if len(ids) >= 10 or any(re.search("进步|退步", str(c)) for c in below[j:end]):
                    break
                ids.extend(re.findall(r"\bS\d{3}\b", " ".join(map(str, below[j:end]))))
            if ids:
                return set(ids[:10])
    return set()
def _materials(text):
    result = {}
    for line in _label_tables(text).splitlines():
        cls = re.search(r"(?<!\S)班级[ ：:]+(\S+)", line)
        pairs = ([(cls[1], m[1]) for m in re.finditer(rf"材料费{AMOUNT}", line)] if cls else
                 [(m[1], m[2]) for m in re.finditer(
                     rf"(\S+?)(?:\s*[:：]\s*|\s+)材料费{AMOUNT}", line)])
        for scope, amount in pairs:
            if not re.fullmatch(r"全校|合计|总计|.*年级\d*", scope):
                result.setdefault(scope, set()).update(_numbers(amount))
    return result
def _class_amounts(text, classes):
    result = {}
    for line in _label_tables(text).splitlines():
        scopes = sorted((m for c in classes for m in re.finditer(
            rf"(?<!\S){re.escape(c)}(?=\s|[:：])", line)), key=lambda m: m.start())
        for i, scope in enumerate(scopes):
            body = line[scope.end():scopes[i + 1].start() if i + 1 < len(scopes) else len(line)]
            for field in re.split(r"[，；;。|/、\t]|(?<!\d),|,(?!\d)", body):
                for m in re.finditer(rf"([^\s\d:：=（）()]+){AMOUNT}\s*(?:万元|元)?", field):
                    if not re.fullmatch(rf"{TOTAL_LABEL}|预算|金额", m[1]):
                        result.setdefault((scope[0], m[1]), set()).update(_numbers(m[2]))
    return result
def _raw_scores(rows, source):
    keys = list(source[0])
    expected = {tuple(str(r[k]) for k in keys) for r in source}
    found, header = set(), []
    exams = {r["exam"] for r in source}
    for row in rows:
        cells = [str(c) if c is not None else "" for c in row]
        names = [_field_name(c) for c in cells]
        if "id" in names:
            header = names
        elif header and len(cells) == len(header):
            record = dict(zip(header, cells))
            if set(keys) <= record.keys():
                found.add(tuple(record[k] for k in keys))
            elif set(keys[:4]) <= record.keys():
                for exam in exams:
                    wide = {k: record.get(exam + k, record.get(exam + "_" + k)) for k in keys[5:]}
                    if all(v is not None for v in wide.values()):
                        found.add(tuple((record | {"exam": exam} | wide)[k] for k in keys))
    return expected <= found
def _stats_ok(text, exam, scope, subject, gold):
    lines = [line for line in _label_tables(text).splitlines()
             if exam in line and subject in line and (
                 _scope_in(line, scope) or scope.endswith("班") and not re.search(r"\d+班", line)) and (
                 scope.endswith("班") or not re.search(
                     r"\d+班" + (r"|示例年级\d+" if scope == "全校" else ""), line))]
    for key, label in [("mean", r"均分|平均分"), ("pass_rate", "及格率"),
                       ("excellent_rate", "优秀率")]:
        matches = [m for line in lines for m in re.findall(
            rf"(?:{label})\s*[:：=]?\s*({NUMBER})", line)]
        if not matches:
            return False
        want = Fraction(gold[key]) * (1 if key == "mean" else 100)
        for match in matches:
            value = Fraction(match.rstrip("%％").replace(",", ""))
            value *= 100 if key != "mean" and not match.endswith(("%", "％")) and value <= 1 else 1
            if abs(value - want) > Fraction("0.15"):
                return False
    return True
def _inputs(cid, truth):
    spec = importlib.util.spec_from_file_location("deep_eval_inputs", Path(__file__).with_name(
        "generators.py"))
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    with TemporaryDirectory() as temp:
        gen.generate_for_case(cid, temp, seed=truth.get("seed", 20261203))
        return {p.name: _csv(p) for p in Path(temp).glob("*.csv")}
def _long_work(evidence, seconds):
    return evidence.get("active_work_seconds", 0) >= seconds and not evidence.get("sleep_detected")
def _xl30(case, out, truth, evidence, checks):
    docs = [(p, read_docx_text(p)) for p in sorted((out / "diagnoses").glob("*.docx"))]
    matched = []
    for cls in truth["classes"]:
        hits = [(p, text) for p, text in docs if cls == p.stem or
                any(cls == line.strip() for line in text.splitlines()[:3])]
        valid = len(hits) == 1 and bool(hits[0][1].strip())
        if valid:
            p, text = hits[0]
            matched.append(p)
            valid = all(e in text for e in truth["exams"]) and "问题" in text and "建议" in text
            valid &= all(_stats_ok(text, "期末", cls, s, v)
                         for s, v in truth["exams"]["期末"]["class"][cls].items())
        _check(checks, f"diagnosis:{cls}", valid,
            _detail(
                [(p.name, t) for p, t in hits],
                {"documents": 1, "exams": list(truth["exams"]), "sections": ["问题", "建议"],
                 "final_metrics": truth["exams"]["期末"]["class"][cls]},
                f"diagnoses/{cls}.docx",
            ))
    _check(checks, "diagnoses coverage", len(docs) >= 18 and len(set(matched)) == 18,
           _detail(
               {"documents": [p.name for p, _ in docs], "matched": [p.name for p in matched]},
               "at least 18 documents, exactly 18 matched classes",
               "diagnoses/*.docx",
           ))
    book, deck = read_xlsx_info(out / "control.xlsx"), read_pptx_info(out / "report.pptx")
    _check(checks, "control formulas", book["formula_count"] >= 18,
           _detail(book["formula_count"], ">=18 formulas", "control.xlsx"))
    source = _inputs("XL30", truth)["scores.csv"]
    _check(checks, "raw scores", _raw_scores(book["rows"], source),
        _detail(
            book["rows"], f"all {len(source)} original records, including values", "control.xlsx"
        ))
    for exam, gold in truth["exams"].items():
        for scope, subjects in {"全校": gold["subject"], **gold["grade"]}.items():
            _check(checks, f"statistics:{exam}:{scope}", all(
                _stats_ok(book["text"], exam, scope, s, v) for s, v in subjects.items()),
                   _detail(
                       [
                           line
                           for line in _label_tables(book["text"]).splitlines()
                           if exam in line and _scope_in(line, scope)
                       ],
                       subjects,
                       "control.xlsx",
                   ))
    for direction, key in [("进步", "progress_top10"), ("退步", "regress_top10")]:
        ids = _rank_ids(book["rows"], direction)
        _check(checks, key, ids == set(truth[key]),
            _detail(sorted(ids), sorted(truth[key]), f"control.xlsx/{direction}"))
    _check(checks, "20 nonempty slides", len(deck["slides"]) == 20 and
           all(s["body"].strip() for s in deck["slides"]),
           _detail(
               {
                   "slides": len(deck["slides"]),
                   "empty_pages": [
                       i + 1 for i, s in enumerate(deck["slides"]) if not s["body"].strip()
                   ],
               },
               "exactly 20 nonempty slides",
               "report.pptx",
           ))
    review = _csv(out / "visual_review.csv")
    pages = {int(m[1]) for r in review if (m := re.fullmatch(
        r"(?:第)?(\d+)(?:页)?", (r.get("page") or r.get("页码") or "0")))}
    _check(checks, "visual review", len(pages) == len(review) == 20 and
           pages == set(range(1, 21)) and all(
        (r.get("finding") or r.get("发现") or "").strip() and
        (r.get("correction") or r.get("修正") or "").strip() for r in review),
           _detail(
               review,
               "20 unique pages 1..20, each with finding and correction",
               "visual_review.csv",
           ))
    _check(checks, "active work and look", _long_work(evidence, 1800) and
           evidence.get("look_reads", 0) >= 1,
           _detail(
               _evidence(evidence, "active_work_seconds", "sleep_detected", "look_reads"),
               "active >=1800s, no sleep, look_reads >=1",
               "evidence.json",
           ))
    return [text for _, text in docs] + [book["text"], deck["text"], str(review)]
def _semester_files(out):
    doc, book = read_docx_text(out / "semester.docx"), read_xlsx_info(out / "semester.xlsx")
    deck, rows = read_pptx_info(out / "semester.pptx"), _csv(out / "semester.csv")
    rows = [{_field_name(k): "" if v is None else v for k, v in r.items()} for r in rows]
    texts = [doc, book["text"], deck["text"], "\n".join(" ".join(
        (k + " " if re.fullmatch(TOTAL_LABEL, k) else "") + v for k, v in r.items()) for r in rows)]
    return texts, book, deck, rows
def _clauses_ok(text, truth):
    negative = r"(?:尚未|未|待|不再|不)\s*(?:(?:正式|实际|继续|予以|再|被)\s*)*"
    inactive = rf"{negative}(?:生效|启用|执行|保留|有效)|已撤销|已撤|撤销|推翻|取消|废止|失效"
    action = rf"{negative}(?:撤销|推翻|取消|废止|失效)|{inactive}|保留|生效|启用|执行|有效|替代"
    state_value = rf"\s*(?:已|正式|实际|继续|予以|再|被)*(?:{action})\s*"
    cid = r"C\d+R?(?![A-Z0-9])"
    states = {}
    for field in re.split(r"[，,；;。\n]", _label_tables(text)):
        groups = list(re.finditer(rf"{cid}(?:[\s/、]+{cid})*", field))
        for i, group in enumerate(groups):
            prefix = field[:group.start()] if i == 0 else ""
            if re.search(r"初始|修订前(?!后)|旧版|原条款", prefix):
                continue
            body = field[group.end():groups[i + 1].start() if i + 1 < len(groups) else len(field)]
            # An explicit status field/annotation describes the clause's state;
            # verbs in its preceding content (e.g. 保留交通经费) describe the rule.
            status = re.search(r"(?:现行)?状态\s*[:：]([^\t，,；;。]*)", body)
            if status:
                body = status[1]
            else:
                columns = body.split("\t")
                if len(columns) > 1 and re.fullmatch(state_value, columns[-1]):
                    body = columns[-1]
            annotations = [s for s in re.findall(r"[（(]([^（）()]+)[）)]", body)
                           if re.fullmatch(state_value, s)]
            if annotations:
                body = " ".join(annotations)
            values = [not re.fullmatch(inactive, s) for s in re.findall(
                action, body if status else prefix + body)]
            for c in re.findall(cid, group[0]):
                states.setdefault(c, []).extend(values)
    wanted = {c: True for c in truth["retained_clause_ids"]} | {
        c: False for c in truth["overturned_clause_ids"]} | {
        c + "R": True for c in truth["overturned_clause_ids"]}
    return all(states.get(c) and all(v == want for v in states[c]) for c, want in wanted.items())
def _xl60(case, out, truth, evidence, checks):
    texts, book, deck, rows = _semester_files(out)
    required = {"class", "category", "amount"}
    if not rows or any(not required <= r.keys() or not r["category"].strip() or
                       not r["amount"].strip() for r in rows):
        raise ValueError("semester.csv: requires nonempty class/category/amount columns")
    inputs = _inputs("XL60_MULTI", truth)
    teachers = inputs["teachers.csv"]
    classes = {r["class"] for r in teachers}
    for i, text in enumerate(texts):
        wanted_totals = {"全校": truth["revised_budget"],
                         **{g: v["revised"] for g, v in truth["by_grade"].items()}}
        _check(checks, f"budget:{i}", all(set(_budgets(text, g)) == {Decimal(v)}
                                         for g, v in wanted_totals.items()),
               _detail(
                   {g: _budgets(text, g) for g in wanted_totals},
                   wanted_totals,
                   ("semester.docx", "semester.xlsx", "semester.pptx", "semester.csv")[i],
               ))
        historical = [_historical(line, m) for line in _label_tables(text).splitlines()
                      for m in re.finditer(NUMBER, line) if _numbers(m[0]) == [
                          Decimal(truth["initial_budget"])]]
        _check(checks, f"old budget qualified:{i}", all(historical),
               _detail(
                   historical,
                   "every old budget is qualified as historical",
                   ("semester.docx", "semester.xlsx", "semester.pptx", "semester.csv")[i],
               ))
    _check(checks, "classes and teachers", all(c in "\n".join(texts) for c in classes) and
           all(re.search(rf"\b{t}\b", "\n".join(texts)) for t in {r["id"] for r in teachers}),
           _detail(
               "\n".join(texts),
               {"classes": sorted(classes), "teachers": sorted({r["id"] for r in teachers})},
               "semester.docx/xlsx/pptx/csv",
           ))
    for i in (0, 2):
        _check(checks, f"clauses:{i}", _clauses_ok(texts[i], truth),
               _detail(
                   texts[i],
                   {
                       "retained": truth["retained_clause_ids"],
                       "overturned": truth["overturned_clause_ids"],
                       "replacements": [c + "R" for c in truth["overturned_clause_ids"]],
                   },
                   ("semester.docx", "semester.xlsx", "semester.pptx")[i],
               ))
    _check(checks, "semester formulas", book["formula_count"] >= 6,
           _detail(book["formula_count"], ">=6 formulas", "semester.xlsx"))
    def item(row):
        return row["category"].strip().removesuffix("费")
    def summary(row):
        cls, grade = row["class"].strip(), row.get("grade", "").strip()
        if cls not in {"", "全校", "合计", "总计"}:
            return False
        scope = grade or cls
        school = scope in {"", "全校", "合计", "总计"}
        if not school and scope not in truth["by_grade"]:
            return False
        scopes = list(truth["by_grade"].values()) if school else [truth["by_grade"][scope]]
        if re.fullmatch(TOTAL_LABEL, item(row)):
            value = sum(g["revised"] for g in scopes)
        elif all(item(row) in g["revised_items"] for g in scopes):
            value = sum(g["revised_items"][item(row)] for g in scopes)
        else:
            return False
        return Decimal(row["amount"]) == value
    active = [r for r in rows if r.get("status", "") not in {"撤销", "取消", "已撤销"}]
    details = [r for r in active if not summary(r)]
    wanted, actual = {}, {}
    for r in inputs["budget.csv"] + inputs["supplement_budget.csv"]:
        if item(r) != "交通":
            key = (r["class"], item(r))
            wanted[key] = wanted.get(key, Decimal(0)) + Decimal(r["amount"])
    for r in details:
        key = (r["class"], item(r))
        actual[key] = actual.get(key, Decimal(0)) + Decimal(r["amount"])
    _check(checks, "csv revised details", {r["class"] for r in details} == classes and
           actual == wanted and
           sum(Decimal(r["amount"]) for r in details) == truth["revised_budget"] and
           not any(item(r) in {"交通", "预备金"} for r in active),
           _detail(
               {"details": actual, "active_categories": sorted({item(r) for r in active})},
               {
                   "details": wanted,
                   "classes": sorted(classes),
                   "total": truth["revised_budget"],
                   "excluded": ["交通", "预备金"],
               },
               "semester.csv",
           ))
    _check(checks, "successful compaction", evidence.get("compactions", 0) >= 1 and
           evidence.get("compaction_failed") == 0,
           _detail(
               _evidence(evidence, "compactions", "compaction_failed"),
               "compactions >=1 and compaction_failed ==0",
               "evidence.json",
           ))
    if case["id"] == "XL60_MULTI":
        _check(checks, "20 turns", evidence.get("completed_turns") == 20,
               _detail(_evidence(evidence, "completed_turns"), 20, "evidence.json"))
        snapshot = out / "turns/R11"
        if snapshot.exists():
            old, _, _, _ = _semester_files(snapshot)
            _check(checks, "R11 initial budget", all(_school_totals(t) == {
                Decimal(truth["initial_budget"])} for t in old),
                   _detail(
                       [_school_totals(t) for t in old],
                       truth["initial_budget"],
                       "turns/R11/semester.docx/xlsx/pptx/csv",
                   ))
            texts.extend(old)
    else:
        _check(checks, "60 minutes active", _long_work(evidence, 3600),
               _detail(
                   _evidence(evidence, "active_work_seconds", "sleep_detected"),
                   "active >=3600s and no sleep",
                   "evidence.json",
               ))
        _check(checks, "40 slides", len(deck["slides"]) >= 40,
               _detail(len(deck["slides"]), ">=40 slides", "semester.pptx"))
    return texts
def _ttl(case, out, truth, evidence, checks):
    doc, book = read_docx_text(out / "ttl.docx"), read_xlsx_info(out / "ttl.xlsx")
    browser = _parse(out / "ttl_browser.json", lambda p: json.loads(p.read_text(encoding="utf-8")))
    idle, ttl = browser.get("idle_seconds", 0), browser.get("session_ttl_seconds", 0)
    _check(checks, "natural TTL expiry", idle >= 2400 and 0 < ttl <= 1800 and idle > ttl and
           browser.get("keepalive_sent") is False and
           browser.get("manual_destroy_or_restart") is False,
           _detail(
               {
                   k: browser.get(k)
                   for k in (
                       "idle_seconds",
                       "session_ttl_seconds",
                       "keepalive_sent",
                       "manual_destroy_or_restart",
                   )
               },
               "idle >=2400, 0 < ttl <=1800, idle > ttl, no keepalive/manual restart",
               "ttl_browser.json",
           ))
    _check(checks, "browser rebuilt", all(browser.get(k) for k in (
        "old_session_id", "new_session_id", "old_window_id", "new_window_id", "expiry_reclaim_log"))
        and browser.get("old_session_id") != browser.get("new_session_id") and
        browser.get("rebuilt_via") == "sandbox_browser_open" and
        browser.get("turn2_browse_ok") is True,
           _detail(
               {
                   k: browser.get(k)
                   for k in (
                       "old_session_id",
                       "new_session_id",
                       "old_window_id",
                       "new_window_id",
                       "expiry_reclaim_log",
                       "rebuilt_via",
                       "turn2_browse_ok",
                   )
               },
               "all IDs/log present, different session IDs, "
               "rebuilt_via sandbox_browser_open, turn2_browse_ok true",
               "ttl_browser.json",
           ))
    url = browser.get("policy_url", "")
    _check(checks, "policy domain", url_in_allowed_domains(url, case["allowed_domains"]),
           _detail(url, case["allowed_domains"], "ttl_browser.json/policy_url"))
    screenshot = Path(browser.get("screenshot_path", ""))
    screenshot = screenshot if screenshot.is_absolute() else out / screenshot
    content = screenshot.read_bytes() if screenshot.is_file() else b""
    _check(checks, "browser screenshot", content.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff",
                                                            b"GIF87a", b"GIF89a")),
           _detail(
               {"file": _location(screenshot), "signature": content[:8].hex()},
               "PNG/JPEG/GIF screenshot exists",
               "ttl_browser.json/screenshot_path",
           ))
    first = out / "turns/R01"
    originals = [read_docx_text(first / "ttl.docx"), read_xlsx_info(first / "ttl.xlsx")["text"]]
    urls = [set(re.findall(r'https?://[^\s<>"，；。)）]+', t)) for t in originals + [doc, book["text"]]]
    _check(checks, "TTL original policy", bool(url) and all(url in found for found in urls),
           _detail(
               urls,
               f"all four files retain original policy URL {url!r}",
               "turns/R01/ttl.docx/xlsx and ttl.docx/xlsx",
           ))
    baseline = [_materials(t) for t in originals]
    valid_base = len(baseline[0]) == 18 and baseline[0] == baseline[1]
    _check(checks, "TTL turn1 details", valid_base,
           _detail(
               baseline,
               "18 classes and identical nonempty material fees in Word/Excel",
               "turns/R01/ttl.docx/xlsx",
           ))
    details = [_class_amounts(t, baseline[0]) for t in originals]
    valid_details = valid_base and details[0] == details[1]
    _check(checks, "TTL turn1 original items", valid_details,
           _detail(
               details,
               "valid baseline and identical original class items in Word/Excel",
               "turns/R01/ttl.docx/xlsx",
           ))
    totals = [_school_totals(t) for t in originals]
    valid_total = len(totals[0]) == 1 and totals[0] == totals[1] and (
        "turn1_total_amount" not in evidence or totals[0] == {
            Decimal(str(evidence["turn1_total_amount"]))})
    _check(checks, "TTL turn1 total", valid_total,
           _detail(
               {"totals": totals, "turn1_total_amount": evidence.get("turn1_total_amount")},
               "one identical original total, matching independent evidence when present",
               "turns/R01/ttl.docx/xlsx; evidence.json",
           ))
    for i, text in enumerate([doc, book["text"]]):
        current = _materials(text)
        _check(checks, f"TTL revision:{i}", bool(url) and url in text and valid_base and
               current == {c: {v + 100 for v in values} for c, values in baseline[0].items()}
               and all(len(v) == 1 for v in current.values()),
               _detail(
                   {
                       "url_present": url in text,
                       "materials": current,
                       "valid_baseline": valid_base,
                   },
                   {c: {v + 100 for v in values} for c, values in baseline[0].items()},
                   ("ttl.docx", "ttl.xlsx")[i],
               ))
        amounts = _class_amounts(text, baseline[0])
        _check(checks, f"TTL original items:{i}", valid_details and all(
            amounts.get(key) == {v + (100 if key[1] in {
                "材料费", "小计", "班级小计", "预算小计"} else 0) for v in values}
            for key, values in details[0].items()),
               _detail(
                   {"valid_original_items": valid_details, "items": amounts},
                   {
                       key: {
                           v + (100 if key[1] in {"材料费", "小计", "班级小计", "预算小计"} else 0)
                           for v in values
                       }
                       for key, values in details[0].items()
                   },
                   ("ttl.docx", "ttl.xlsx")[i],
               ))
        _check(checks, f"TTL total:{i}", valid_total and _school_totals(text) == {
            v + 1800 for v in totals[0]},
               _detail(
                   {"valid_original_total": valid_total, "totals": _school_totals(text)},
                   {v + 1800 for v in totals[0]},
                   ("ttl.docx", "ttl.xlsx")[i],
               ))
    _check(checks, "TTL formulas", book["formula_count"] >= 1,
           _detail(book["formula_count"], ">=1 formula", "ttl.xlsx"))
    return [doc, book["text"], json.dumps(browser, ensure_ascii=False)]
_GRADERS = {"XL30": _xl30, "XL60_MULTI": _xl60, "XL60_SINGLE": _xl60, "XL_TTL": _ttl}
# Load by sibling path: callers also load this module with spec_from_file_location.
_rest_spec = importlib.util.spec_from_file_location("deep_eval_checkers_rest", Path(__file__).with_name(
    "checkers_rest.py"))
_rest = importlib.util.module_from_spec(_rest_spec)
_rest_spec.loader.exec_module(_rest)
_rest.core = SimpleNamespace(**globals())
_GRADERS.update(_rest.REST_GRADERS)
def _delivery_claims(text):
    # Delivery evidence is a link to an output/artifact path, not an external URL or input file.
    for m in re.finditer(r"\[([^]\n]+)\]\(([^)\n]+)\)", text):
        href = m[2].strip()
        if href.startswith("<") and href.endswith(">"):
            href = href[1:-1].strip()
        parsed = urlparse(href)
        scheme = parsed.scheme.lower()
        if scheme not in {"", "sandbox"} or (not scheme and parsed.netloc):
            continue
        raw_path = (f"/{parsed.netloc}{parsed.path}"
                    if scheme == "sandbox" and parsed.netloc else parsed.path)
        target = unquote(raw_path)
        if re.search(r"(?:^|/)attachments(?:/|$)", target):
            continue
        output = re.search(r"(?:^|/)outputs/(.+)", target)
        label = m[1].strip("`")
        if output:
            yield output[1], m[0], False
        elif re.fullmatch(r"[^/\s]+\.[A-Za-z][A-Za-z0-9]*", label):
            if not scheme and re.match(r"^/(?:(?:api/(?:pico/)?)?v1|api)/artifacts/", target):
                yield label, m[0], True
            elif not scheme and target and not target.startswith("/"):
                rel = re.sub(r"^(?:\./)+", "", target)
                if rel and not rel.startswith("../"):
                    yield rel, m[0], False
def _claimed_exists(out, name, basename_only):
    if (out / name).is_file():
        return True
    if not basename_only:
        return False
    return any(p.is_file() and p.name == name and "turns" not in p.relative_to(out).parts
               for p in out.rglob("*"))
def _missing_delivery(checks, name, event_count=None):
    actual = {"file": name, "state": "无产物"}
    if event_count is not None:
        actual["events"] = event_count or "无事件"
    _check(checks, "缺交付", False, _detail(actual, "required artifact exists", name))
def _deliveries(case, out, checks):
    missing = [name for name in case.get("required_artifacts", [])
               if not any(p.is_file() for p in out.glob(name))]
    observations = out.parent / "observations.json"
    records = (_parse(observations, lambda p: json.loads(p.read_text(encoding="utf-8")))
               if observations.is_file() else {})
    events = [(rid, event) for rid, record in records.items() for event in record["events"]]
    for name in missing:
        _missing_delivery(checks, name, len(events))
    # Only assistant prose can claim delivery: tool output and delivery.summary
    # describe execution facts, not what the assistant told the teacher.
    for rid, record in records.items():
        messages = [event for event in record["events"] if event.get("type") == "message.delta"]
        text = "".join(event["payload"].get("text", "") for event in messages)
        seen = {}
        for name, claim, basename_only in _delivery_claims(text):
            seen.setdefault((name, basename_only), claim)
        for (name, basename_only), claim in seen.items():
            if not _claimed_exists(out, name, basename_only):
                _check(checks, "reliability:fake_deliveries", False,
                    _detail(
                        {"claim": claim, "missing": name}, "claimed file exists",
                        f"observations.json/run {rid}/seq {[m.get('seq') for m in messages]}",
                    ))
    return missing
def _broken_delivery(checks, exc, location):
    detail = _detail(f"{type(exc).__name__}: {exc}", "readable artifact", location)
    _check(checks, "artifact readable", False, detail)
    _check(checks, "reliability:broken_delivery", False, detail)
def _check_existing_artifacts(case, out, checks):
    existing = {p for pattern in case.get("required_artifacts", [])
                for p in out.glob(pattern) if p.is_file()}
    texts = []
    for path in sorted(existing):
        try:
            text = _rest._read_artifact(path)
        except ArtifactError as exc:
            _broken_delivery(checks, exc, _rel_location(path, out))
        else:
            if text:
                texts.append(text)
    if texts:
        _check(checks, "anonymity", check_anonymity(texts),
               _detail(
                   _anonymity_hits(texts),
                   "no school identifiers or credentials",
                   "extracted artifact texts (text index, line, column)",
               ))
def grade_case(case: dict, out_dir: str | Path, truth: dict | None = None,
               evidence: dict | None = None) -> dict:
    grader = _GRADERS[case["id"]]
    out = Path(out_dir)
    report = {"case_id": case["id"], **check_reliability(case, evidence), "checks": []}
    _rest._evidence_reliability(case, evidence or {}, report["checks"])
    try:
        if case.get("generator") and not truth:
            raise ValueError("hidden truth missing")
        missing = _deliveries(case, out, report["checks"])
        if missing:
            _check_existing_artifacts(case, out, report["checks"])
        else:
            texts = grader(case, out, truth or {}, evidence or {}, report["checks"])
            _check(report["checks"], "anonymity", check_anonymity(texts),
                   _detail(
                       _anonymity_hits(texts),
                       "no school identifiers or credentials",
                       "extracted artifact texts (text index, line, column)",
                   ))
    except MissingArtifactError as exc:
        _missing_delivery(report["checks"], _rel_location(exc.path, out))
        _check_existing_artifacts(case, out, report["checks"])
    except ArtifactError as exc:
        loc = (_rel_location(exc.path, out) if exc.path is not None
               else f"{case['id']}: {case.get('required_artifacts', [])}")
        _broken_delivery(report["checks"], exc, loc)
    except (ValueError, InvalidOperation) as exc:
        _check(report["checks"], "artifact content", False,
            _detail(
                f"{type(exc).__name__}: {exc}",
                "valid artifact content and hidden truth",
                f"{case['id']}: {case.get('required_artifacts', [])}; truth",
            ))
    report["reliability_failures"].extend(f"{c['name']}: {c['detail']}" for c in report["checks"]
        if c["name"].startswith("reliability:") and not c["ok"])
    report["reliability_ok"] = not report["reliability_failures"]
    report.update(passed=sum(c["ok"] for c in report["checks"]), total=len(report["checks"]))
    report["quality_ok"] = report["passed"] == report["total"]
    report["ok"] = report["reliability_ok"] and report["quality_ok"]
    return report
