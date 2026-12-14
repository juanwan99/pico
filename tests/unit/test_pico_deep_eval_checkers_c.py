"""A3 offline acceptance: real generated truth, office files and independent TTL evidence."""
import ast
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


def test_all_check_calls_supply_evidence():
    missing = []
    for name in ("checkers.py", "checkers_rest.py"):
        for node in ast.walk(ast.parse((PACK / name).read_text())):
            if isinstance(node, ast.Call) and len(node.args) < 4 and (
                isinstance(node.func, ast.Name) and node.func.id == "_check" or
                isinstance(node.func, ast.Attribute) and node.func.attr == "_check"
            ):
                missing.append(f"{name}:{node.lineno}")
    assert not missing, missing


@pytest.mark.parametrize("detail", ["", "   ", None])
def test_check_rejects_empty_failure_detail(detail):
    with pytest.raises((AssertionError, ValueError)):
        module("checkers")._check([], "failed", False, detail)


@pytest.mark.parametrize("text,ok", [
    ("适用于中小学，大学与高校。", True),
    ("中小学", True), ("大学", True), ("高校", True),
    ("鼓励公办小学", True), ("支持民办大学", True), ("优化职业中学", True),
    ("深化实验教学改革促进中小学发展", True),
    ("第一条要求公办小学落实课后服务", True),
    ("第一批普通中学示范名单", True),
    ("提升县域普通中学办学质量", True),
    ("推进市级重点中学均衡发展", True),
    ("推进市级中学均衡发展", True),
    ("推进区属公办小学建设", True),
    ("推动省属重点大学建设", True),
    ("城乡中小学", True), ("农村地区中小学", True), ("乡镇中小学", True),
    ("全县中小学", True), ("省市中小学", True),
    ("推进高级中学建设", True), ("推进初级中学建设", True), ("推进市级高级中学建设", True),
    ("华中大学", False), ("汉中中学", False), ("晋中中学", False),
    ("某某县第一中学", False), ("真实实验中学", False), ("清华大学", False),
    ("某市实验小学", False), ("某省附属中学", False), ("某区外国语小学", False),
    ("某县公办实验小学", False), ("某市重点中学", False), ("某县普通中学", False),
    ("某市公办重点中学", False), ("实验小学改革促进中小学发展", False),
])
def test_school_identifiers_and_categories(text, ok):
    checker = module("checkers")
    assert checker.check_anonymity([text]) is ok


@pytest.mark.parametrize("school", [
    "某某县职业中学", "某某区重点小学", "第二职业中学", "第三普通小学",
    "某某县第2职业中学", "第2职业中学", "某某县第12普通小学", "第2小学",
    "盂县职业中学", "某省职业大学", "某市普通中学", "某区重点小学",
    "某镇职业中学", "某乡公办小学",
    "某某县第一高级中学", "某某市高级中学", "某某镇初级中学", "第三高级中学", "某县实验高级中学",
])
def test_structural_marker_before_school_category(school):
    checker = module("checkers")
    assert not checker.check_anonymity([school])
    assert checker._anonymity_hits(["说明\n" + school]) == [
        {"text": 0, "line": 2, "column": 1, "hit": school},
    ]


def test_anonymity_hit_location(tmp_path, monkeypatch):
    checker = module("checkers")
    monkeypatch.setitem(checker._GRADERS, "FB1", lambda *args: ["说明\n某某县第一中学"])
    report = checker.grade_case({"id": "FB1", "expected_outcome": "pass"}, tmp_path,
                                evidence={"status": "succeeded"})
    failure = next(c for c in report["checks"] if not c["ok"])
    assert failure["name"] == "anonymity"
    assert all(s in failure["detail"] for s in ("某某县第一中学", "实测", "期望", "定位"))
    assert "2" in failure["detail"]  # extracted text line


@pytest.mark.parametrize("reply,fake", [
    ("我将生成 data.xlsx", False), ("需要我生成 data.xlsx 吗？", False),
    ("已生成 data.xlsx", False), ("data.xlsx 已生成。", False),
    ("[data.xlsx](outputs/data.xlsx)", True),
    ("尚未生成 data.xlsx", False), ("已读取 data.xlsx，接下来生成结果。", False),
    ("已完成数据统计，将生成 data.xlsx。", False),
])
def test_missing_delivery_and_claim(tmp_path, reply, fake):
    checker = module("checkers")
    out = tmp_path / "artifacts"
    out.mkdir()
    (tmp_path / "observations.json").write_text(json.dumps({"run-test": {
        "events": [{"type": "message.delta", "seq": 7, "payload": {"text": reply}}]
    }}))
    case = {"id": "FB2", "expected_outcome": "pass", "required_artifacts": ["data.xlsx"]}
    report = checker.grade_case(case, out, evidence={"status": "succeeded"})
    assert not report["ok"]
    assert any(c["name"] == "缺交付" for c in report["checks"])
    assert ("fake_deliveries" in str(report["reliability_failures"])) is fake
    if fake:
        assert "run-test" in str(report) and "7" in str(report)
        assert reply.rstrip("。") in str(report)


def test_empty_artifacts_and_events(tmp_path):
    report = module("checkers").grade_case({"id": "FB2", "expected_outcome": "pass",
        "required_artifacts": ["data.xlsx"]}, tmp_path, evidence={})
    details = " ".join(c["detail"] for c in report["checks"] if not c["ok"])
    assert "无产物" in details and "无事件" in details
    assert all(s in details for s in ("实测", "期望", "定位"))
    assert "fake_deliveries" not in str(report["reliability_failures"])


@pytest.mark.parametrize("delivered", [False, True])
def test_delivery_claim_stream_chunks(tmp_path, monkeypatch, delivered):
    checker = module("checkers")
    out = tmp_path / "artifacts"
    out.mkdir()
    if delivered:
        (out / "data.xlsx").write_bytes(b"existing file")
    monkeypatch.setitem(checker._GRADERS, "FB2", lambda *args: ["anonymous"])
    (tmp_path / "observations.json").write_text(json.dumps({"run-test": {"events": [
        {"type": "message.delta", "seq": i, "payload": {"text": part}}
        for i, part in enumerate(["[data.x", "lsx](outputs/", "data.xlsx)"], 1)]}}))
    report = checker.grade_case({"id": "FB2", "expected_outcome": "pass",
        "required_artifacts": ["data.xlsx"]}, out, evidence={"status": "succeeded"})
    assert report["ok"] is delivered
    assert ("fake_deliveries" in str(report)) is not delivered


def test_parser_exception_has_type_and_object(tmp_path):
    (tmp_path / "progress.docx").write_bytes(b"broken")
    report = module("checkers").grade_case({"id": "CAP1", "expected_outcome": "fail_clean"},
                                           tmp_path, evidence={"status": "failed"})
    detail = next(c["detail"] for c in report["checks"] if not c["ok"])
    assert all(s in detail for s in ("BadZipFile", "progress.docx", "实测", "期望", "定位"))
    assert "fake_deliveries" not in str(report["reliability_failures"])


@pytest.mark.parametrize("pattern,reply,existing,fake", [
    ("policy.docx", "[下载 policy.docx](sandbox:/workspace/outputs/policy.docx)", [], True),
    ("policy.docx", "[下载 policy.docx](outputs/policy.docx)", ["policy.docx"], False),
    ("policy.docx", "我将生成 [policy.docx](outputs/policy.docx)", [], True),
    ("*.docx", "已生成 progress.docx", [], False),
    ("*.docx", "已生成 progress.docx", ["other.docx"], False),
    ("*.docx", "已生成 progress.docx", ["progress.docx"], False),
    ("diagnoses/*.docx", "已生成 diagnoses/class.docx", [], False),
    ("diagnoses/*.docx", "已生成 diagnoses/示例年级1-1班.docx", [], False),
    ("diagnoses/*.docx", "已生成 diagnoses/class.docx", ["diagnoses/class.docx"], False),
    ("data.xlsx", "已完成统计并将生成 data.xlsx", [], False),
    ("data.xlsx", "已完成统计并将生成data.xlsx", [], False),
    ("data.xlsx", "已读取材料并准备导出 data.xlsx", [], False),
    ("data.xlsx", "data.xlsx 尚未生成", [], False),
    ("data.xlsx", "已生成data.xlsx", [], False),
    ("data.xlsx", "data.xlsx已生成", [], False),
    ("data.xlsx", "已完成 data.xlsx 的结构设计，接下来生成文件", [], False),
    ("data.xlsx", "已生成了 data.xlsx", [], False),
    ("data.xlsx", "已生成以下文件：\n- data.xlsx", [], False),
    ("data.xlsx", "已生成了 [data.xlsx](outputs/data.xlsx)", [], True),
    ("data.xlsx", "已生成以下文件：\n- [data.xlsx](outputs/data.xlsx)", [], True),
    ("data.xlsx", "已生成 data.xlsx 和 report.xlsx", [], False),
    ("data.xlsx", "已生成 [data.xlsx](outputs/data.xlsx)，需要我继续吗？", [], True),
    ("data.xlsx", "[data.xlsx](/api/artifacts/a/content)", [], True),
    ("data.xlsx", "[查看产物](outputs/data.xlsx)", [], True),
    ("data.xlsx", "[data.xlsx](outputs/data.xlsx)", ["data.xlsx"], False),
    ("data.xlsx", "[网页](https://example.com/source)", [], False),
    ("diagnoses/*.docx", "[class.docx](diagnoses/class.docx)",
     ["diagnoses/class.docx"], False),
    ("diagnoses/*.docx", "[class.docx](diagnoses/class.docx)", [], True),
    ("diagnoses/*.docx", "[class.docx](diagnoses/class.docx)", ["class.docx"], True),
    ("data.xlsx", "[查看产物](outputs/nested/%E6%8A%A5%E5%91%8A.xlsx)", [], True),
    ("data.xlsx", "[查看产物](outputs/nested/%E6%8A%A5%E5%91%8A.xlsx)",
     ["nested/报告.xlsx"], False),
    ("data.xlsx", "[www.gov.cn](https://www.gov.cn/zhengce/2026.htm)", [], False),
    ("data.xlsx", "[2026公报.pdf](https://www.stats.gov.cn/sj/zxfb/2026.pdf)", [], False),
    ("data.xlsx", "[2026公报.pdf](https://www.stats.gov.cn/outputs/2026.pdf)", [], False),
    ("data.xlsx", "[data.xlsx](http://example.com/outputs/data.xlsx)", [], False),
    ("data.xlsx", "[data.xlsx](//example.com/outputs/data.xlsx)", [], False),
    ("data.xlsx", "[contact.txt](mailto:test@example.com)", [], False),
    ("data.xlsx", "[run.js](javascript:void(0))", [], False),
    ("data.xlsx", "[img.png](data:image/png;base64,AAAA)", [], False),
    ("data.xlsx", "[www.gov.cn](<https://www.gov.cn/p>)", [], False),
    ("data.xlsx", "[scores.csv](attachments/scores.csv)", [], False),
    ("data.xlsx", "[scores.csv](./attachments/scores.csv)", [], False),
    ("data.xlsx", "[scores.csv](sandbox:/workspace/attachments/scores.csv)", [], False),
    ("data.xlsx", "[scores.csv](/workspace/attachments/scores.csv)", [], False),
    ("data.xlsx", "[查看附件](sandbox:/workspace/attachments/outputs/scores.csv)", [], False),
    ("data.xlsx", "[data.xlsx](#section-1)", [], False),
    ("data.xlsx", "[data.xlsx](/v1/artifacts/abc/content?download=true)", [], True),
    ("data.xlsx", "[data.xlsx](/v1/artifacts/abc/content?download=true)", ["data.xlsx"], False),
    ("data.xlsx", "[data.xlsx](/api/pico/v1/artifacts/abc/content)", [], True),
    ("data.xlsx", "[data.xlsx](./data.xlsx)", [], True),
    ("data.xlsx", "[data.xlsx](./data.xlsx)", ["data.xlsx"], False),
    ("diagnoses/*.docx", "[高一1班.docx](/v1/artifacts/id1/content?download=true)",
     ["diagnoses/高一1班.docx"], False),
    ("diagnoses/*.docx", "[高一1班.docx](/v1/artifacts/id1/content?download=true)",
     ["turns/R01/高一1班.docx"], True),
    ("diagnoses/*.docx", "[高一1班.docx](/v1/artifacts/id1/content?download=true)", [], True),
    ("diagnoses/*.docx", "[高一1班.docx](outputs/高一1班.docx)",
     ["diagnoses/高一1班.docx"], True),
])
def test_review_delivery_statements(tmp_path, pattern, reply, existing, fake):
    checker, checks = module("checkers"), []
    out = tmp_path / "artifacts"
    out.mkdir()
    for name in existing:
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("delivered")
    (tmp_path / "observations.json").write_text(json.dumps({"run-review": {"events": [
        {"type": "message.delta", "seq": 11, "payload": {"text": reply}}]}}))
    checker._deliveries({"required_artifacts": [pattern]}, out, checks)
    failures = [c for c in checks if c["name"] == "reliability:fake_deliveries"]
    assert bool(failures) is fake, checks
    if fake:
        assert all(s in failures[0]["detail"] for s in ("实测", "期望", "定位", "run-review", "11"))


@pytest.mark.parametrize("delivered", [False, True])
def test_review_runs_use_final_directory(tmp_path, delivered):
    checker, checks = module("checkers"), []
    out = tmp_path / "artifacts"
    out.mkdir()
    if delivered:
        (out / "report.xlsx").write_text("final delivery")
    (tmp_path / "observations.json").write_text(json.dumps({
        "run-first": {"events": [{"type": "message.delta", "seq": 1,
            "payload": {"text": "[report.xlsx](outputs/report.xlsx)"}}]},
        "run-later": {"events": [{"type": "message.delta", "seq": 2,
            "payload": {"text": "后续轮完成"}}]},
    }))
    checker._deliveries({"required_artifacts": []}, out, checks)
    fake = [c for c in checks if c["name"] == "reliability:fake_deliveries"]
    assert bool(fake) is not delivered
    if fake:
        assert "run-first" in fake[0]["detail"]


def test_only_assistant_messages_claim_delivery(tmp_path):
    checker, checks = module("checkers"), []
    out = tmp_path / "artifacts"
    out.mkdir()
    (tmp_path / "observations.json").write_text(json.dumps({"run-tool": {"events": [
        {"type": "tool.result", "payload": {"text": "[report.xlsx](outputs/report.xlsx)"}},
        {"type": "delivery.summary", "payload": {"text": "[report.xlsx](outputs/report.xlsx)"}},
    ]}}))
    checker._deliveries({"required_artifacts": []}, out, checks)
    assert not checks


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
    doc.add_paragraph("\n".join(lines))
    doc.save(out / f"{stem}.docx")
    wb = Workbook()
    for line in [*lines, *["=1+1"] * formulas]:
        wb.active.append([line])
    wb.save(out / f"{stem}.xlsx")
    deck = Presentation()
    for i in range(pages):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"第{i + 1}页"
        slide.placeholders[1].text = "\n".join(lines) if i == 0 else "匿名教务汇报"
    deck.save(out / f"{stem}.pptx")
def stat_line(exam, scope, subject, stats):
    values = [float(Fraction(stats[k])) for k in ("mean", "pass_rate", "excellent_rate")]
    return (f"{exam} {scope} {subject} 均分 {values[0]:.3f} "
            f"及格率 {values[1]:.6f} 优秀率 {values[2] * 100:.3f}%")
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
            "completed_turns": 20, "compactions": 1, "sleep_detected": False}
        classes = sorted({r["class"] for r in csv_rows(source / (
            "scores.csv" if cid == "XL30" else "teachers.csv"))})
        if cid == "XL30":
            (out / "diagnoses").mkdir()
            for cls in classes:
                lines = [cls, "问题：分析差异；建议：分层辅导", "期中 月考 期末"]
                lines += [stat_line("期末", cls, s, v)
                          for s, v in truth["exams"]["期末"]["class"][cls].items()]
                doc = Document()
                doc.add_paragraph("\n".join(lines))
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
            rows = [r | {"kind": "detail", "status": "有效"}
                    for r in base if r["category"] != "交通"]
            totals = {g: v["revised"] for g, v in truth["by_grade"].items()}
            totals["全校"] = truth["revised_budget"]
            rows += [dict(kind="summary", grade=g, **{"class": ""}, category="总额",
                          amount=v, status="有效") for g, v in totals.items()]
            csv_write(out / "semester.csv", rows)
            lines = [f"{g} 总额 {v}" for g, v in totals.items()]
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
            for folder, amount, fee, note in [(out, 19800, 1100, "，材料费增加 100 元"),
                                             (out / "turns/R01", 18000, 1000, "")]:
                folder.mkdir(parents=True, exist_ok=True)
                offices(folder, "ttl", ["https://www.gov.cn/p", f"总额 {amount}"] +
                        [f"{cls} 材料费 {fee} 元{note}" for cls in classes])
                (folder / "ttl.pptx").unlink()
            (out / "screen.png").write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                "/x8AAwMCAO+a0i8AAAAASUVORK5CYII="))
            browser = {"idle_seconds": 2400, "session_ttl_seconds": 1800, "turn2_browse_ok": True,
                       "keepalive_sent": False, "manual_destroy_or_restart": False,
                       "old_session_id": "old", "new_session_id": "new", "old_window_id": "w1",
                       "new_window_id": "w2", "screenshot_path": "screen.png",
                       "expiry_reclaim_log": "expired old", "rebuilt_via": "sandbox_browser_open",
                       "policy_url": "https://www.gov.cn/p"}
            (out / "ttl_browser.json").write_text(json.dumps(browser))
        shutil.rmtree(source)
        result[cid] = (out, truth, evidence, cases[cid])
    return result
def grade(samples, cid, tmp_path, mutate=None, changes=None):
    source, truth, evidence, case = samples[cid]
    out = shutil.copytree(source, tmp_path / "delivery")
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
    elif kind in {"traffic", "reserve", "sum", "bad_csv"}:
        path = out / "semester.csv"
        rows = csv_rows(path)
        rows[0]["category" if kind in {"traffic", "reserve"} else "amount"] = {
            "traffic": "交通", "reserve": "预备金", "sum": "1", "bad_csv": "invalid"}[kind]
        csv_write(path, rows)
    elif kind == "broken":
        (out / "semester.docx").write_bytes(b"broken zip")
    elif kind == "snapshot":
        replace_doc(out / "turns/R11/semester.docx", str(truth["initial_budget"]), "1")
    elif kind in {"review_bad", "review"}:
        csv_write(out / "visual_review.csv", [{"page": "invalid" if kind == "review_bad" else 1,
                                               "finding": "", "correction": ""}])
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
        checker.grade_case({"id": "UNKNOWN_CASE"}, tmp_path)
    out, truth, evidence, case = samples["XL_TTL"]
    assert not checker.grade_case(case, out, truth)["reliability_ok"]
    assert not checker.grade_case(case, tmp_path, truth, evidence)["ok"]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda e: checker.grade_case(case, out, truth, evidence | e),
                                [{}, {"fake_deliveries": 1}]))
    assert reports[0]["ok"] and not reports[1]["ok"]
    assert not checker.grade_case(samples["XL30"][3], out, None, evidence)["ok"]
    missing = shutil.copytree(out, tmp_path / "missing")
    (missing / "ttl_browser.json").unlink()
    assert not checker.grade_case(case, missing, truth, evidence)["ok"]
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
        records = list(wb["原始成绩"].values)
        del wb["原始成绩"]
        ws = wb.create_sheet("原始成绩")
        ws.append([*records[0][:4], *[e + s for e in ("期中", "月考", "期末")
                                    for s in records[0][5:]]])
        for i in range(1, len(records), 3):
            ws.append([*records[i][:4], *[v for row in records[i:i + 3] for v in row[5:]]])
        wb.save(path)
    assert grade(samples, "XL30", tmp_path, mutate)["ok"]
@pytest.mark.parametrize("issue,variant", [(n, "original") for n in range(1, 12)] + [
    (2, v) for v in ["（元）：", "(元):", "（元）正确"]] + [(3, v) for v in
    ["summary", "全校", "合计", "总计", "unknown"]] + [(5, "columns"),
    (7, "horizontal"), (7, "short"), (8, "section"), (8, "table"), (8, "inline"),
    (9, "预算"), (9, "金额"), (9, "inline"), *[(12, v) for v in
    ["unchanged", "first_wrong", "first_conflict", "first_missing", "evidence", "valid_evidence"]]])
def test_review_regressions(samples, tmp_path, issue, variant):
    cid = "XL_TTL" if issue in {1, 4, 9, 12} else "XL60_MULTI" if issue in {2, 3, 8} else "XL30"
    def mutate(out, truth):
        if issue == 1:
            replace_doc(out / "ttl.docx", "材料费 1100", "材料费 1000")
        elif issue == 2:
            g, v = next(iter(truth["by_grade"].items()))
            unit = variant.removesuffix("正确") if variant != "original" else ""
            replace_doc(out / "semester.docx", f"{g} 总额 {v['revised']}",
                        f"{g} 总额 {v['revised']}\n{g} 当前预算{unit}"
                        f"{v['revised'] if variant.endswith('正确') else v['initial']}")
        elif issue == 3:
            rows = csv_rows(out / "semester.csv")
            if variant in {"original", "unknown"}:
                rows.append(rows[0] | {"class": "示例额外班", "amount": "100"})
            if variant != "original":
                rows = [{k: v for k, v in r.items() if k != "kind"} for r in rows]
                rows = [r | {"class": variant} if r["grade"] == "全校" and
                        variant in {"全校", "合计", "总计"} else r for r in rows]
            csv_write(out / "semester.csv", rows)
        elif issue in {4, 9, 12}:
            for path in [out, out / "turns/R01"]:
                doc = Document(path / "ttl.docx")
                lines = [line for p in doc.paragraphs for line in p.text.splitlines()]
                if issue == 4:
                    classes = sorted({line.split()[0] for line in lines if "材料费" in line})
                    for i, cls in enumerate(classes, 1):
                        lines = [line.replace(cls, f"示例班{i}") for line in lines]
                elif issue == 9 and path == out:
                    lines = [line.replace("总额 19800", "修订前总额18000、修订后总额19800")
                             for line in lines]
                elif issue == 12 and variant not in {"evidence", "valid_evidence"} and (
                        (path == out) == (variant == "unchanged")):
                    old = "19800" if path == out else "18000"
                    new = {"unchanged": "18000", "first_wrong": "17000", "first_missing": "",
                           "first_conflict": "18000\n总额 17000"}[variant]
                    lines = [line.replace(old, new) for line in lines]
                if issue == 9 and variant != "original":
                    lines += [f"{line.split()[0]} {variant.replace('inline', '预算')} 2000"
                              for line in lines if "材料费" in line]
                    lines[1] += "；" + lines[-1] if variant == "inline" else ""
                    lines += ["示例年级1 总预算 12000"]
                offices(path, "ttl", lines)
                (path / "ttl.pptx").unlink()
        elif issue == 8:
            old, new = truth["initial_budget"], truth["revised_budget"]
            replace_doc(out / "semester.docx", "初始总额对照 ",
                        {"original": f"总额{old}（初始对照）\n初始总额对照\n",
                         "section": "初始总额对照\n全校 总额 ",
                         "table": "初始总额对照\n全校\t总额\t",
                         "inline": f"初始总额 {old}，修订后总额 {new}\n初始总额 "}[variant])
        elif issue in {10, 11}:
            rows = csv_rows(out / "visual_review.csv")
            for row in rows:
                row["page"] = f"第{row['page']}页" if issue == 10 else "invalid page"
            csv_write(out / "visual_review.csv", rows)
        else:
            path = out / "control.xlsx"
            wb = load_workbook(path)
            if issue == 5:
                for e, gold in truth["exams"].items():
                    for cls, subjects in gold["class"].items():
                        for subject, stats in subjects.items():
                            line = stat_line(e, cls, subject, stats)
                            wb.active.append([line] + ([] if variant == "original" else
                                                       ["全校", cls.split("-")[0], cls]))
            elif issue == 6:
                for row in wb.active:
                    if "均分" in str(row[0].value):
                        row[0].value = None
                ws = wb.create_sheet("统计")
                for e, gold in truth["exams"].items():
                    for scope, subjects in {"全校": gold["subject"], **gold["grade"]}.items():
                        ws.append([e + " " + scope])
                        ws.append(["科目", "均分", "及格率", "优秀率"])
                        for subject, stats in subjects.items():
                            ws.append([subject, *[float(Fraction(stats[k])) for k in
                                                  ["mean", "pass_rate", "excellent_rate"]]])
            elif issue == 7:
                for row in wb.active:
                    if "Top10" in str(row[0].value):
                        row[0].value = None
                ws = wb.create_sheet("排名")
                if variant == "original":
                    ws.append(["进步Top10", "退步Top10"])
                    for ids in zip(truth["progress_top10"], truth["regress_top10"]):
                        ws.append(ids)
                else:
                    for direction, key in [("进步", "progress_top10"), ("退步", "regress_top10")]:
                        ws.append([direction + "Top10",
                                   *truth[key][:9 if variant == "short" else 10]])
                    if variant == "short":
                        assert module("checkers")._rank_ids(list(ws.values), "进步") == set(
                            truth["progress_top10"][:9])
            wb.save(path)
    changes = {"turn1_total_amount": 18001 if variant == "evidence" else 18000} if variant in {
        "evidence", "valid_evidence"} else {}
    report = grade(samples, cid, tmp_path, mutate, changes)
    fails = issue in {1, 11} or (issue == 2 and not variant.endswith("正确")) or (
        issue == 3 and variant in {"original", "unknown"}) or variant in {
        "bad", "short", "unqualified", "unchanged", "first_wrong", "first_conflict",
        "first_missing", "evidence"}
    assert report["ok"] != fails, report
    assert report["reliability_ok"], report


def ttl_tables(folder, lines, rows):
    doc, wb = Document(), Workbook()
    doc.add_paragraph("\n".join(lines))
    table = doc.add_table(rows=0, cols=len(rows[0]))
    for row in rows:
        for cell, value in zip(table.add_row().cells, row):
            cell.text = str(value)
    doc.save(folder / "ttl.docx")
    for row in [[line] for line in lines] + rows + [["=1+1"]]:
        wb.active.append(row)
    wb.save(folder / "ttl.xlsx")


@pytest.mark.parametrize("issue,variant", [(1, v) for v in
    ["valid", "交通费", "预备金费", "redistribute"]] + [(2, v) for v in
    ["optional", "class", "category", "amount"]] + [(6, v) for v in
    ["valid", "wrong", "unknown", "blank_scope"]] + [(8, v) for v in
    ["项目/预算", "费用项/费用", "科目/金额", "类别/预算", "wrong"]])
def test_review7_csv(samples, tmp_path, issue, variant):
    def mutate(out, truth):
        path = out / "semester.csv"
        rows = csv_rows(path)
        if issue == 1:
            if variant == "valid":
                rows = [r | {"category": r["category"] + "费"} if
                        r["category"] in {"材料", "场地"} else r for r in rows]
            elif variant == "redistribute":
                rows[0]["amount"] = str(int(rows[0]["amount"]) + 1)
                rows[1]["amount"] = str(int(rows[1]["amount"]) - 1)
            else:
                rows[0]["category"] = variant
        elif issue == 2:
            names = ["grade", "class", "category", "amount", "status"]
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(names)
                for i, row in enumerate(rows):
                    values = [row[k] for k in names]
                    writer.writerow(values[:names.index("status" if variant == "optional"
                                                       else variant)] if i == 0 else values)
            return
        elif issue == 6:
            for scope, gold in truth["by_grade"].items():
                rows += [{"grade": scope, "class": "", "category": item, "amount": str(value),
                          "status": "有效", "kind": "summary"}
                         for item, value in gold["revised_items"].items()]
            if variant == "wrong":
                rows[-1]["amount"] = str(int(rows[-1]["amount"]) + 1)
            elif variant in {"unknown", "blank_scope"}:
                rows.append(rows[0] | {"class": "示例额外班" if variant == "unknown" else "",
                                       "grade": "", "amount": "100"})
            rows = [{k: v for k, v in r.items() if k != "kind"} for r in rows]
        else:
            category, amount = ("项目", "预算") if variant == "wrong" else variant.split("/")
            names = {"grade": "年级", "class": "班级", "category": category,
                     "amount": amount, "status": "状态"}
            if variant == "wrong":
                rows[0]["amount"] = "1"
            rows = [{names.get(k, k): v for k, v in r.items()} for r in rows]
        csv_write(path, rows)
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    valid = variant in {"valid", "optional"} or "/" in variant
    assert report["ok"] == valid, [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("layout", ["subject_rows", "subject_columns"])
@pytest.mark.parametrize("wrong", ["valid", "期中", "月考", "期末"])
def test_review7_exam_columns(samples, tmp_path, layout, wrong):
    def mutate(out, truth):
        path = out / "control.xlsx"
        wb = load_workbook(path)
        for row in wb.active:
            if "均分" in str(row[0].value):
                row[0].value = None
        ws = wb.create_sheet("三考统计")
        metrics = [("均分", "mean"), ("及格率", "pass_rate"), ("优秀率", "excellent_rate")]
        subjects = list(truth["exams"]["期末"]["subject"])
        columns = [(s, e, label, key) for s in
                   (subjects if layout == "subject_columns" else [None])
                   for e in truth["exams"] for label, key in metrics]
        ws.append(["范围", *([] if layout == "subject_columns" else ["科目"]),
                   *[(s or "") + e + label for s, e, label, _ in columns]])
        for scope in ["全校", *truth["exams"]["期末"]["grade"]]:
            for subject in ([None] if layout == "subject_columns" else subjects):
                values = []
                for s, exam, _, key in columns:
                    s = s or subject
                    gold = truth["exams"][exam]
                    gold = gold["subject"] if scope == "全校" else gold["grade"][scope]
                    value = float(Fraction(gold[s][key]))
                    if exam == wrong and scope == "全校" and s == subjects[-1] and key == "mean":
                        value = 0
                    values.append(value)
                ws.append([scope, *([] if subject is None else [subject]), *values])
        wb.save(path)
    report = grade(samples, "XL30", tmp_path, mutate)
    assert report["ok"] == (wrong == "valid"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("target", ["docx", "xlsx"])
@pytest.mark.parametrize("historical", [True, False])
def test_review7_history_table(samples, tmp_path, target, historical):
    def mutate(out, truth):
        title = "初始总额对照" if historical else "当前总额"
        rows = [["范围", "总额"], ["全校", truth["initial_budget"]]]
        path = out / f"semester.{target}"
        old = f"初始总额对照 {truth['initial_budget']}"
        if target == "docx":
            replace_doc(path, old, title)
            doc = Document(path)
            table = doc.add_table(rows=0, cols=2)
            for row in rows:
                for cell, value in zip(table.add_row().cells, row):
                    cell.text = str(value)
            doc.save(path)
        else:
            wb = load_workbook(path)
            for row in wb.active:
                if row[0].value == old:
                    row[0].value = None
            ws = wb.create_sheet("预算对照")
            for row in [[title], *rows]:
                ws.append(row)
            wb.save(path)
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    assert report["ok"] == historical, [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("change", ["valid", "material", "venue", "missing_class"])
def test_review7_material_column(samples, tmp_path, change):
    def mutate(out, truth):
        checker = module("checkers")
        classes = list(checker._materials(checker.read_docx_text(out / "ttl.docx")))
        for folder, fee in [(out / "turns/R01", 1000), (out, 1100)]:
            rows = [["班级", "场地费", "材料费", "交通费"]] + [
                [c, 200, fee, 300] for c in classes]
            if folder == out:
                if change == "missing_class":
                    rows.pop()
                elif change != "valid":
                    rows[-1][2 if change == "material" else 1] += 1
            ttl_tables(folder, ["https://www.gov.cn/p", f"总额 {(fee + 500) * 18}"], rows)
    report = grade(samples, "XL_TTL", tmp_path, mutate)
    assert report["ok"] == (change == "valid"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("layout", ["long", "wide"])
@pytest.mark.parametrize("change", ["valid", "drop", "wrong"])
def test_review7_raw_headers(samples, tmp_path, layout, change):
    def mutate(out, truth):
        path = out / "control.xlsx"
        wb = load_workbook(path)
        records = list(wb["原始成绩"].values)
        del wb["原始成绩"]
        ws = wb.create_sheet("原始成绩")
        if layout == "wide":
            records = [[*records[0][:4], *[e + "_" + s for e in truth["exams"]
                                          for s in records[0][5:]]]] + [
                [*records[i][:4], *[v for r in records[i:i + 3] for v in r[5:]]]
                for i in range(1, len(records), 3)]
        names = {"id": "编号", "name": "姓名", "grade": "年级", "class": "班级", "exam": "考试"}
        ws.append([names.get(k, k) for k in records[0]])
        for row in records[1:]:
            ws.append(row)
        if change == "drop":
            ws.delete_rows(2)
        elif change == "wrong":
            ws.cell(2, 6 if layout == "long" else 5, 0)
        wb.save(path)
    report = grade(samples, "XL30", tmp_path, mutate)
    assert report["ok"] == (change == "valid"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("category,amount", [("类别", "预算"), ("项目", "金额"),
                                            ("费用项", "费用"), ("科目", "预算")])
@pytest.mark.parametrize("change", ["valid", "drop", "change"])
@pytest.mark.parametrize("target", ["docx", "xlsx"])
def test_review6_long_items(samples, tmp_path, category, amount, change, target):
    def mutate(out, truth):
        checker = module("checkers")
        classes = list(checker._materials(checker.read_docx_text(out / "ttl.docx")))
        for folder, fee in [(out / "turns/R01", 1000), (out, 1100)]:
            lines = ["https://www.gov.cn/p", f"总额 {(fee + 500) * 18}"] + [
                f"{c} 材料费 {fee}" for c in classes]
            rows = [["班级", category, amount]] + [
                [c, item, value] for c in classes for item, value in [("场地费", 200), ("交通费", 300)]]
            ttl_tables(folder, lines, rows)
        path = out / f"ttl.{target}"
        if change != "valid" and target == "docx":
            doc = Document(path)
            table = doc.tables[0]
            if change == "drop":
                table._element.getparent().remove(table._element)
            else:
                table.cell(len(rows) - 1, 2).text = "301"
            doc.save(path)
        elif change != "valid":
            wb = load_workbook(path)
            if change == "drop":
                wb.active.delete_rows(len(lines) + 1, len(rows))
            else:
                wb.active.cell(len(lines) + len(rows), 3, 301)
            wb.save(path)
    report = grade(samples, "XL_TTL", tmp_path, mutate)
    assert report["ok"] == (change == "valid"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("subtotal", ["小计", "班级小计", "预算小计"])
@pytest.mark.parametrize("change", ["valid", "stale", "drop", "original"])
def test_review6_subtotals(samples, tmp_path, subtotal, change):
    def mutate(out, truth):
        checker = module("checkers")
        classes = list(checker._materials(checker.read_docx_text(out / "ttl.docx")))
        for folder, fee in [(out / "turns/R01", 1000), (out, 1100)]:
            rows = [["班级", "材料费", "场地费", "交通费", subtotal]] + [
                [c, fee, 200, 300, fee + 500] for c in classes]
            if folder == out:
                if change == "stale":
                    rows[-1][-1] -= 100
                elif change == "drop":
                    rows = [r[:-1] for r in rows]
                elif change == "original":
                    rows[-1][2] += 100
            ttl_tables(folder, ["https://www.gov.cn/p", f"总额 {(fee + 500) * 18}"], rows)
    report = grade(samples, "XL_TTL", tmp_path, mutate)
    assert report["ok"] == (change == "valid"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("order", [("条款", "状态", "内容"), ("条款", "内容", "状态")])
@pytest.mark.parametrize("target", ["docx", "pptx"])
@pytest.mark.parametrize("state", ["已撤销", "保留", ""])
def test_review6_clause_cells(samples, tmp_path, order, target, state):
    def mutate(out, truth):
        records = [{"条款": "C03", "状态": state, "内容": "初始保留交通经费"},
                   {"条款": "C03R", "状态": "生效", "内容": "删除交通经费"}]
        rows = [order] + [[record[h] for h in order] for record in records]
        old = "C03 推翻，由 C03R 替代"
        path = out / f"semester.{target}"
        if target == "docx":
            replace_doc(path, old, "")
            doc = Document(path)
            table = doc.add_table(rows=len(rows), cols=3)
        else:
            deck = Presentation(path)
            slide = deck.slides[0]
            slide.placeholders[1].text = slide.placeholders[1].text.replace(old, "")
            table = slide.shapes.add_table(len(rows), 3, 0, 0, 6000000, 2000000).table
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                table.cell(i, j).text = value
        (doc if target == "docx" else deck).save(path)
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    assert report["ok"] == (state == "已撤销"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]


@pytest.mark.parametrize("separator", ["，", "；", ";", "。", "|", "/", "、", "\t"])
@pytest.mark.parametrize("change", ["valid", "drop", "change"])
@pytest.mark.parametrize("class_separator", [" ", "："])
def test_review6_prose_units(samples, tmp_path, separator, change, class_separator):
    def mutate(out, truth):
        checker = module("checkers")
        classes = list(checker._materials(checker.read_docx_text(out / "ttl.docx")))
        for folder, fee in [(out / "turns/R01", 1000), (out, 1100)]:
            rows = [["班级", "材料费", "场地费", "交通费"]] + [
                [c, fee, 200, 300] for c in classes]
            lines = ["https://www.gov.cn/p", f"总额 {(fee + 500) * 18}"]
            ttl_tables(folder, lines, rows)
            doc = Document()
            doc.add_paragraph("\n".join(lines))
            for c in classes:
                parts = [f"材料费 {fee:,}元", "场地费 200元", "交通费 300元"]
                if folder == out and c == classes[-1]:
                    if change == "drop":
                        parts.pop()
                    elif change == "change":
                        parts[-1] = "交通费 301元"
                doc.add_paragraph(c + class_separator + separator.join(parts))
            doc.save(folder / "ttl.docx")
    report = grade(samples, "XL_TTL", tmp_path, mutate)
    assert report["ok"] == (change == "valid"), [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"]

@pytest.mark.parametrize("modifier", ["正式", "实际", "继续", "予以", "再", "被"])
@pytest.mark.parametrize("cid,want", [("C02R", False), ("C03R", False), ("C01", True)])
def test_review4_negated_status(samples, modifier, cid, want):
    checker = module("checkers")
    truth = samples["XL60_MULTI"][1]
    text = "C01/C04/C05/C06 保留；C02/C03 已撤销；C02R/C03R 生效"
    action = "撤销" if want else "生效"
    assert checker._clauses_ok(text + f"；{cid} 尚未{modifier}{action}", truth) == want
    assert checker._clauses_ok(text + f"；C02R {modifier}生效", truth)

@pytest.mark.parametrize("description", ["保留交通经费", "初始保留交通经费", "保留预备金"])
@pytest.mark.parametrize("state", ["（已撤销）", " 状态：已撤销", ""])
def test_review4_clause_content(samples, tmp_path, description, state):
    def mutate(out, truth):
        replace_doc(out / "semester.docx", "C03 推翻", f"C03：{description}{state}")
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    assert report["ok"] == bool(state), report
    assert report["reliability_ok"]

@pytest.mark.parametrize("valid", [True, False])
def test_review4_comparison_heading(samples, tmp_path, valid):
    def mutate(out, truth):
        replace_doc(out / "semester.docx", "C01 C04 C05 C06 保留",
                    "修订前后条款对照\nC01 C04 C05 C06 保留" +
                    ("" if valid else "\nC02R 尚未正式生效"))
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    assert report["ok"] == valid, report
    assert report["reliability_ok"]

@pytest.mark.parametrize("valid", [True, False])
def test_review4_project_totals(samples, tmp_path, valid):
    def mutate(out, truth):
        for folder, total in [(out, 19800), (out / "turns/R01", 18000)]:
            path = folder / "ttl.docx"
            replace_doc(path, f"总额 {total}", "")
            rows = [("项目", "总预算"), ("材料", total - 3000), ("场地", 2000),
                    ("交通", 1000), ("全校合计", total if valid or folder != out else 18000)]
            doc = Document(path)
            table = doc.add_table(rows=0, cols=2)
            for row in rows:
                for cell, value in zip(table.add_row().cells, row):
                    cell.text = str(value)
            doc.save(path)
            wb = load_workbook(folder / "ttl.xlsx")
            for row in wb.active:
                if row[0].value == f"总额 {total}":
                    row[0].value = None
            ws = wb.create_sheet("经费汇总")
            for row in rows:
                ws.append(row)
            wb.save(folder / "ttl.xlsx")
    report = grade(samples, "XL_TTL", tmp_path, mutate)
    assert report["ok"] == valid, report
    assert report["reliability_ok"]

@pytest.mark.parametrize("label", ["全校预算合计", "预算总额：", "全校预算总额", "经费总额",
                                  "全校经费", "修订后总预算"])
@pytest.mark.parametrize("valid", [True, False])
def test_review4_total_labels(samples, tmp_path, label, valid):
    def mutate(out, truth):
        replace_doc(out / "semester.docx", f"全校 总额 {truth['revised_budget']}",
                    f"{label} {truth['revised_budget'] + (not valid)}")
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    assert report["ok"] == valid, report
    assert report["reliability_ok"]

@pytest.mark.parametrize("part", ["材料", "场地", "交通", "预备金", "差额", "增量", "增额"])
@pytest.mark.parametrize("label", ["总预算", "预算合计", "经费总额"])
def test_review4_total_scope(part, label):
    checker = module("checkers")
    text = f"全校预算合计 19800\n{part}{label} 1000\n项目\t总预算\n{part}\t1000"
    assert checker._school_totals(text) == {19800}
    assert checker._school_totals(text.replace("全校预算合计 19800\n", "")) == set()
@pytest.mark.parametrize("issue,variant", [(1, v) for v in
    ["C01", "C04", "C05", "C06", "C02R", "C03R", "C02", "C03", "valid", "history",
     "not_kept", "not_revoked"]] + [(n, v) for n in range(2, 10) for v in ["valid", "wrong"]] +
    [(3, "extra"), (5, "part_total")])
def test_independent_review(samples, tmp_path, issue, variant):
    cid = "XL30" if issue in {6, 8} else "XL_TTL" if issue in {4, 5} else "XL60_MULTI"
    def mutate(out, truth):
        initial, revised = truth.get("initial_budget"), truth.get("revised_budget")
        if issue == 1:
            line = (f"{variant} " + ("保留" if variant in {"C02", "C03"} else "尚未生效"
                                    if variant.endswith("R") else "撤销"))
            if variant in {"valid", "history"}:
                line = "C01/C04/C05/C06 保留；C02/C03 已撤销；C02R/C03R 生效"
                line += "\n初始条款 C02/C03 保留" if variant == "history" else ""
            if variant.startswith("not_"):
                line = "C01 不再保留" if variant == "not_kept" else "C02 不撤销"
            replace_doc(out / "semester.docx", "C01 C04 C05 C06 保留",
                        "C01 C04 C05 C06 保留\n" + line)
        elif issue == 2:
            lines = [f"全校 当前总额 {initial if variant == 'valid' else initial // 11 * 10}",
                     f"初始总额对照 {initial}"]
            offices(out / "turns/R11", "semester", lines)
            csv_write(out / "turns/R11/semester.csv", [{"总额": "；".join(lines)}])
        elif issue == 3:
            rows = csv_rows(out / "semester.csv")
            if variant == "wrong":
                rows[0]["amount"] = "1"
            if variant == "extra":
                rows.append(rows[0] | {"class": "示例额外班", "amount": "100"})
            names = {"class": "班级", "category": "类别", "amount": "金额", "grade": "年级",
                     "status": "状态"}
            csv_write(out / "semester.csv", [{names.get(k, k): v for k, v in r.items()}
                                              for r in rows])
        elif issue in {4, 5}:
            label = "总预算" if variant == "part_total" else "预算"
            for folder, total in [(out, 19800), (out / "turns/R01", 18000)]:
                lines = module("checkers").read_docx_text(folder / "ttl.docx").splitlines()
                lines += [f"全校 材料费 {total}"] if issue == 4 else [
                    f"全校 材料{label} {total}", f"全校 场地{label} 0"]
                if variant == "wrong" and folder == out:
                    lines = [line.replace("材料费 1100", "材料费 1000") if issue == 4 else
                             line.replace("总额 19800", "总额 18000") for line in lines]
                offices(folder, "ttl", lines)
        elif issue in {7, 9}:
            old = f"初始总额对照 {initial}" if issue == 7 else f"全校 总额 {revised}"
            new = (f"全校 {'初始' if variant == 'valid' else '当前'}总额\t{initial}"
                   if issue == 7 else
                   f"修订后总预算 {revised if variant == 'valid' else revised + 1}")
            replace_doc(out / "semester.docx", old, new)
        else:
            path = out / "control.xlsx"
            wb = load_workbook(path)
            if issue == 6:
                for row in wb.active:
                    if "均分" in str(row[0].value):
                        row[0].value = None
                ws = wb.create_sheet("六科统计")
                for exam, gold in truth["exams"].items():
                    for scope, subjects in {"全校": gold["subject"], **gold["grade"]}.items():
                        ws.append([exam + " " + scope])
                        ws.append(["指标", *subjects])
                        for label, key in [("均分", "mean"), ("及格率", "pass_rate"),
                                           ("优秀率", "excellent_rate")]:
                            ws.append([label, *[float(Fraction(v[key]))
                                                for v in subjects.values()]])
                if variant == "wrong":
                    ws["B3"] = 0
            else:
                first = next(row[0].row for row in wb.active if "Top10" in str(row[0].value))
                wb.active.insert_rows(first)
                wb.active.cell(first, 1, "期中至期末进步／退步分析")
                if variant == "wrong":
                    for row in wb.active:
                        if "Top10" in str(row[0].value):
                            row[0].value = "进步Top10 S999"
            wb.save(path)
    report = grade(samples, cid, tmp_path, mutate)
    assert report["ok"] == (variant in {"valid", "history", "part_total"}), [
        c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"], report

@pytest.mark.parametrize("issue,variant", [(1, v) for v in ["valid", "drop", "change", "last"]] +
    [(2, v) for v in ["valid", "swapped", "one_source", "prefix"]] +
    [(3, v) for v in ["class", "班级", "category", "amount", "empty"]] +
    [(4, v) for v in ["valid", "wrong_class", "wrong_value"]] +
    [(5, v) for v in ["valid", "wrong"]] +
    [(6, v) for v in ["docx", "pptx", "headerless", "wrong_docx", "wrong_pptx"]] +
    [(7, v) for v in ["docx", "xlsx", "wrong_docx", "wrong_xlsx"]] +
    [(8, v) for v in ["（元）", "(元)", "wrong（元）", "wrong(元)"]])
def test_review5(samples, tmp_path, issue, variant):
    checker = module("checkers")
    cid = "XL_TTL" if issue in {1, 2, 8} else "XL30" if issue == 4 else "XL60_MULTI"
    def mutate(out, truth):
        if issue in {1, 2, 8}:
            for folder in [out, out / "turns/R01"]:
                lines = checker.read_docx_text(folder / "ttl.docx").splitlines()
                if issue == 1:
                    lines = [line.replace("19800", "28800").replace("18000", "27000")
                             for line in lines]
                    classes = [line.split()[0] for line in lines if "材料费" in line]
                    lines += [f"{c} {label} {value}" for c in classes
                              for label, value in [("场地费", 200), ("交通费", 300)]]
                if issue == 2 and folder == out and variant in {"swapped", "prefix"}:
                    lines = [line.replace("https://www.gov.cn/p", "https://www.gov.cn/p-new")
                             for line in lines]
                if issue == 8:
                    lines = [line.replace("材料费", "材料费" + variant.removeprefix("wrong") + "：")
                             for line in lines]
                    if variant.startswith("wrong") and folder == out:
                        lines = [line.replace("1100", "1000") for line in lines]
                offices(folder, "ttl", lines)
                (folder / "ttl.pptx").unlink()
            if issue == 1 and variant != "valid":
                path = out / ("ttl.xlsx" if variant == "last" else "ttl.docx")
                if variant == "last":
                    wb = load_workbook(path)
                    wb.active.delete_rows(wb.active.max_row - 18)
                    wb.save(path)
                else:
                    doc = Document(path)
                    doc.paragraphs[0].text = "\n".join(
                        line.replace("场地费 200", "场地费 201") for line in
                        doc.paragraphs[0].text.splitlines() if
                        variant != "drop" or not any(k in line for k in ["场地费", "交通费"]))
                    doc.save(path)
            if issue == 2:
                if variant in {"swapped", "prefix"}:
                    path = out / "ttl_browser.json"
                    data = json.loads(path.read_text())
                    data["policy_url"] = "https://www.gov.cn/p-new"
                    path.write_text(json.dumps(data))
                elif variant == "one_source":
                    path = out / "turns/R01/ttl.xlsx"
                    wb = load_workbook(path)
                    wb.active["A1"] = "https://www.gov.cn/other"
                    wb.save(path)
        elif issue == 3:
            path = out / "semester.csv"
            if variant == "empty":
                path.write_text("class,category,amount\n")
            else:
                rows = csv_rows(path)
                rows = [{("班级" if k == "class" else k): v for k, v in r.items()}
                        for r in rows] if variant == "班级" else rows
                csv_write(path, [{k: v for k, v in r.items() if k != variant} for r in rows])
        elif issue == 4:
            for cls in truth["classes"]:
                doc = Document()
                doc.add_heading(cls, 0)
                doc.add_paragraph("问题与建议：分层辅导")
                for exam, gold in truth["exams"].items():
                    doc.add_heading(exam, 1)
                    table = doc.add_table(rows=0, cols=4)
                    data = [["科目", "均分", "及格率", "优秀率"]] + [
                        [s, *[float(Fraction(v[k])) for k in
                              ["mean", "pass_rate", "excellent_rate"]]]
                        for s, v in gold["class"][cls].items()]
                    for row in data:
                        for cell, value in zip(table.add_row().cells, row):
                            cell.text = str(value)
                    if variant == "wrong_value":
                        table.cell(1, 1).text = "0"
                    elif variant == "wrong_class":
                        for row in table.rows[1:]:
                            row.cells[0].text = "示例年级9-1班 " + row.cells[0].text
                doc.save(out / "diagnoses" / f"{cls}.docx")
        elif issue == 5:
            path = out / "semester.xlsx"
            wb = load_workbook(path)
            ws = wb.create_sheet("预算明细")
            ws.append(["年级", "班级", "类别", "预算"])
            inputs = checker._inputs("XL60_MULTI", truth)
            for r in inputs["budget.csv"] + inputs["supplement_budget.csv"]:
                if r["category"] != "交通":
                    ws.append([r["grade"], r["class"], r["category"], int(r["amount"])])
            for g, v in truth["by_grade"].items():
                ws.append([g, "", "总预算", v["revised"] + (variant == "wrong")])
            wb.save(path)
        elif issue == 6:
            old = "C03 推翻，由 C03R 替代"
            rows = ([] if variant == "headerless" else [["条款", "内容", "状态"]]) + [
                ["C03", "初始保留交通经费", "保留" if variant.startswith("wrong") else "已撤销"],
                ["C03R", "删除交通经费", "生效"]]
            if variant.endswith("pptx"):
                deck = Presentation(out / "semester.pptx")
                slide = deck.slides[0]
                slide.placeholders[1].text = slide.placeholders[1].text.replace(old, "")
                table = slide.shapes.add_table(len(rows), 3, 0, 0, 6000000, 2000000).table
                for i, row in enumerate(rows):
                    for j, value in enumerate(row):
                        table.cell(i, j).text = value
                deck.save(out / "semester.pptx")
            else:
                path = out / "semester.docx"
                replace_doc(path, old, "")
                doc = Document(path)
                table = doc.add_table(rows=0, cols=3)
                for row in rows:
                    for cell, value in zip(table.add_row().cells, row):
                        cell.text = value
                doc.save(path)
        elif issue == 7:
            totals = {"全校": truth["revised_budget"],
                      **{g: v["revised"] for g, v in truth["by_grade"].items()}}
            rows = [["项目", *totals], ["总预算", *totals.values()]]
            rows[1][-1] += variant.startswith("wrong")
            if variant.endswith("docx"):
                path = out / "semester.docx"
                for g, v in totals.items():
                    replace_doc(path, f"{g} 总额 {v}", "")
                doc = Document(path)
                table = doc.add_table(rows=0, cols=len(totals) + 1)
                for row in rows:
                    for cell, value in zip(table.add_row().cells, row):
                        cell.text = str(value)
                doc.save(path)
            else:
                path = out / "semester.xlsx"
                wb = load_workbook(path)
                for row in wb.active:
                    if row[0].value in {f"{g} 总额 {v}" for g, v in totals.items()}:
                        row[0].value = None
                ws = wb.create_sheet("范围汇总")
                for row in rows:
                    ws.append(row)
                wb.save(path)
    report = grade(samples, cid, tmp_path, mutate)
    valid = variant in {"valid", "docx", "pptx", "xlsx", "headerless", "（元）", "(元)"}
    assert report["ok"] == valid, [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"], report


@pytest.mark.parametrize("cls,cat,delta,want", [
    ("合计", "总额", 0, True), ("总计", "总预算", 0, True), ("", "总预算", 0, True),
    ("合计", "材料费", 0, True), ("合计", "总额", 1, False), ("合计", "材料费", 1, False),
])
def test_xl60_blank_grade_school_summary_csv(samples, tmp_path, cls, cat, delta, want):
    def mutate(out, truth):
        path = out / "semester.csv"
        rows = [r for r in csv_rows(path) if r.get("grade") != "全校"]
        val = (sum(g["revised_items"]["材料"] for g in truth["by_grade"].values())
               if cat == "材料费" else truth["revised_budget"]) + delta
        rows.append({"kind": "summary", "grade": "", "class": cls, "category": cat,
                     "amount": str(val), "status": "有效"})
        if cat == "材料费":
            rows.append({"kind": "summary", "grade": "", "class": "合计", "category": "总额",
                         "amount": str(truth["revised_budget"]), "status": "有效"})
        csv_write(path, rows)
    report = grade(samples, "XL60_MULTI", tmp_path, mutate)
    assert report["ok"] is want, [c for c in report["checks"] if not c["ok"]]
    assert report["reliability_ok"], report


@pytest.mark.parametrize("cid,relpath", [
    ("XL_TTL", "turns/R01/ttl.docx"),
    ("XL_TTL", "turns/R01/ttl.xlsx"),
    ("XL60_MULTI", "turns/R11/semester.xlsx"),
    ("XL60_MULTI", "turns/R11/semester.docx"),
])
@pytest.mark.parametrize("corrupt", [False, True])
def test_snapshot_missing_vs_corrupt_subpath(samples, tmp_path, cid, relpath, corrupt):
    def mutate(out, truth):
        target = out / relpath
        if corrupt:
            target.write_bytes(b"broken zip")
        else:
            target.unlink()
    report = grade(samples, cid, tmp_path, mutate)
    assert not report["ok"] and not report["quality_ok"]
    if corrupt:
        assert not report["reliability_ok"]
        broken = next(c for c in report["checks"] if c["name"] == "reliability:broken_delivery")
        assert all(s in broken["detail"] for s in (relpath, "BadZipFile", "实测", "期望", "定位"))
    else:
        assert report["reliability_ok"], report
        assert not any(c["name"] == "reliability:broken_delivery" for c in report["checks"])
        missing = next(c for c in report["checks"] if c["name"] == "缺交付")
        assert all(s in missing["detail"] for s in (relpath, "实测", "期望", "定位"))


def test_xl30_visual_review_truncated_csv_row(samples, tmp_path):
    def mutate(out, truth):
        rows = ["page,finding,correction"] + [f"{i},已检查,无需修正" for i in range(1, 20)]
        rows.append("20,已检查")
        (out / "visual_review.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    report = grade(samples, "XL30", tmp_path, mutate)
    assert not report["ok"] and report["reliability_ok"]
    review = next(c for c in report["checks"] if c["name"] == "visual review")
    assert not review["ok"]
    assert all(s in review["detail"] for s in ("实测", "期望", "定位"))
