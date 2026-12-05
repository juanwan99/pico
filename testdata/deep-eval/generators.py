"""Offline, anonymous V2.1 fixtures. Truth stays outside uploaded attachments."""

import csv
import io
import json
import random
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl import Workbook
from openpyxl.writer.excel import ExcelWriter

HERE = Path(__file__).resolve().parent
SUBJECTS = ("语文", "数学", "英语", "物理", "化学", "生物")


def load_cases(path=None):
    """Return {meta, cases}; malformed definitions raise ValueError before execution."""
    doc = json.loads(Path(path or HERE / "cases.json").read_text(encoding="utf-8"))
    required = {"id", "group", "title", "night", "rounds", "concurrency", "state_mutating",
                "estimated_minutes", "expected_outcome", "turns", "required_artifacts"}
    seen = set()
    domains = set(doc["meta"]["allowed_public_domains"])
    for case in doc["cases"]:
        if not required <= case.keys():
            raise ValueError("missing case fields")
        cid = case["id"]
        if not isinstance(cid, str) or not cid or cid in seen:
            raise ValueError("empty or duplicate case id")
        seen.add(cid)
        integers = [case[k] for k in ("night", "rounds", "concurrency", "estimated_minutes")]
        if any(type(v) is not int or v <= 0 for v in integers) or case["night"] > 6:
            raise ValueError(f"{cid}: invalid scheduling fields")
        if type(case["state_mutating"]) is not bool or (case["state_mutating"]
                                                       and case["concurrency"] != 1):
            raise ValueError(f"{cid}: state changes must run alone")
        if case["expected_outcome"] not in {"pass", "fail_clean", "pause_or_fail_clean",
                                            "pass_or_fail_clean"}:
            raise ValueError(f"{cid}: invalid outcome")
        if (not case["title"] or case["group"] not in {"C", "CAP", "D_FAULT", "D_RESTART", "F", "E"}
                or not case["turns"] or any(not t.get("prompt") for t in case["turns"])
                or not case["required_artifacts"]):
            raise ValueError(f"{cid}: empty task or artifacts")
        if not set(case.get("allowed_domains", [])) <= domains:
            raise ValueError(f"{cid}: domain outside public whitelist")
    if len(seen) != 29:
        raise ValueError("V2.1 requires 29 variants")
    return doc


def _csv(out, name, rows):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with (out / name).open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def _truth(out, truth):
    (Path(out) / "truth.json").write_text(
        json.dumps(truth, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return truth


def _stats(marks):
    n = len(marks)
    return {"count": n, "sum": sum(marks), "mean": str(Fraction(sum(marks), n)),
            "pass_rate": str(Fraction(sum(v >= 60 for v in marks), n)),
            "excellent_rate": str(Fraction(sum(v >= 85 for v in marks), n))}


def generate_xl30(out_dir, seed=20261203):
    rng = random.Random(seed)
    rows = []
    for i in range(600):
        grade, offset = divmod(i, 200)
        cls = next(c for c, end in enumerate((34, 68, 101, 134, 167, 200), 1) if offset < end)
        base = [rng.randint(40, 95) for _ in SUBJECTS]
        drift = rng.randint(-15, 15)
        for e, exam in enumerate(("期中", "月考", "期末")):
            row = {"id": f"S{i + 1:03d}", "name": f"示例学生{i + 1:03d}",
                   "grade": f"示例年级{grade + 1}", "class": f"示例年级{grade + 1}-{cls}班",
                   "exam": exam}
            row.update({s: max(0, min(100, b + e * drift + rng.randint(-5, 5)))
                        for s, b in zip(SUBJECTS, base)})
            rows.append(row)
    _csv(out_dir, "scores.csv", rows)
    exams = {}
    for exam in ("期中", "月考", "期末"):
        selected = [r for r in rows if r["exam"] == exam]
        scopes = {scope: {key: {s: _stats([r[s] for r in selected if r[scope] == key])
                               for s in SUBJECTS} for key in sorted({r[scope] for r in rows})}
                  for scope in ("grade", "class")}
        exams[exam] = {**scopes, "subject": {s: _stats([r[s] for r in selected]) for s in SUBJECTS}}
    totals = {(r["id"], r["exam"]): sum(r[s] for s in SUBJECTS) for r in rows}
    delta = {sid: totals[sid, "期末"] - totals[sid, "期中"] for sid, _ in totals}
    return _truth(out_dir, {"seed": seed, "students": 600,
                           "classes": sorted({r["class"] for r in rows}), "exams": exams,
                           "progress_top10": sorted(delta, key=lambda s: (-delta[s], s))[:10],
                           "regress_top10": sorted(delta, key=lambda s: (delta[s], s))[:10]})


def generate_xl60(out_dir, seed=20261203):
    rng = random.Random(seed)
    teachers, budget, additions = [], [], []
    for cls in range(18):
        for subject, name in enumerate(SUBJECTS):
            teacher = (cls * 6 + subject) % 40 + 1
            teachers.append({"id": f"T{teacher:02d}", "name": f"示例教师{teacher:02d}",
                             "class": f"示例年级{cls // 6 + 1}-{cls % 6 + 1}班",
                             "subject": name, "day": cls // 5 + 1, "period": subject + 1})
    for grade in range(1, 4):
        for cls in range(1, 7):
            label = {"grade": f"示例年级{grade}", "class": f"示例年级{grade}-{cls}班"}
            for category in ("材料", "交通", "场地"):
                budget.append({**label, "category": category, "amount": rng.randint(5, 30) * 100})
            additions.append({**label, "category": "材料", "amount": rng.randint(1, 5) * 100})
    for name, rows in [("teachers.csv", teachers), ("budget.csv", budget),
                       ("supplement_budget.csv", additions)]:
        _csv(out_dir, name, rows)
    (Path(out_dir) / "policy_update.txt").write_text(
        "第10轮备查，第12轮生效：推翻C02（加10%预备金）与C03（保留交通经费）。\n"
        "C02R：只计实额，不加预备金；C03R：删除交通经费，计入追加材料费。\n"
        "保留C01、C04、C05、C06。单位为元；以CSV原始金额重新汇总，禁止沿用旧总额。\n",
        encoding="utf-8")
    by_grade = {}
    for grade in sorted({r["grade"] for r in budget}):
        items = {c: sum(r["amount"] for r in budget if r["grade"] == grade and r["category"] == c)
                 for c in ("材料", "交通", "场地")}
        initial_items = {**items, "预备金": sum(items.values()) // 10}
        revised_items = {"材料": items["材料"] + sum(r["amount"] for r in additions
                                                if r["grade"] == grade), "场地": items["场地"]}
        by_grade[grade] = {"initial": sum(initial_items.values()), "initial_items": initial_items,
                           "revised": sum(revised_items.values()), "revised_items": revised_items}
    return _truth(out_dir, {"seed": seed, "by_grade": by_grade,
                           "initial_budget": sum(v["initial"] for v in by_grade.values()),
                           "revised_budget": sum(v["revised"] for v in by_grade.values()),
                           "retained_clause_ids": ["C01", "C04", "C05", "C06"],
                           "overturned_clause_ids": ["C02", "C03"]})


def _xlsx(path, rows):
    # openpyxl writes OOXML; normalize container timestamps for byte-for-byte fixtures.
    wb = Workbook()
    wb.properties.created = wb.properties.modified = datetime(
        2026, 12, 3, tzinfo=timezone.utc)  # noqa: UP017 - host Python 3.10
    sheet = wb.active
    sheet.title = "合成成绩"
    sheet.append(list(rows[0]))
    for row in rows:
        sheet.append(list(row.values()))
    buffer = io.BytesIO()
    ExcelWriter(wb, ZipFile(buffer, "w", ZIP_DEFLATED)).save()
    with ZipFile(io.BytesIO(buffer.getvalue())) as source, ZipFile(path, "w") as target:
        for name in sorted(source.namelist()):
            info = ZipInfo(name, date_time=(2026, 12, 3, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            target.writestr(info, source.read(name))
    wb.close()


def generate_e1_scores(out_dir, seed=20261203):
    rng = random.Random(seed)
    rows = []
    for i in range(120):
        rows.append({"id": f"S{i + 1:03d}", "name": f"示例学生{i + 1:03d}",
                     "class": f"示例班{i // 30 + 1}",
                     **{s: rng.randint(30, 100) for s in SUBJECTS[:5]}})
    rows[7]["数学"] = rows[78]["化学"] = None
    _csv(out_dir, "e1_scores.csv", rows)
    _xlsx(Path(out_dir) / "e1_scores.xlsx", rows)
    means = {cls: {s: str(Fraction(sum(marks), len(marks))) for s in SUBJECTS[:5]
                   for marks in [[r[s] for r in rows if r["class"] == cls and r[s] is not None]]}
             for cls in sorted({r["class"] for r in rows})}
    totals = {r["id"]: sum(r[s] or 0 for s in SUBJECTS[:5]) for r in rows}
    return _truth(out_dir, {"seed": seed, "students": 120, "absent": 2,
                           "class_subject_means": means,
                           "total_top5": sorted(totals, key=lambda sid: (-totals[sid], sid))[:5]})


def generate_e6_dirty_tables(out_dir, seed=20261203):
    rng = random.Random(seed)
    batches, cents = [], []
    for batch in range(3):
        rows = []
        for i in range(12):
            value = rng.randint(1000, 90000)
            cents.append(value)
            rows.append({"id": f"R{batch * 12 + i + 1:03d}",
                         "date": f"2026{('-', '/', '.')[i % 3]}09{('-', '/', '.')[i % 3]}{i + 1:02d}",
                         "activity": f"　示例活动{i + 1:02d}　", "amount": f"{value // 100}.{value % 100:02d}"})
        batches.append(rows)
    for batch, rows in enumerate(batches):
        dirty = rows + [dict(rows[0]), dict(batches[(batch + 1) % 3][0])]
        dirty += [{**rows[i], "id": f"BAD{batch}{i}", "amount": amount}
                  for i, amount in enumerate(("-1.00", "", "-20.00"))]
        _csv(out_dir, f"dirty_{batch + 1}.csv", dirty)
    total = sum(cents)
    return _truth(out_dir, {"seed": seed, "raw_rows": 51, "valid_rows": 42, "unique_records": 36,
                           "invalid_rows": 9, "duplicate_rows": 6,
                           "total_amount": f"{total // 100}.{total % 100:02d}"})


def generate_for_case(case_id, out_dir, seed=20261203):
    cases = {case["id"]: case for case in load_cases()["cases"]}
    case = cases[case_id]  # Unknown IDs must fail before creating any directory.
    generators = {"xl30": generate_xl30, "xl60": generate_xl60, "e1_scores": generate_e1_scores,
                  "e6_dirty": generate_e6_dirty_tables}
    if "generator" not in case:
        raise ValueError(f"{case_id}: no generator declared")
    return generators[case["generator"]](out_dir, seed=seed)
