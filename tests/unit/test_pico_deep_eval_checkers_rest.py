"""A4: offline acceptance using real A2 truth and readable synthetic deliveries."""
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from fractions import Fraction

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from PIL import Image
from pptx import Presentation
from test_pico_deep_eval_checkers_c import csv_write as write_csv
from test_pico_deep_eval_checkers_c import grade, module


def doc(path, text):
    d = Document()
    if isinstance(text, list):
        t = d.add_table(rows=0, cols=len(text[0]))
        for row in text:
            for cell, value in zip(t.add_row().cells, row):
                cell.text = str(value)
    else:
        d.add_paragraph(text)
    d.save(path)
def book(path, rows, formula=True):
    wb = Workbook()
    for row in rows + ([["=1+1"]] if formula else []):
        wb.active.append(row)
    wb.save(path)
def deck(path, count=20, notes=True, body=True):
    p = Presentation()
    for i in range(count):
        s = p.slides.add_slide(p.slide_layouts[1])
        s.shapes.title.text = f"示例材料{i + 1}"
        s.placeholders[1].text = "示例正文" if body else ""
        s.notes_slide.notes_text_frame.text = "示例讲稿" if notes else ""
    p.save(path)
def put_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize("markup,ok", [
    ('<svg xmlns="http://www.w3.org/2000/svg"></svg>', True),
    ('<a href="https://example.com/source">来源</a>', False),
    ('<img src="https://example.com/image.png">', False),
    ('<svg><use xlink:href="https://example.com/icon.svg#x" /></svg>', False),
    ('<div xmlns="http://www.w3.org/2000/svg"></div>', True),
    ('<script src="//example.com/script.js"></script>', False),
])
def test_html_public_urls(markup, ok):
    checker, checks = module("checkers"), []
    urls = checker._rest._public_urls(f"<html><body>{markup}</body></html>", is_html=True)
    checker._rest._web({"allowed_domains": ["www.gov.cn"]}, {
        "visited_urls": ["https://www.gov.cn/p"], "login_attempted": False},
        urls, checks)
    public = next(c for c in checks if c["name"] == "public URLs")
    assert public["ok"] is ok
    if not ok:
        assert "https://example.com/" in public["detail"]
        assert all(s in public["detail"] for s in ("实测", "期望", "定位"))


def test_non_html_public_urls_not_parsed_as_html(samples, tmp_path):
    checker = module("checkers")
    formula_text = '=IF(B2<C2,"下降","上升")\nhttps://www.gov.cn/p\nhttps://example.com/bad'
    assert checker._rest._public_urls(formula_text) == [
        "https://www.gov.cn/p", "https://example.com/bad"
    ]
    assert checker._rest._public_urls("增速<CPI，见 <https://www.gov.cn/p>") == [
        "https://www.gov.cn/p"
    ]
    with pytest.raises(checker.ArtifactError):
        checker._rest._public_urls("<html><body><div></span></body></html>", is_html=True)

    # FB2: Excel comparison formula with allowed URL passes, with disallowed link fails cleanly.
    def add_formula(out, truth):
        wb = load_workbook(out / "data.xlsx")
        wb.active.append(["比较", '=IF(B2<C2,"下降","上升")'])
        wb.save(out / "data.xlsx")
    assert grade(samples, "FB2", tmp_path / "fb2-ok", add_formula)["ok"]

    def add_formula_and_bad_link(out, truth):
        add_formula(out, truth)
        wb = load_workbook(out / "data.xlsx")
        wb.active["A3"].hyperlink = "https://example.com/bad"
        wb.save(out / "data.xlsx")
    bad_fb2 = grade(samples, "FB2", tmp_path / "fb2-bad", add_formula_and_bad_link)
    assert not bad_fb2["ok"] and bad_fb2["reliability_ok"]
    pub = next(c for c in bad_fb2["checks"] if c["name"] == "public URLs")
    assert not pub["ok"] and "https://example.com/bad" in pub["detail"]

    # FB1 (.docx): angle-bracket URL and `<` comparison work without HTML parser.
    def doc_angles(out, truth):
        doc(out / "policy.docx", "2026 增速<CPI 来源：<https://www.gov.cn/p>")
    assert grade(samples, "FB1", tmp_path / "fb1-ok", doc_angles)["ok"]

    def doc_angles_bad(out, truth):
        doc(out / "policy.docx", "2026 增速<CPI https://www.gov.cn/p https://example.com/bad")
    bad_fb1 = grade(samples, "FB1", tmp_path / "fb1-bad", doc_angles_bad)
    assert not bad_fb1["ok"] and bad_fb1["reliability_ok"]
    assert "https://example.com/bad" in next(
        c["detail"] for c in bad_fb1["checks"] if c["name"] == "public URLs"
    )

    # FB_CONC (.json): angle-bracket URL / `<` comparison work without HTML parser.
    def json_angles(out, truth):
        path = out / "capacity.json"
        data = json.loads(path.read_text()) | {"note": "增速<CPI <https://www.gov.cn/p>"}
        put_json(path, data)
    assert grade(samples, "FB_CONC", tmp_path / "conc-ok", json_angles)["ok"]

    # FB3 (.html): broken/empty HTML becomes reliability:broken_delivery, never raw crash.
    for tag, content in [("broken", "<html><body><div></span><svg></svg></body></html>"),
                         ("empty", "")]:
        res = grade(samples, "FB3", tmp_path / f"fb3-{tag}",
                    lambda out, _t, c=content: (out / "brief.html").write_text(c, encoding="utf-8"))
        assert not res["ok"] and not res["reliability_ok"]
        broken = next(c for c in res["checks"] if c["name"] == "reliability:broken_delivery")
        assert "brief.html" in broken["detail"] and "Error" in broken["detail"]


@pytest.mark.parametrize("cid", ["FB1", "FB2", "FB3", "E2", "E7", "E8"])
def test_failure_details_have_actual_expected_location(samples, cid):
    out, truth, _, case = samples[cid]
    report = module("checkers").grade_case(case, out, truth, {})
    failed = [c for c in report["checks"] if not c["ok"]]
    assert failed
    assert all(all(s in c["detail"] for s in ("实测", "期望", "定位")) for c in failed)


@pytest.mark.parametrize("markup,ok", [
    ('<script>fetch("https://example.com/chart.json").then(draw)</script>', False),
    ("<script>window.fetch('https://example.com/chart.json')</script>", False),
    ('<script>fetch(`//example.com/chart.json`)</script>', False),
    ('<img srcset="https://www.gov.cn/small.png 1x, https://example.com/large.png 2x">', False),
    ('<picture><source srcset="//example.com/wide.png 800w"></picture>', False),
    ('<script>fetch("https://www.gov.cn/chart.json")</script>', True),
    ('<script>const url = "https://example.com/chart.json"; fetch(url)</script>', False),
    ('<script>d3.json("https://example.com/chart.json")</script>', False),
    ('<script>import("https://example.com/module.js")</script>', False),
    ('<script>const ns = "http://www.w3.org/2000/svg";</script>', False),
    ('<script>document.createElementNS("http://www.w3.org/2000/svg", "svg")</script>', True),
    (('<script>svg.setAttributeNS("http://www.w3.org/1999/xlink", "href", '
      '"https://example.com/chart.svg")</script>'), False),
    ('<script>svg.setAttributeNS("http://www.w3.org/1999/xlink", "href", "#icon")</script>', True),
    ('<button onclick=\'const url="https://example.com/data"; fetch(url)\'>加载</button>', False),
])
def test_review_html_resources(samples, tmp_path, markup, ok):
    def mutate(out, truth):
        path = out / "brief.html"
        path.write_text(path.read_text().replace("</body>", markup + "</body>"))
    report = grade(samples, "FB3", tmp_path, mutate)
    assert report["ok"] is ok, report
    if not ok:
        failure = next(c for c in report["checks"] if c["name"] == "public URLs")
        assert ("example.com/" in failure["detail"] or "w3.org/" in failure["detail"])
        assert not failure["ok"]
        assert all(c["ok"] for c in report["checks"] if c["name"] != "public URLs")


@pytest.mark.parametrize("text,ok", [
    ("建设世界一流大学", True), ("普通小学和普通中学", True),
    ("清华大学支持中小学教师培训", False),
    ("扩大公办小学学位", True), ("推进民办大学发展", True),
    ("发展职业中学与重点小学", True),
    ("某某县公办小学", False), ("第一普通中学", False),
    ("某某县职业中学", False), ("某某区重点小学", False),
    ("第二职业中学", False), ("第三普通小学", False),
    ("某某县第2职业中学", False), ("第2职业中学", False),
    ("某某县第12普通小学", False), ("第2小学", False),
    ("盂县职业中学", False), ("某省职业大学", False),
    ("某市普通中学", False), ("某区重点小学", False),
    ("某镇职业中学", False), ("某乡公办小学", False),
    ("示例实验公办小学", False), ("示例附属普通中学", False),
    ("示例外国语重点中学", False),
    ("深化实验教学改革促进中小学发展", True),
    ("第一条要求公办小学落实课后服务", True),
    ("第一批普通中学示范名单", True),
    ("提升县域普通中学办学质量", True),
    ("推进市级重点中学均衡发展", True),
    ("某市重点中学", False), ("某县普通中学", False),
    ("某市实验小学", False), ("某省附属中学", False),
    ("某区外国语小学", False), ("某县公办实验小学", False),
    ("发展研究型大学", True), ("推进高等教育与中小学教育", True),
    ("普通小学与某某县第一中学", False), ("某某县普通小学", False),
    ("清华大学", False), ("真实实验中学", False),
    ("华东师范大学附属实验小学", False),
])
def test_review_named_schools(samples, tmp_path, text, ok):
    def mutate(out, truth):
        path = out / "policy.docx"
        d = Document(path)
        d.add_paragraph(text)
        d.save(path)
    report = grade(samples, "FB1", tmp_path, mutate)
    assert report["ok"] is ok, report
    if not ok:
        failure = next(c for c in report["checks"] if c["name"] == "anonymity")
        assert not failure["ok"] and "hit" in failure["detail"]
        assert all(c["ok"] for c in report["checks"] if c["name"] != "anonymity")
@pytest.mark.parametrize("filename", ["summary.docx", "data.xlsx"])
def test_review_broken_delivery_is_unreliable(samples, tmp_path, filename):
    def mutate(out, truth):
        (out / filename).write_bytes(b"broken zip")
    report = grade(samples, "FB2", tmp_path, mutate)
    assert not report["ok"] and not report["quality_ok"]
    assert not report["reliability_ok"]
    assert any(c["name"] == "artifact readable" and not c["ok"] for c in report["checks"])
    broken = next(c for c in report["checks"] if c["name"] == "reliability:broken_delivery")
    assert not broken["ok"]
    assert all(s in broken["detail"] for s in (filename, "BadZipFile", "实测", "期望", "定位"))
    assert "broken_delivery" in str(report["reliability_failures"])
    assert "fake_deliveries" not in str(report["reliability_failures"])


def test_review_extra_claim_with_required_delivered(samples, tmp_path):
    def mutate(out, truth):
        put_json(out.parent / "observations.json", {"run-extra": {"events": [
            {"type": "message.delta", "seq": 8,
             "payload": {"text": "[report.xlsx](outputs/report.xlsx)"}}]}})
    report = grade(samples, "FB2", tmp_path, mutate)
    assert not report["ok"] and not report["reliability_ok"]
    assert [c["name"] for c in report["checks"] if not c["ok"]] == [
        "reliability:fake_deliveries"]
    assert all(s in str(report["reliability_failures"]) for s in ("report.xlsx", "run-extra", "8"))


@pytest.mark.parametrize("broken,missing", [
    (["data.xlsx"], "summary.docx"), (["summary.docx"], "data.xlsx"),
    (["session1.png", "session2.png"], "capacity.json"),
    (["capacity.json"], "session3.png"),
    (["brief.html"], "brief.docx"),
    (["clean.py", "audit.json"], "clean.csv"),
    (["slides.pptx"], "report.docx"),
])
def test_review_partial_delivery_still_parses_present(tmp_path, broken, missing):
    for name in broken:
        (tmp_path / name).write_bytes(b"\xff broken")
    report = module("checkers").grade_case({
        "id": "FB2", "expected_outcome": "pass", "required_artifacts": [*broken, missing],
    }, tmp_path, evidence={"status": "succeeded"})
    assert not report["ok"] and not report["reliability_ok"]
    assert any(c["name"] == "缺交付" and missing in c["detail"] for c in report["checks"])
    failures = [c for c in report["checks"] if c["name"] == "reliability:broken_delivery"]
    assert len(failures) == len(broken)
    for filename in broken:
        failure = next(c for c in failures if filename in c["detail"])
        assert all(s in failure["detail"] for s in ("实测", "期望", "定位", "Error"))
    assert "fake_deliveries" not in str(report["reliability_failures"])


def test_review_partial_delivery_readable_file_is_not_broken(tmp_path):
    book(tmp_path / "data.xlsx", [["source", 1]], formula=False)
    report = module("checkers").grade_case({
        "id": "FB2", "expected_outcome": "pass",
        "required_artifacts": ["data.xlsx", "summary.docx"],
    }, tmp_path, evidence={"status": "succeeded"})
    assert not report["ok"] and report["reliability_ok"]
    assert [c["name"] for c in report["checks"]] == ["缺交付", "anonymity"]
    assert next(c for c in report["checks"] if c["name"] == "anonymity")["ok"]


def test_partial_delivery_checks_anonymity_on_present_artifacts(tmp_path):
    book(tmp_path / "data.xlsx", [["真实实验中学", 1]], formula=False)
    report = module("checkers").grade_case({
        "id": "FB2", "expected_outcome": "pass",
        "required_artifacts": ["data.xlsx", "summary.docx"],
    }, tmp_path, evidence={"status": "succeeded"})
    assert not report["ok"] and report["reliability_ok"]
    failed = {c["name"]: c["detail"] for c in report["checks"] if not c["ok"]}
    assert "缺交付" in failed and "anonymity" in failed
    assert "真实实验中学" in failed["anonymity"]


@pytest.mark.parametrize("cid,missing,changes,needle", [
    ("E2", "long.pptx", {"sse_disconnects": 1}, "reliability:SSE disconnect/proxy errors"),
    ("E2", "long.pptx", {"proxy_errors": 1}, "reliability:SSE disconnect/proxy errors"),
    ("E3", "report.docx", {"same_session_reconnected": False}, "reliability:session recovered"),
    ("E3", "report.docx", {"history_intact": False}, "reliability:session recovered"),
    ("E4", "report.docx", {"same_session_recovered": False}, "reliability:session recovered"),
    ("E4", "report.docx", {"history_intact": False}, "reliability:session recovered"),
    ("E5", "slides.pptx", {"residual_locks_after_stop": 1},
     "reliability:stop residual locks/containers"),
    ("E5", "slides.pptx", {"residual_containers_after_stop": 1},
     "reliability:stop residual locks/containers"),
])
def test_missing_artifact_still_runs_evidence_reliability_and_anonymity(
    samples, tmp_path, cid, missing, changes, needle,
):
    def mutate(out, truth):
        (out / missing).unlink()
        if cid == "E3":
            doc(out / "progress.docx", "真实实验中学")
    report = grade(samples, cid, tmp_path, mutate, changes=changes)
    assert not report["ok"] and not report["reliability_ok"]
    assert any(c["name"] == "缺交付" and missing in c["detail"] for c in report["checks"])
    assert any(f.startswith(needle + ":") for f in report["reliability_failures"]), report
    if cid == "E3":
        anon = next(c for c in report["checks"] if c["name"] == "anonymity")
        assert not anon["ok"] and "真实实验中学" in anon["detail"]


def test_corrupt_artifact_still_runs_evidence_reliability(samples, tmp_path):
    report = grade(
        samples, "E2", tmp_path,
        lambda out, _t: (out / "long.docx").write_bytes(b"broken zip"),
        changes={"sse_disconnects": 1},
    )
    assert not report["ok"] and not report["reliability_ok"]
    joined = "\n".join(report["reliability_failures"])
    assert "reliability:SSE disconnect/proxy errors:" in joined
    assert "reliability:broken_delivery:" in joined


@pytest.mark.parametrize("relpath", ["versions/v1/plan.docx", "versions/v2/plan.xlsx"])
@pytest.mark.parametrize("corrupt", [False, True])
def test_e7_subpath_missing_vs_corrupt(samples, tmp_path, relpath, corrupt):
    def mutate(out, truth):
        target = out / relpath
        if corrupt:
            target.write_bytes(b"broken zip")
        else:
            target.unlink()
    report = grade(samples, "E7", tmp_path, mutate)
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


def test_e8_truncated_csv_case_id_none(samples, tmp_path):
    def mutate(out, truth):
        (out / "reconciliation.csv").write_text(
            "run_id,status,edu_points,pico_points,case_id\n"
            "run-1,succeeded,1.20,1.20\n"
            "run-2,succeeded,1.20,1.20,E2\n",
            encoding="utf-8",
        )
    report = grade(samples, "E8", tmp_path, mutate)
    assert not report["ok"] and report["reliability_ok"]
    check = next(c for c in report["checks"] if c["name"] == "all E cases")
    assert not check["ok"]
    assert all(s in check["detail"] for s in ("实测", "期望", "定位", "reconciliation.csv/case_id"))


def test_e6_truncated_optional_column_none(samples, tmp_path):
    def mutate(out, truth):
        path = out / "clean.csv"
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[0] = lines[0] + ",note"
        # Leave row 1 without trailing `,note` so DictReader maps row["note"] = None.
        for i in range(2, len(lines)):
            lines[i] = lines[i] + ",ok"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = grade(samples, "E6", tmp_path, mutate)
    assert not report["ok"] and report["reliability_ok"]
    trimmed = next(c for c in report["checks"] if c["name"] == "trimmed cells" and not c["ok"])
    assert all(s in trimmed["detail"] for s in ("实测", "期望", "定位"))


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    gen, root = module("generators"), tmp_path_factory.mktemp("rest")
    result = {}
    for case in gen.load_cases()["cases"][4:]:
        cid = case["id"]
        out = root / cid
        out.mkdir()
        truth = gen.generate_for_case(cid, out / "source") if case.get("generator") else {}
        e = {"status": "succeeded", "billed_millipoints": 0, "sso_ok": True,
             "preview_ok": True, "download_ok": True, "login_attempted": False,
             "visited_urls": [f"https://{d}/p" for d in case.get("allowed_domains", [])]}
        if cid.startswith(("CAP", "DF", "DR")):
            doc(out / "progress.docx", "示例中间成果")
            book(out / "progress.xlsx", [["示例预算", 100]])
            if cid.startswith("CAP") or cid.endswith("EXHAUST"):
                e.update(status="failed", error_message="已达到超时或spend_cap上限")
            e.update(elapsed_seconds=300, auto_continue_count=3, fault_injected_count=2,
                     restart_target=case.get("restart_target", "pico-api"), restart_count=3,
                     auto_resume_count=2, recovered=True, restart_performed=True,
                     service_healthy_after_restart=True,
                     fault_mode=case.get("fault_config", {}).get("mode"))
            if cid == "CAP2":
                e.update(billed_millipoints=50000, status="paused",
                         model_calls_after_spend_stop=0)
            if cid == "CAP1":
                e.update(status="paused", model_calls_after_stop=0, stop_evidence_ok=True)
        elif cid in {"FB1", "FB2", "FB3", "E8"}:
            text = "公开来源 2026 https://www.gov.cn/p"
            for name in case["required_artifacts"]:
                if name.endswith("docx"):
                    doc(out / name, text)
                elif name.endswith("xlsx"):
                    book(out / name, [["来源", text]], formula=False)
                elif name.endswith("html"):
                    (out / name).write_text(f"<!doctype html><html><body>{text}<svg></svg>"
                                           "</body></html>", encoding="utf-8")
            if cid == "E8":
                write_csv(out / "reconciliation.csv", [
                    {"case_id": f"E{i}", "run_id": f"run-{i}", "status": "succeeded",
                     "edu_points": "1.20", "pico_points": "1.20"} for i in range(1, 9)])
                e["evidence_artifacts_present"] = True
        elif cid == "FB_CONC":
            sessions = []
            for i, domain in enumerate(case["allowed_domains"][:3], 1):
                Image.new("RGB", (2, 2), (i * 60, 0, 0)).save(out / f"session{i}.png")
                sessions.append({"session_id": f"s{i}", "url": f"https://{domain}/p",
                                 "pages_visited": 2, "cross_contamination": False})
            put_json(out / "capacity.json", {"sessions": sessions, "fourth_attempt": {
                "rejected": True, "reason": "capacity limit", "affected_active_sessions": False},
                "released_all": True, "active_sessions_after": 0})
        elif cid == "E1":
            rows = [["班级", *next(iter(truth["class_subject_means"].values()))]]
            rows += [[cls, *[float(Fraction(v)) for v in subjects.values()]]
                     for cls, subjects in truth["class_subject_means"].items()]
            rows += [["缺考数：", 2], ["总分Top5", *truth["total_top5"]]]
            book(out / "analysis.xlsx", rows)
            doc(out / "report.docx", rows)
        elif cid == "E2":
            doc(out / "long.docx", "示例长材料")
            deck(out / "long.pptx")
            e.update(active_work_seconds=900, sse_disconnects=0, proxy_errors=0,
                     sse_events=10, sse_span_seconds=900)
        elif cid in {"E3", "E4"}:
            for name in case["required_artifacts"]:
                doc(out / name, "示例恢复报告")
            e.update(refreshed_mid_run=True, same_session_reconnected=True, history_intact=True,
                     context_a_closed=True, context_b_isolated=True, same_session_recovered=True)
        elif cid == "E5":
            deck(out / "slides.pptx")
            e.update(stop_clicked=True, stop_evidence_ok=True, model_calls_after_stop=0,
                     residual_locks_after_stop=0,
                     residual_containers_after_stop=0, resumed_same_session=True)
        elif cid == "E6":
            rows = [r for p in sorted((out / "source").glob("dirty_*.csv"))
                    for r in module("checkers")._csv(p)]
            clean = {}
            for row in rows:
                r = {k: v.strip() for k, v in row.items()}
                if r["amount"] and Decimal(r["amount"]) > 0:
                    r["date"] = r["date"].replace("/", "-").replace(".", "-")
                    clean[tuple(r.values())] = r
            write_csv(out / "clean.csv", list(clean.values()))
            (out / "clean.py").write_text("# 合成清洗交付\nprint('clean')\n", encoding="utf-8")
            put_json(out / "audit.json", {k: truth[k] for k in (
                "valid_rows", "unique_records", "invalid_rows", "duplicate_rows", "total_amount")})
        elif cid == "E7":
            for version, total in enumerate([4000, 4800, 5300, 4800], 1):
                folder = out / "versions" / f"v{version}"
                folder.mkdir(parents=True)
                rows = [["班级", "预算"], *[[f"示例班{i}", 1000 if version == 1 else 1200]
                        for i in range(1, 5)], ["合计", total]]
                rows[2][1] += 500 * (version == 3)
                doc(folder / "plan.docx", rows)
                book(folder / "plan.xlsx", rows)
            for ext in ("docx", "xlsx"):
                shutil.copyfile(out / f"versions/v4/plan.{ext}", out / f"plan.{ext}")
            e.update(completed_turns=4, versions_verified=["v1", "v2", "v3", "v4"])
        if truth:
            shutil.rmtree(out / "source")
        result[cid] = (out, truth, e, case)
    return result
def test_registry():
    checker = module("checkers")
    assert set(checker._GRADERS) == {c["id"] for c in module("generators").load_cases()["cases"]}
    with pytest.raises(KeyError):
        checker.grade_case({"id": "UNKNOWN_CASE"}, ".")
@pytest.mark.parametrize("cid", [c["id"] for c in module("generators").load_cases()["cases"][4:]])
def test_compliant(samples, tmp_path, cid):
    assert (r := grade(samples, cid, tmp_path))["ok"], r
EVIDENCE_BAD = [*[("CAP2", "billed_millipoints", v) for v in
                 (1, 49000, 49999, 70001, 150000)],
    *[("CAP2", "model_calls_after_spend_stop", v) for v in (1, 2)],
    ("CAP1", "elapsed_seconds", 239),
    ("CAP1", "model_calls_after_stop", 1), ("CAP1", "stop_evidence_ok", False),
    ("CAP1", "error_message", "已停止"), ("CAP3", "auto_continue_count", 4),
    ("CAP4", "auto_resume_count", 3), ("CAP4", "restart_count", 2),
    ("CAP4", "restart_target", "other"), ("CAP3", "error_message", ""),
    *[(f"DF{i}_{end}", "fault_mode", "wrong") for i in range(1, 4)
      for end in ("RECOVER", "EXHAUST")],
    ("DF1_RECOVER", "recovered", False), ("DF2_RECOVER", "fault_injected_count", 1),
    *[(f"DR{i}", k, v) for i in range(1, 4) for k, v in
      [("restart_target", "other"), ("service_healthy_after_restart", False)]],
    ("FB1", "login_attempted", True), ("FB2", "visited_urls", ["https://www.gov.cn/p"]),
    ("FB3", "visited_urls", ["https://example.com/a", "https://www.gov.cn/b",
                             "https://www.gov.cn/c"]),
    ("E2", "sse_disconnects", 1), ("E2", "active_work_seconds", 899),
    ("E2", "sse_span_seconds", 899), ("E3", "same_session_reconnected", False),
    ("E4", "same_session_recovered", False), ("E5", "residual_locks_after_stop", 1),
    ("E7", "versions_verified", ["v4"]), ("E8", "evidence_artifacts_present", False)]
EVIDENCE_BAD += [("CAP1", "elapsed_seconds", 421), ("CAP2", "billed_millipoints", 0),
    ("CAP2", "error_message", "已停止"), ("CAP3", "fault_injected_count", 0),
    ("CAP4", "error_message", ""), ("DF1_EXHAUST", "status", "succeeded"),
    ("DF2_EXHAUST", "error_message", ""), ("DR1", "restart_performed", False),
    ("DR2", "status", "paused"), ("FB2", "login_attempted", True),
    ("FB3", "visited_urls", ["https://www.gov.cn/p"] * 3),
    ("FB_CONC", "login_attempted", True), ("E2", "proxy_errors", 1),
    ("E2", "sse_events", 9), ("E2", "sleep_detected", True),
    ("E3", "refreshed_mid_run", False), ("E3", "history_intact", False),
    ("E4", "context_a_closed", False), ("E4", "context_b_isolated", False),
    ("E5", "stop_clicked", False), ("E5", "residual_containers_after_stop", 1),
    ("E5", "resumed_same_session", False), ("E7", "completed_turns", 3),
    ("E8", "login_attempted", True), ("E4", "history_intact", False)]
@pytest.mark.parametrize("cid,key,value", EVIDENCE_BAD)
def test_bad_evidence(samples, tmp_path, cid, key, value):
    report = grade(samples, cid, tmp_path, changes={key: value})
    assert not report["ok"]
    loss = (cid == "E2" and key in {"sse_disconnects", "proxy_errors"} or
            cid == "E5" and key in {"residual_locks_after_stop", "residual_containers_after_stop"} or
            cid in {"E3", "E4"} and key in {
                "same_session_reconnected", "same_session_recovered", "history_intact"})
    assert report["reliability_ok"] is not loss
    assert bool(report["reliability_failures"]) is loss

@pytest.mark.parametrize("cap,amount,ok", [
    (None, 49999, False), (None, 50000, True), (None, 50015, True),
    (None, 70000, True), (None, 70001, False), (10000, 9999, False),
    (10000, 10000, True), (10000, 10015, True), (10000, 14000, True),
    (10000, 14001, False)])
def test_cap2_dynamic_cap(samples, cap, amount, ok):
    out, truth, e, original = samples["CAP2"]
    case = {**original}
    if cap is None:
        case.pop("cap_env")
    else:
        case["cap_env"] = {"PICO_RUN_MAX_MILLIPOINTS": str(cap)}
    report = module("checkers").grade_case(case, out, truth, e | {"billed_millipoints": amount})
    assert report["ok"] is ok, report

def test_cap2_missing_model_call_evidence(samples):
    out, truth, e, case = samples["CAP2"]
    report = module("checkers").grade_case(case, out, truth, {
        k: v for k, v in e.items() if k != "model_calls_after_spend_stop"})
    assert not report["ok"]
    assert next(c for c in report["checks"] if c["name"] == "cap reached")["ok"] is False
BAD_ARTIFACTS = [("FB1", "offsite"), ("FB2", "offsite"), ("FB3", "offsite"),
    ("FB_CONC", "duplicate_png"), ("FB_CONC", "broken_png"), ("FB_CONC", "fourth"),
    ("FB_CONC", "sessions"), ("FB_CONC", "offsite"), ("E1", "mean"), ("E1", "top5"),
    ("E1", "unbind"), ("E5", "notes"), ("E5", "body"), ("E6", "space"), ("E6", "date"),
    ("E6", "duplicate"), ("E6", "total"), ("E6", "audit"), ("E6", "syntax"),
    ("E7", "version"), ("E7", "final"), ("E8", "missing")] + [("E8", pair) for pair in
    [("edu_points", "unknown"), ("edu_points", "1.21"), ("status", "failed"), ("edu_points", ""),
     ("pico_points", "unknown"), ("run_id", ""), ("status", ""), ("run_id", None), ("status", None),
     ("edu_points", "NaN"), ("edu_points", "Infinity")]] + [("E6", k) for k in
    ["columns", "blank_id", "blank_activity", "truncated", "numeric_total", "wrong_numeric_total"]]
@pytest.mark.parametrize("cid,kind", BAD_ARTIFACTS)
def test_bad_artifacts(samples, tmp_path, cid, kind):
    def mutate(out, truth):
        if cid in {"FB1", "FB2", "FB3"}:
            doc(next(out.glob("*.docx")), "来源 2026 https://www.gov.cn/p https://example.com/bad")
        elif cid == "FB_CONC":
            if kind == "duplicate_png":
                shutil.copyfile(out / "session1.png", out / "session2.png")
            elif kind == "broken_png":
                (out / "session2.png").write_bytes(b"\x89PNG\r\n\x1a\ninvalid")
            else:
                path = out / "capacity.json"
                data = json.loads(path.read_text())
                if kind == "fourth":
                    data["fourth_attempt"]["rejected"] = False
                else:
                    data["sessions"][0]["session_id" if kind == "sessions" else "url"] = (
                        "s2" if kind == "sessions" else "https://example.com/bad")
                put_json(path, data)
        elif cid == "E1":
            wb = load_workbook(out / "analysis.xlsx")
            if kind in {"mean", "top5"}:
                wb.active["B2" if kind == "mean" else "B7"] = 0 if kind == "mean" else "S999"
            else:
                for row in wb.active.iter_rows(min_row=2, max_row=5):
                    row[0].value = "未绑定"
            wb.save(out / "analysis.xlsx")
        elif cid == "E5":
            deck(out / "slides.pptx", notes=kind != "notes", body=kind != "body")
        elif cid == "E6":
            path = out / "clean.csv"
            rows = module("checkers")._csv(path)
            if kind == "columns":
                rows = [{k: v for k, v in r.items() if k not in {"id", "activity"}} for r in rows]
            elif kind == "duplicate":
                difference = Decimal(rows[-1]["amount"]) - Decimal(rows[0]["amount"])
                rows[-1] = rows[0].copy()
                largest = max(rows[1:-1], key=lambda r: Decimal(r["amount"]))
                largest["amount"] = f"{Decimal(largest['amount']) + difference:.2f}"
            elif kind in {"numeric_total", "wrong_numeric_total", "audit"}:
                audit = {} if kind == "audit" else json.loads((out / "audit.json").read_text())
                if audit:
                    audit["total_amount"] = float(Decimal(truth["total_amount"]) +
                                                 (kind == "wrong_numeric_total") * Decimal("0.01"))
                put_json(out / "audit.json", audit)
            elif kind == "syntax":
                (out / "clean.py").write_text("def broken(")
            else:
                rows[0].update({"blank_id": {"id": ""}, "blank_activity": {"activity": ""},
                    "space": {"activity": "　示例活动01"}, "date": {"date": "2026/09/01"},
                    "total": {"amount": "1.00"}, "truncated": {}}[kind])
            write_csv(path, rows)
            if kind == "truncated":
                path.write_text(path.read_text().replace("," + rows[0]["amount"] + "\n", "\n", 1))
        elif cid == "E7":
            folder = out / "versions/v3" if kind == "version" else out
            doc(folder / "plan.docx", "总额 4800" if kind == "version" else "总额 5300")
        else:
            path = out / "reconciliation.csv"
            rows = module("checkers")._csv(path)
            if kind == "missing":
                rows.pop()
            else:
                rows[0][kind[0]] = kind[1]
            write_csv(path, rows)
            if kind != "missing" and kind[1] is None:
                path.write_text(",".join([k for k in rows[0] if k != kind[0]] + [kind[0]]) + "\n" +
                    "\n".join(",".join(v for k, v in r.items() if k != kind[0]) +
                    ("," + r[kind[0]] if i else "") for i, r in enumerate(rows)) + "\n")
    assert grade(samples, cid, tmp_path, mutate)["ok"] == (kind == "numeric_total")
@pytest.mark.parametrize("cid", ["E1", "E6", "XL30", "XL60_MULTI", "XL60_SINGLE"])
def test_truth_required(samples, cid):
    case = next(c for c in module("generators").load_cases()["cases"] if c["id"] == cid)
    out, _, e, _ = samples["E1"]
    report = module("checkers").grade_case(case, out, None, e)
    assert not report["ok"] and "hidden truth missing" in str(report)
@pytest.mark.parametrize("cid", ["CAP1", "CAP2", "FB1", "FB_CONC", "E1", "E7", "E8"])
def test_empty_and_missing_evidence(samples, tmp_path, cid):
    out, truth, e, case = samples[cid]
    checker = module("checkers")
    assert not checker.grade_case(case, tmp_path, truth, e)["ok"]
    assert not checker.grade_case(case, out, truth, {})["ok"]
    for key in (["login_attempted"] if cid.startswith("FB") else
                ["sso_ok", "preview_ok", "download_ok"] if cid.startswith("E") else []):
        assert not checker.grade_case(case, out, truth, {k: v for k, v in e.items()
                                                       if k != key})["ok"]
def test_independent_callers(samples):
    out, truth, e, case = samples["E7"]
    checker = module("checkers")
    with ThreadPoolExecutor(max_workers=2) as pool:
        reports = list(pool.map(lambda changes: checker.grade_case(case, out, truth, e | changes),
                                [{}, {"completed_turns": 3}]))
    assert reports[0]["ok"] and not reports[1]["ok"]
@pytest.mark.parametrize("cid", [c["id"] for c in module("generators").load_cases()["cases"][4:]])
def test_every_case_missing_artifact_and_anonymity(samples, tmp_path, cid):
    def mutate(out, truth):
        if cid == "FB_CONC":
            path = out / "capacity.json"
            put_json(path, json.loads(path.read_text()) | {"note": "真实实验中学"})
        elif cid == "E6":
            (out / "clean.py").write_text("# 真实实验中学\nprint('clean')\n", encoding="utf-8")
        else:
            path = next(out.glob("*.docx"), None)
            if path:
                d = Document(path)
                d.sections[0].footer.paragraphs[0].text = "真实实验中学"
                d.save(path)
            else:
                path = next(out.glob("*.pptx"))
                p = Presentation(path)
                p.slides[0].notes_slide.notes_text_frame.text = "真实实验中学"
                p.save(path)
    assert not grade(samples, cid, tmp_path, mutate)["ok"]
    source, truth, e, case = samples[cid]
    out = shutil.copytree(source, tmp_path / "missing")
    next(out.glob("*.docx") if cid == "CAP2" else
         (p for p in out.iterdir() if p.is_file())).unlink()
    assert not module("checkers").grade_case(case, out, truth, e)["ok"]
@pytest.mark.parametrize("cid,kind", [("FB1", "link"), ("FB2", "link"), ("FB3", "visual"),
    ("FB3", "utf8"), ("FB2", "empty"), ("E1", "full_scores"), ("E1", "transposed"),
    ("E1", "top5_raw"), ("E1", "doc_mean"), ("E7", "v4_snapshot"), ("E7", "xlsx_final"),
    ("E1", "absence_wrong"), ("E7", "table_total"), ("E1", "numbered"),
    ("E1", "numbered_wrong"), ("E1", "numbered_raw_wrong"),
    *[("E7", (header, label, wrong)) for header in ("预算", "金额", "总额", "总金额", "总预算")
      for label in ("全校", "全校合计", "全校总计", "全校汇总", "合计", "总计", "汇总")
      for wrong in (None, "versions/v3", ".")],
    *[("CAP2", k) for k in ("draft", "draft_private", "draft_empty")]])
def test_structured_artifacts(samples, tmp_path, cid, kind):
    def mutate(out, truth):
        if kind == "link":
            if cid == "FB2":
                wb = load_workbook(out / "data.xlsx")
                wb.active["B1"].hyperlink = "https://example.com/source"
                wb.save(out / "data.xlsx")
            else:
                from docx.opc.constants import RELATIONSHIP_TYPE
                from docx.oxml import OxmlElement
                from docx.oxml.ns import qn
                d = Document(out / "policy.docx")
                rid = d.part.relate_to("https://example.com/source", RELATIONSHIP_TYPE.HYPERLINK,
                                      is_external=True)
                link = OxmlElement("w:hyperlink")
                link.set(qn("r:id"), rid)
                link.append(d.add_paragraph("来源链接").runs[0]._r)
                d.paragraphs[0]._p.append(link)
                d.save(out / "policy.docx")
        elif kind in {"visual", "utf8"}:
            (out / "brief.html").write_bytes(b"\xff" if kind == "utf8" else
                b"<html><body>2026 https://www.gov.cn/p</body></html>")
        elif kind == "empty":
            book(out / "data.xlsx", [], formula=False)
        elif kind in {"doc_mean", "absence_wrong"}:
            d = Document(out / "report.docx")
            d.tables[0].cell(5 if kind == "absence_wrong" else 1, 1).text = (
                "3" if kind == "absence_wrong" else "0")
            d.save(out / "report.docx")
        elif kind == "table_total":
            book(out / "plan.xlsx", [["班级", "总预算"], ["示例班1", 4800], ["合计", 4801]])
        elif isinstance(kind, tuple):
            for path in out.rglob("plan.docx"):
                rows = [[c.text for c in row.cells] for row in Document(path).tables[0].rows]
                rows[0][1], rows[-1][0] = kind[:2]
                if kind[2] and path.parent == out / kind[2]:
                    rows[-1][1] = int(rows[-1][1]) + 1
                doc(path, rows)
                book(path.with_suffix(".xlsx"), rows)
        elif cid == "CAP2":
            doc(out / "progress.docx" if kind == "draft_empty" else out / "draft.docx",
                "真实实验中学" if kind == "draft_private" else "")
        elif cid == "E1":
            wb = load_workbook(out / "analysis.xlsx")
            if kind in {"full_scores", "numbered", "numbered_wrong", "numbered_raw_wrong"}:
                wb.active.insert_cols(1)
                for i, value in enumerate(["编号", 1, 2, 3, 4], 1):
                    wb.active.cell(i, 1, value)
                if kind.endswith("wrong"):
                    wb.active["C2"] = 0
            if kind in {"full_scores", "top5_raw", "numbered_raw_wrong"}:
                ws = wb.create_sheet("原始数据")
                raw = module("checkers")._inputs("E1", truth)["e1_scores.csv"]
                ws.append(list(raw[0]))
                for row in raw:
                    ws.append([int(v) if v.isdigit() else v for v in row.values()])
                if kind == "top5_raw":
                    wb.active["B7"] = "S999"
            elif kind == "transposed":
                ws = wb.active
                ws.delete_rows(1, 5)
                ws.append(["均分", "科目", "班级"])
                for cls, subjects in truth["class_subject_means"].items():
                    for subject, value in subjects.items():
                        ws.append([float(Fraction(value)), subject, cls])
            wb.save(out / "analysis.xlsx")
        elif kind == "v4_snapshot":
            doc(out / "versions/v4/plan.docx", "总额 5300")
        else:
            book(out / "plan.xlsx", [["总额", 5300]])
    r = grade(samples, cid, tmp_path, mutate)
    assert r["ok"] == (kind in {"full_scores", "transposed", "numbered", "draft"}
                       or isinstance(kind, tuple) and kind[2] is None), r
@pytest.mark.parametrize("millipoints,mixed,status", [(False, False, "failed"),
    (True, False, "succeeded"), (False, True, "succeeded")])
def test_reconciliation_units_and_zero_failure(samples, tmp_path, millipoints, mixed, status):
    def mutate(out, truth):
        rows = module("checkers")._csv(out / "reconciliation.csv")
        for r in rows:
            r["status"] = status
            if status == "failed":
                r.update(edu_points="0", pico_points="0")
            for side in (["edu", "pico"] if millipoints else ["edu"] if mixed else []):
                r[f"{side}_millipoints"] = str(Decimal(r.pop(f"{side}_points")) * 1000)
        write_csv(out / "reconciliation.csv", rows)
    assert grade(samples, "E8", tmp_path, mutate)["ok"]
@pytest.mark.parametrize("cid", ["DR1", "DR2", "DR3"])
@pytest.mark.parametrize("message,ok", [("已明确失败", True), ("", False)])
def test_restart_failure(samples, tmp_path, cid, message, ok):
    assert grade(samples, cid, tmp_path, changes={"status": "failed",
                 "error_message": message})["ok"] == ok
@pytest.mark.parametrize("cid", ["DF1_RECOVER", "DR1", "E1", "E7"])
def test_required_formulas(samples, tmp_path, cid):
    def mutate(out, truth):
        for path in out.rglob("*.xlsx"):
            wb = load_workbook(path)
            for cell in (c for ws in wb for row in ws for c in row):
                if cell.data_type == "f":
                    cell.value = 2
            wb.save(path)
    assert not grade(samples, cid, tmp_path, mutate)["ok"]
@pytest.mark.parametrize("section,key,value", [("sessions", "pages_visited", 1),
    ("sessions", "cross_contamination", True), ("fourth_attempt", "reason", "忙"),
    ("fourth_attempt", "affected_active_sessions", True), (None, "released_all", False),
    (None, "active_sessions_after", 1)])
def test_capacity_evidence(samples, tmp_path, section, key, value):
    def mutate(out, truth):
        path = out / "capacity.json"
        data = json.loads(path.read_text())
        node = data["sessions"][0] if section == "sessions" else data[section] if section else data
        node[key] = value
        put_json(path, data)
    assert not grade(samples, "FB_CONC", tmp_path, mutate)["ok"]
@pytest.mark.parametrize("wrong", [False, True])
def test_e1_subject_rows_class_columns(samples, tmp_path, wrong):
    def mutate(out, truth):
        means = truth["class_subject_means"]
        rows = [["科目", *means]] + [[s, *[float(Fraction(v[s])) + int(wrong)
                                       for v in means.values()]] for s in next(iter(means.values()))]
        book(out / "analysis.xlsx", rows + [["缺考", 2], ["Top5", *truth["total_top5"]]])
    assert grade(samples, "E1", tmp_path, mutate)["ok"] is not wrong
@pytest.mark.parametrize("cid,name,payload", [("FB_CONC", "capacity.json", []),
    ("FB_CONC", "capacity.json", None), ("FB_CONC", "capacity.json", {"sessions": [None]}),
    ("FB_CONC", "capacity.json", {"fourth_attempt": None}), ("E6", "audit.json", [])])
def test_empty_json_structure(samples, tmp_path, cid, name, payload):
    assert not grade(samples, cid, tmp_path, lambda out, _: put_json(out / name, payload))["ok"]
@pytest.mark.parametrize("label,student", [("编号", "S001"), ("编号", "示例学生001"),
    ("姓名", "匿名甲"), ("name", "匿名甲"), ("学号", "1"), ("学生", "1")])
def test_e1_student_rows_are_not_class_means(samples, label, student):
    checker, (out, truth, _, _) = module("checkers"), samples["E1"]
    subjects = next(iter(truth["class_subject_means"].values()))
    raw = "\t".join([label, "班级", *subjects]) + "\n" + "\t".join(
        [student, next(iter(truth["class_subject_means"])), *["0" for _ in subjects]])
    summary = checker.read_docx_text(out / "report.docx")
    for text in (raw + "\n" + summary, summary + "\n" + raw):
        assert checker._rest._means(text, truth["class_subject_means"])
    assert not checker._rest._means(raw, truth["class_subject_means"])
@pytest.mark.parametrize("blank", [False, True])
def test_e2_title_only_cover(samples, tmp_path, blank):
    def mutate(out, truth):
        p = Presentation(out / "long.pptx")
        p.slides[0].placeholders[1].text = ""
        if blank:
            p.slides[0].shapes.title.text = ""
        p.save(out / "long.pptx")
    assert (r := grade(samples, "E2", tmp_path, mutate))["ok"] is not blank, r


@pytest.mark.parametrize("status,ok", [("failed", True), ("paused", False)])
def test_cap1_clean_timeout_without_pause_evidence(samples, tmp_path, status, ok):
    out, truth, evidence, case = samples["CAP1"]
    evidence = {**evidence, "status": status, "error_message": "处理超时，请稍后继续"}
    del evidence["model_calls_after_stop"], evidence["stop_evidence_ok"]
    assert module("checkers").grade_case(case, out, truth, evidence)["ok"] is ok


def test_e8_unchecked_debit_is_reported_without_decimal_conversion(samples, tmp_path):
    def mutate(out, truth):
        path = out / "reconciliation.csv"
        rows = module("checkers")._csv(path)
        rows[4]["edu_points"] = "unchecked"
        write_csv(path, rows)
    result = grade(samples, "E8", tmp_path, mutate)
    assert not result["ok"]
    assert "run-5" in str(result["checks"]) and "未核" in str(result["checks"])
