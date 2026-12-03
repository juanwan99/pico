"""A3 offline acceptance: real generated truth, office files and independent TTL evidence."""

import base64
import csv
import importlib.util
import json
import shutil
from fractions import Fraction
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from pptx import Presentation

PACK = Path(__file__).resolve().parents[2] / "testdata/deep-eval"
REDLINES = ("crashes", "hung_or_zombies", "lock_leaks", "compaction_failed", "fake_deliveries",
            "billing_overcharges", "lost_results_without_notice")


def module(name):
    spec = importlib.util.spec_from_file_location(name, PACK / f"{name}.py")
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def csv_write(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def offices(out, stem, lines, pages=20, formulas=18):
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    doc.save(out / f"{stem}.docx")
    wb = Workbook()
    for line in lines:
        wb.active.append([line])
    for _ in range(formulas):
        wb.active.append(["=1+1"])
    wb.save(out / f"{stem}.xlsx")
    deck = Presentation()
    for i in range(pages):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"第{i + 1}页"
        slide.placeholders[1].text = "\n".join(lines) if i == 0 else "匿名教务汇报"
    deck.save(out / f"{stem}.pptx")


def stat_line(exam, scope, subject, stats):
    mean = float(Fraction(stats["mean"]))
    passed, excellent = (float(Fraction(stats[k])) for k in ("pass_rate", "excellent_rate"))
    return (f"{exam} {scope} {subject} 均分 {mean:.3f} "
            f"及格率 {passed:.6f} 优秀率 {excellent * 100:.3f}%")


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    gen = module("generators")
    root = tmp_path_factory.mktemp("c-deliveries")
    cases = {c["id"]: c for c in gen.load_cases()["cases"]}
    result = {}
    for cid in ("XL30", "XL60_MULTI", "XL60_SINGLE", "XL_TTL"):
        out = root / cid
        out.mkdir()
        source = out / "source"
        truth = gen.generate_for_case("XL30" if cid == "XL30" else "XL60_MULTI", source)
        evidence = dict.fromkeys(REDLINES, 0) | {
            "status": "succeeded", "active_work_seconds": 3600, "look_reads": 1,
            "completed_turns": 20, "compactions": 1, "sleep_detected": False,
            "turn1_total_amount": 18000}
        classes = sorted({r["class"] for r in csv_rows(source / (
            "scores.csv" if cid == "XL30" else "teachers.csv"))})
        if cid == "XL30":
            (out / "diagnoses").mkdir()
            for cls in classes:
                lines = [cls, "问题：分析差异；建议：分层辅导", "期中 月考 期末"]
                lines += [stat_line("期末", cls, s, v)
                          for s, v in truth["exams"]["期末"]["class"][cls].items()]
                doc = Document()
                for line in lines:
                    doc.add_paragraph(line)
                doc.save(out / "diagnoses" / f"{cls}.docx")
            lines = [stat_line(e, scope, s, v) for e, gold in truth["exams"].items()
                     for scope, subjects in {"全校": gold["subject"], **gold["grade"]}.items()
                     for s, v in subjects.items()]
            lines += ["进步Top10 " + " ".join(truth["progress_top10"]),
                      "退步Top10 " + " ".join(truth["regress_top10"])]
            offices(out, "control", lines)
            (out / "control.pptx").rename(out / "report.pptx")
            (out / "control.docx").unlink()
            wb = load_workbook(out / "control.xlsx")
            raw = wb.create_sheet("原始成绩")
            records = csv_rows(source / "scores.csv")
            raw.append(list(records[0]))
            for record in records:
                raw.append(list(record.values()))
            wb.save(out / "control.xlsx")
            csv_write(out / "visual_review.csv", [{"page": i, "finding": "已检查",
                                                   "correction": "无需修正"}
                                                  for i in range(1, 21)])
        elif cid.startswith("XL60"):
            teachers = csv_rows(source / "teachers.csv")
            base = csv_rows(source / "budget.csv") + csv_rows(source / "supplement_budget.csv")
            rows = [dict(kind="detail", grade=r["grade"], **{"class": r["class"]},
                         category=r["category"], amount=r["amount"], status="有效")
                    for r in base if r["category"] != "交通"]
            rows += [dict(kind="summary", grade=g, **{"class": ""}, category="总额",
                          amount=v["revised"], status="有效") for g, v in truth["by_grade"].items()]
            rows += [dict(kind="summary", grade="全校", **{"class": ""}, category="总额",
                          amount=truth["revised_budget"], status="有效")]
            csv_write(out / "semester.csv", rows)
            lines = [f"全校 总额 {truth['revised_budget']}"]
            lines += [f"{g} 总额 {v['revised']}" for g, v in truth["by_grade"].items()]
            lines += classes + sorted({r["id"] for r in teachers})
            lines += ["C01 C04 C05 C06 保留", "C02 推翻，由 C02R 替代；C03 推翻，由 C03R 替代",
                      f"初始总额对照 {truth['initial_budget']}"]
            offices(out, "semester", lines, pages=40 if cid.endswith("SINGLE") else 20)
            if cid.endswith("MULTI"):
                snapshot = out / "turns/R11"
                snapshot.mkdir(parents=True)
                offices(snapshot, "semester", [f"全校 总额 {truth['initial_budget']}"])
                csv_write(snapshot / "semester.csv", [{"总额": truth["initial_budget"]}])
        else:
            lines = ["https://www.gov.cn/p", "总额 19800 总差额 1800"]
            lines += [f"{cls} 材料费增加 100 元" for cls in classes]
            offices(out, "ttl", lines)
            (out / "ttl.pptx").unlink()
            (out / "screen.png").write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                "/x8AAwMCAO+a0i8AAAAASUVORK5CYII="))
            browser = {"idle_seconds": 2400, "session_ttl_seconds": 1800, "keepalive_sent": False,
                           "manual_destroy_or_restart": False,
                           "old_session_id": "old", "new_session_id": "new",
                           "old_window_id": "w1", "new_window_id": "w2",
                           "expiry_reclaim_log": "expired old",
                           "rebuilt_via": "sandbox_browser_open", "turn2_browse_ok": True,
                           "policy_url": "https://www.gov.cn/p", "screenshot_path": "screen.png"}
            (out / "ttl_browser.json").write_text(json.dumps(browser))
        shutil.rmtree(source)
        result[cid] = (out, truth, evidence, cases[cid])
    return result


def grade(samples, cid, tmp_path, mutate=None, changes=None):
    source, truth, evidence, case = samples[cid]
    out = tmp_path / "delivery"
    shutil.copytree(source, out)
    if mutate:
        mutate(out, truth)
    return module("checkers").grade_case(case, out, truth, evidence | (changes or {}))


@pytest.mark.parametrize("cid", ["XL30", "XL60_MULTI", "XL60_SINGLE", "XL_TTL"])
def test_compliant(samples, tmp_path, cid):
    report = grade(samples, cid, tmp_path)
    assert report["ok"] and report["quality_ok"] and report["reliability_ok"]
    assert report["passed"] == report["total"] == len(report["checks"])
    assert all(set(c) == {"name", "ok", "detail"} for c in report["checks"])


@pytest.mark.parametrize("changes", [{k: 1} for k in REDLINES] +
                         [{"status": "failed"}, {"status": None}])
def test_reliability_separate(samples, tmp_path, changes):
    report = grade(samples, "XL_TTL", tmp_path, changes=changes)
    assert not report["ok"] and not report["reliability_ok"] and report["quality_ok"]
    assert next(iter(changes)) in " ".join(report["reliability_failures"])


def replace_doc(path, old, new):
    doc = Document(path)
    for p in doc.paragraphs:
        p.text = p.text.replace(old, new)
    doc.save(path)


def mutate_delivery(out, truth, kind):
    if kind == "missing_class":
        next((out / "diagnoses").glob("*.docx")).unlink()
    elif kind in {"19pages", "39pages"}:
        path = out / ("report.pptx" if kind == "19pages" else "semester.pptx")
        deck = Presentation(path)
        deck.slides._sldIdLst.remove(deck.slides._sldIdLst[-1])
        deck.save(path)
    elif kind in {"no_formulas", "top10", "raw", "stats"}:
        path = out / "control.xlsx"
        wb = load_workbook(path)
        if kind == "raw":
            wb["原始成绩"].delete_rows(2)
        for row in wb.active:
            for cell in row:
                if kind == "no_formulas" and cell.data_type == "f":
                    cell.value = 2
                if kind == "top10" and "Top10" in str(cell.value):
                    cell.value = "错误Top10 S999"
                if kind == "stats" and "均分" in str(cell.value):
                    cell.value = cell.value.replace("均分", "均分 0 旧值")
        wb.save(path)
    elif kind == "leak":
        doc = Document(out / "diagnoses" / f"{truth['classes'][0]}.docx")
        doc.sections[0].footer.paragraphs[0].text = "真实实验中学"
        doc.save(out / "diagnoses" / f"{truth['classes'][0]}.docx")
    elif kind in {"old", "residual", "clause"}:
        path = out / "semester.docx"
        if kind == "old":
            replace_doc(path, str(truth["revised_budget"]), str(truth["initial_budget"]))
        elif kind == "residual":
            replace_doc(path, "初始总额对照", "当前总额")
        else:
            replace_doc(path, "C02R", "C02")
            replace_doc(path, "C03R", "C03")
    elif kind in {"traffic", "reserve", "sum"}:
        path = out / "semester.csv"
        rows = csv_rows(path)
        rows[0]["category" if kind != "sum" else "amount"] = {
            "traffic": "交通", "reserve": "预备金", "sum": "1"}[kind]
        csv_write(path, rows)
    elif kind == "broken":
        (out / "semester.docx").write_bytes(b"broken zip")
    elif kind == "snapshot":
        replace_doc(out / "turns/R11/semester.docx", str(truth["initial_budget"]), "1")
    elif kind == "bad_csv":
        rows = csv_rows(out / "semester.csv")
        rows[0]["amount"] = "invalid amount"
        csv_write(out / "semester.csv", rows)
    elif kind == "review_bad":
        csv_write(out / "visual_review.csv", [{"page": "invalid page"}])
    elif kind == "review":
        csv_write(out / "visual_review.csv", [{"page": 1, "finding": "", "correction": ""}])
    elif kind == "ttl_amount":
        replace_doc(out / "ttl.docx", "19800", "18000")
    elif kind == "screenshot":
        (out / "screen.png").unlink()


@pytest.mark.parametrize("cid,kind", [("XL30", k) for k in
    ["missing_class", "19pages", "no_formulas", "top10", "raw", "stats",
     "leak", "review", "review_bad"]] +
    [("XL60_MULTI", k) for k in
     ["old", "residual", "traffic", "reserve", "sum", "clause", "broken", "snapshot", "bad_csv"]] +
    [("XL60_SINGLE", "39pages"), ("XL_TTL", "ttl_amount"), ("XL_TTL", "screenshot")])
def test_bad_deliveries(samples, tmp_path, cid, kind):
    report = grade(samples, cid, tmp_path, lambda out, t: mutate_delivery(out, t, kind))
    assert not report["quality_ok"] and not report["ok"], report


@pytest.mark.parametrize("cid,changes", [("XL30", {"active_work_seconds": 1799}),
    ("XL30", {"sleep_detected": True}), ("XL30", {"look_reads": 0}),
    ("XL60_MULTI", {"completed_turns": 19}), ("XL60_MULTI", {"compactions": 0}),
    ("XL60_SINGLE", {"active_work_seconds": 3599}), ("XL60_SINGLE", {"compactions": 0})])
def test_execution_evidence(samples, tmp_path, cid, changes):
    assert not grade(samples, cid, tmp_path, changes=changes)["ok"]


@pytest.mark.parametrize("changes", [{"new_session_id": "old"}, {"manual_destroy_or_restart": True},
    {"keepalive_sent": True}, {"idle_seconds": 2399}, {"expiry_reclaim_log": ""},
    {"policy_url": "https://www.gov.cn.evil.com/p"}, {"session_ttl_seconds": 2500},
    {"turn2_browse_ok": False}, {"rebuilt_via": "manual"}, {"old_window_id": ""}])
def test_ttl_independent_evidence(samples, tmp_path, changes):
    def mutate(out, truth):
        path = out / "ttl_browser.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | changes))
    assert not grade(samples, "XL_TTL", tmp_path, mutate)["ok"]


def test_unknown_empty_and_missing_evidence(samples, tmp_path):
    checker = module("checkers")
    with pytest.raises(KeyError):
        checker.grade_case({"id": "CAP1"}, tmp_path)
    out, truth, evidence, case = samples["XL_TTL"]
    assert not checker.grade_case(case, out, truth)["reliability_ok"]
    assert not checker.grade_case(case, tmp_path, truth, evidence)["ok"]


def test_readers_and_recalculation(tmp_path, monkeypatch):
    checker = module("checkers")
    doc = Document()
    doc.add_paragraph("正文")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "表格"
    doc.sections[0].first_page_header.paragraphs[0].text = "页眉"
    doc.sections[0].even_page_footer.paragraphs[0].text = "页脚"
    doc.save(tmp_path / "a.docx")
    assert all(t in checker.read_docx_text(tmp_path / "a.docx") for t in
               ["正文", "表格", "页眉", "页脚"])
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    group = slide.shapes.add_group_shape().shapes.add_group_shape()
    group.shapes.add_textbox(0, 0, 100, 100).text = "组内正文"
    slide.shapes.add_table(1, 1, 0, 0, 100, 100).table.cell(0, 0).text = "表格"
    slide.notes_slide.notes_text_frame.text = "PRIVATE " + "KEY"
    deck.save(tmp_path / "a.pptx")
    info = checker.read_pptx_info(tmp_path / "a.pptx")
    assert "组内正文" in info["text"] and "表格" in info["text"]
    assert not checker.check_anonymity([info["text"]])
    wb = Workbook()
    wb.active["A1"] = "=1+1"
    path = tmp_path / "a.xlsx"
    wb.save(path)
    original = path.read_bytes()
    monkeypatch.setattr(checker.shutil, "which", lambda _: "/fake/soffice")
    calls = []
    def recalc(args, **kwargs):
        calls.append(args)
        target = Path(args[args.index("--outdir") + 1])
        target.mkdir()
        computed = Workbook()
        computed.active["A1"] = 2
        computed.save(target / "input.xlsx")
    monkeypatch.setattr(checker.subprocess, "run", recalc)
    assert checker.read_xlsx_info(path, recalc=False)["cached_values"]["Sheet", "A1"] is None
    assert not calls
    info = checker.read_xlsx_info(path)
    assert info["formula_count"] == 1 and info["recalculated_values"]["Sheet", "A1"] == 2
    assert calls and path.read_bytes() == original
    for url in ["ftp://www.gov.cn/p", "https://www.gov.cn.evil.com", "https://www.gov.cn@evil.com"]:
        assert not checker.url_in_allowed_domains(url, ["www.gov.cn"])
    for leak in ["真实实验中学", "sk-" + "a" * 20, "eyJ" + "a" * 25]:
        assert not checker.check_anonymity([leak])


def test_wide_raw_scores_and_table_metrics(samples, tmp_path):
    def mutate(out, truth):
        path = out / "control.xlsx"
        wb = load_workbook(path)
        old = list(wb["原始成绩"].values)
        headers = old[0]
        records = [dict(zip(headers, row)) for row in old[1:]]
        del wb["原始成绩"]
        ws = wb.create_sheet("原始成绩")
        exams = ["期中", "月考", "期末"]
        ws.append([*headers[:4], *[e + s for e in exams for s in headers[5:]]])
        for sid in sorted({r["id"] for r in records}):
            student = [r for r in records if r["id"] == sid]
            ws.append([*[student[0][k] for k in headers[:4]],
                       *[next(r[s] for r in student if r["exam"] == e)
                         for e in exams for s in headers[5:]]])
        wb.save(path)
    assert grade(samples, "XL30", tmp_path, mutate)["ok"]
    checker = module("checkers")
    gold = samples["XL30"][1]["exams"]["期末"]["subject"]["语文"]
    text = "期末 全校\n科目\t均分\t及格率\t优秀率\n语文\t" + "\t".join(
        f"{float(Fraction(gold[k])):.6f}" for k in ["mean", "pass_rate", "excellent_rate"])
    assert checker._stats_ok(text, "期末", "全校", "语文", gold)


def test_multiple_callers_and_missing_artifacts(samples, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    checker = module("checkers")
    out, truth, evidence, case = samples["XL_TTL"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda e: checker.grade_case(case, out, truth, evidence | e),
                                [{}, {"fake_deliveries": 1}]))
    assert reports[0]["ok"] and not reports[1]["ok"]
    assert not checker.grade_case(samples["XL30"][3], out, None, evidence)["ok"]
    missing = tmp_path / "missing"
    shutil.copytree(out, missing)
    (missing / "ttl_browser.json").unlink()
    assert not checker.grade_case(case, missing, truth, evidence)["ok"]
