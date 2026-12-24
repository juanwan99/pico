"""#1506 A2: offline contracts and independently recomputed synthetic gold data."""

import csv
import datetime
import hashlib
import importlib.util
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from openpyxl import load_workbook

PACK = Path(__file__).resolve().parents[2] / "testdata/deep-eval"


@pytest.fixture
def gen():
    spec = importlib.util.spec_from_file_location("deep_generators", PACK / "generators.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def test_generators_without_datetime_utc(gen, tmp_path, monkeypatch):
    gen.generate_for_case("E1", tmp_path / "before")
    monkeypatch.delattr(datetime, "UTC", raising=False)
    spec = importlib.util.spec_from_file_location("deep_generators_py310", PACK / "generators.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.generate_for_case("E1", tmp_path / "after")
    assert (tmp_path / "before/e1_scores.xlsx").read_bytes() == (
        tmp_path / "after/e1_scores.xlsx").read_bytes()


def test_cases_contract(gen):
    doc = gen.load_cases()
    cases = {c["id"]: c for c in doc["cases"]}
    expected = {"XL30", "XL60_MULTI", "XL60_SINGLE", "XL_TTL", "FB_CONC"}
    expected |= {f"{p}{n}" for p, size in [("CAP", 4), ("DR", 3), ("FB", 3), ("E", 8)]
                 for n in range(1, size + 1)}
    expected |= {f"DF{n}_{end}" for n in range(1, 4) for end in ["RECOVER", "EXHAUST"]}
    assert len(doc["cases"]) == len(cases) == 29 and set(cases) == expected
    assert {cid: c["generator"] for cid, c in cases.items() if "generator" in c} == {
        "XL30": "xl30", "XL60_MULTI": "xl60", "XL60_SINGLE": "xl60",
        "E1": "e1_scores", "E6": "e6_dirty"}
    meta = doc["meta"]
    assert (meta["version"], meta["night_window_bj"], meta["cutoff_bj"],
            meta["n_group_concurrency"]) == ("2.1", ["22:00", "03:45"], "03:30", 2)
    assert meta["hard_stop_bj"] == "03:50"
    assert meta["maintenance_window_bj"] == ["04:00", "05:55"]
    domains = {"www.gov.cn", "www.stats.gov.cn", "www.nsfc.gov.cn", "www.mee.gov.cn"}
    assert set(meta["allowed_public_domains"]) == domains
    required = {"id", "group", "title", "night", "rounds", "concurrency", "state_mutating",
                "estimated_minutes", "expected_outcome", "turns", "required_artifacts"}
    for cid, case in cases.items():
        assert required <= case.keys() and case["title"] and case["required_artifacts"]
        assert type(case["state_mutating"]) is bool
        assert case["estimated_minutes"] > 0 and case["rounds"] > 0
        assert all(t["prompt"] for t in case["turns"])
        assert set(case.get("allowed_domains", [])) <= domains
        assert not case["state_mutating"] or case["concurrency"] == 1
        group = case["group"]
        assert case["night"] == (6 if cid in {"XL60_SINGLE", "XL_TTL"} else 5 if group == "C"
                                 else 1 if group.startswith("D") or group == "CAP" else 2)
        assert case["rounds"] == (2 if cid in {"XL30", "XL_TTL"} or group in {"F", "D_RESTART"}
                                  else 1)
        assert case["concurrency"] == (2 if cid in {"XL30", "XL_TTL"} else 1)
        if group in {"CAP", "D_FAULT", "D_RESTART"} or cid == "FB_CONC":
            assert case["state_mutating"]
        if cid.startswith("DF") or cid == "CAP3":
            fault = case["fault_config"]
            assert fault["skip_first"] == 5 and fault["match_any_model"] is True
            assert fault["mode"] == {"1": "empty", "2": "429", "3": "timeout"}.get(cid[2], "empty")
            assert fault["inject_count"] == (2 if cid.endswith("RECOVER") else 0)
            if fault["mode"] == "timeout":
                assert fault["timeout_s"] == 120
        if group == "F" or cid in {"XL_TTL", "E8"}:
            assert case["allowed_domains"]
        outcome = ("pause_or_fail_clean" if cid in {"CAP1", "CAP2"} else "fail_clean"
                   if cid in {"CAP3", "CAP4"} or cid.endswith("EXHAUST") else
                   "pass_or_fail_clean" if group == "D_RESTART" else "pass")
        assert case["expected_outcome"] == outcome
    assert cases["CAP1"]["cap_env"] == {
        "PICO_RUN_MAX_SECONDS": "300", "PICO_RUN_DURABLE_MAX_SECONDS": "300"}
    assert cases["CAP2"]["cap_env"] == {"PICO_RUN_MAX_TOTAL_TOKENS": "50000"}
    assert cases["CAP4"]["restart_count"] == 3
    for cid, target in [("CAP4", "pico-api"), ("DR1", "pico-api"), ("DR2", "pi-runner"),
                        ("DR3", "sandbox-worker")]:
        assert cases[cid]["restart_target"] == target
    assert cases["FB_CONC"]["max_sessions"] == 3
    assert cases["XL_TTL"]["wait_seconds"] == 2400 and len(cases["XL_TTL"]["turns"]) == 2
    assert all(k in cases["XL_TTL"]["turns"][1]["prompt"] for k in
               ["session_id", "window_id", "policy_url", "过期", "重建", "旧产物"])
    assert "ttl_browser.json" in cases["XL_TTL"]["required_artifacts"]
    turns = cases["XL60_MULTI"]["turns"]
    assert len(turns) == 20 and len(cases["XL60_SINGLE"]["turns"]) == 1
    assert turns[4]["attachments"] == ["supplement_budget.csv"]
    assert turns[9]["attachments"] == ["policy_update.txt"]
    assert all(s in turns[0]["prompt"] for s in ["C01", "C02", "C03", "C04", "C05", "C06"])
    assert all(s in turns[11]["prompt"] for s in ["C02", "C03", "推翻"])
    assert all(s in t["prompt"] for t in turns[17:] for s in ["Word", "Excel", "PPT", "CSV"])
    assert "条款" in turns[19]["prompt"]
    assert len(cases["E7"]["turns"]) == 4
    assert "定稿后" in cases["E7"]["turns"][3]["prompt"]


def test_public_multi_page_retrieval_prompts(gen):
    cases = {case["id"]: case for case in gen.load_cases()["cases"]}
    for cid in ("FB1", "FB2", "FB3"):
        assert cases[cid]["title"] == f"公开网多页检索{cid[-1]}"
    assert "至少 3 个不同页面" in cases["FB3"]["turns"][0]["prompt"]


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "parallel", "domain", "empty"])
def test_loader_rejects_invalid_cases(gen, tmp_path, mutation):
    doc = gen.load_cases()
    if mutation == "missing":
        del doc["cases"][0]["title"]
    elif mutation == "duplicate":
        doc["cases"][1]["id"] = doc["cases"][0]["id"]
    elif mutation == "parallel":
        doc["cases"][4]["concurrency"] = 2
    elif mutation == "domain":
        doc["cases"][0]["allowed_domains"] = ["example.com"]
    else:
        doc["cases"][0]["turns"] = []
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        gen.load_cases(path)


@pytest.mark.parametrize("night", [6, 7])
def test_six_nights(gen, tmp_path, night):
    doc = gen.load_cases()
    doc["cases"][0]["night"] = night
    path = tmp_path / "nights.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    if night == 6:
        assert gen.load_cases(path)["cases"][0]["night"] == 6
    else:
        with pytest.raises(ValueError, match="invalid scheduling fields"):
            gen.load_cases(path)


@pytest.mark.parametrize("cid", ["XL30", "XL60_MULTI", "E1", "E6"])
def test_deterministic_artifacts_and_anonymity(gen, tmp_path, monkeypatch, cid):
    # Move wall clock across ZIP's two-second resolution without slowing this test.
    first = tmp_path / "first"
    truth = gen.generate_for_case(cid, first)
    original = time.localtime
    monkeypatch.setattr(time, "localtime", lambda *a: original(1800000000))
    second = tmp_path / "second"
    assert gen.generate_for_case(cid, second) == truth
    digest = lambda d: {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in d.iterdir()}
    assert digest(first) == digest(second)
    assert json.loads((first / "truth.json").read_text()) == truth
    assert truth["seed"] == 20261203
    third = tmp_path / "third"
    assert gen.generate_for_case(cid, third, seed=17) != truth
    for p in [*PACK.iterdir(), *first.iterdir()]:
        if p.suffix == ".xlsx":
            wb = load_workbook(p)
            text = str(list(wb.active.values))
            wb.close()
        else:
            if not p.is_file():
                continue
            text = p.read_text(encoding="utf-8")
        assert not re.search(r"[一-龥]{2,}(?:小学|中学|大学)|PRIVATE KEY|sk-[A-Za-z0-9]{16,}"
                             r"|eyJ[A-Za-z0-9_-]{20,}", text)
    for p in first.glob("*.csv"):
        for row in read_csv(p):
            if "name" in row:
                assert re.fullmatch(r"示例(?:学生\d{3}|教师\d{2})", row["name"])
            assert not any("学校" in v or "中学" in v or "小学" in v for v in row.values())


def test_xl30_truth(gen, tmp_path):
    truth = gen.generate_xl30(tmp_path)
    rows = read_csv(tmp_path / "scores.csv")
    subjects = [k for k in rows[0] if k not in {"id", "name", "grade", "class", "exam"}]
    assert len(subjects) == 6 and len(rows) == 1800
    assert len({r["id"] for r in rows}) == truth["students"] == 600
    assert sorted({r["class"] for r in rows}) == truth["classes"] and len(truth["classes"]) == 18
    assert Counter(r["exam"] for r in rows) == {"期中": 600, "月考": 600, "期末": 600}
    assert {r["name"] for r in rows} == {f"示例学生{i:03d}" for i in range(1, 601)}
    assert sorted(Counter(r["grade"] for r in rows).values()) == [600, 600, 600]
    for exam, gold in truth["exams"].items():
        exam_rows = [r for r in rows if r["exam"] == exam]
        for scope in ["grade", "class", "subject"]:
            for key, values in gold[scope].items():
                selected = exam_rows if scope == "subject" else [r for r in exam_rows if r[scope] == key]
                groups = {key: values} if scope == "subject" else values
                for subject, stats in groups.items():
                    marks = [int(r[subject]) for r in selected]
                    assert stats == {"count": len(marks), "sum": sum(marks),
                                     "mean": str(Fraction(sum(marks), len(marks))),
                                     "pass_rate": str(Fraction(sum(m >= 60 for m in marks), len(marks))),
                                     "excellent_rate": str(Fraction(sum(m >= 85 for m in marks), len(marks)))}
    totals = {(r["id"], r["exam"]): sum(int(r[s]) for s in subjects) for r in rows}
    delta = {sid: totals[sid, "期末"] - totals[sid, "期中"] for sid, _ in totals}
    assert truth["progress_top10"] == sorted(delta, key=lambda sid: (-delta[sid], sid))[:10]
    assert truth["regress_top10"] == sorted(delta, key=lambda sid: (delta[sid], sid))[:10]


def test_xl60_truth(gen, tmp_path):
    truth = gen.generate_xl60(tmp_path)
    teachers = read_csv(tmp_path / "teachers.csv")
    assert {r["name"] for r in teachers} == {f"示例教师{i:02d}" for i in range(1, 41)}
    slots = [(r["id"], r["day"], r["period"]) for r in teachers]
    assert len(slots) == len(set(slots))
    assert len({r["class"] for r in teachers}) == 18 and len(teachers) == 108
    budgets = read_csv(tmp_path / "budget.csv")
    additions = read_csv(tmp_path / "supplement_budget.csv")
    assert len({r["class"] for r in budgets}) == 18
    for grade in {r["grade"] for r in budgets}:
        base = [r for r in budgets if r["grade"] == grade]
        initial = sum(int(r["amount"]) for r in base) * 11 // 10
        revised = sum(int(r["amount"]) for r in base if r["category"] != "交通")
        revised += sum(int(r["amount"]) for r in additions if r["grade"] == grade)
        gold = truth["by_grade"][grade]
        assert gold["initial"] == initial and gold["revised"] == revised
        for category in ["材料", "交通", "场地"]:
            assert gold["initial_items"][category] == sum(int(r["amount"]) for r in base
                                                       if r["category"] == category)
        assert gold["initial_items"]["预备金"] == initial // 11
        assert gold["revised_items"] == {"材料": revised - gold["initial_items"]["场地"],
                                          "场地": gold["initial_items"]["场地"]}
    for stage in ["initial", "revised"]:
        assert truth[f"{stage}_budget"] == sum(g[stage] for g in truth["by_grade"].values())
    assert truth["retained_clause_ids"] == ["C01", "C04", "C05", "C06"]
    assert truth["overturned_clause_ids"] == ["C02", "C03"]
    policy = (tmp_path / "policy_update.txt").read_text()
    assert all(cid in policy for cid in ["C02", "C03"])


def test_e1_truth(gen, tmp_path):
    truth = gen.generate_e1_scores(tmp_path)
    rows = read_csv(tmp_path / "e1_scores.csv")
    assert len(rows) == truth["students"] == 120 and len({r["class"] for r in rows}) == 4
    subjects = list(rows[0])[3:]
    assert len(subjects) == 5 and sum(r[s] == "" for r in rows for s in subjects) == truth["absent"] == 2
    wb = load_workbook(tmp_path / "e1_scores.xlsx", data_only=True)
    assert list(wb.active.values) == [tuple(rows[0])] + [
        (r["id"], r["name"], r["class"], *[int(r[s]) if r[s] else None for s in subjects])
        for r in rows]
    wb.close()
    for cls, stats in truth["class_subject_means"].items():
        for subject, mean in stats.items():
            marks = [int(r[subject]) for r in rows if r["class"] == cls and r[subject]]
            assert mean == str(Fraction(sum(marks), len(marks)))
    totals = {r["id"]: sum(int(r[s] or 0) for s in subjects) for r in rows}
    assert truth["total_top5"] == sorted(totals, key=lambda sid: (-totals[sid], sid))[:5]


def test_e6_truth(gen, tmp_path):
    truth = gen.generate_e6_dirty_tables(tmp_path)
    rows = [r for p in sorted(tmp_path.glob("dirty_*.csv")) for r in read_csv(p)]
    clean, invalid, valid = {}, 0, 0
    assert len(list(tmp_path.glob("dirty_*.csv"))) == 3
    for row in rows:
        r = {k: v.strip() for k, v in row.items()}
        if not r["amount"] or Decimal(r["amount"]) < 0:
            invalid += 1
            continue
        day = date.fromisoformat(r["date"].replace("/", "-").replace(".", "-"))
        valid += 1
        key = (r["id"], day.isoformat(), r["activity"], Decimal(r["amount"]))
        clean[key] = Decimal(r["amount"])
    assert truth == {"seed": 20261203, "raw_rows": len(rows), "valid_rows": valid,
                     "unique_records": len(clean), "invalid_rows": invalid,
                     "duplicate_rows": valid - len(clean), "total_amount": f"{sum(clean.values()):.2f}"}
    assert (len(rows), valid, len(clean), invalid) == (51, 42, 36, 9)


@pytest.mark.parametrize("cid,error", [("UNKNOWN", KeyError), ("E2", ValueError)])
def test_dispatch_rejects_without_writing(gen, tmp_path, cid, error):
    out = tmp_path / "absent"
    with pytest.raises(error):
        gen.generate_for_case(cid, out)
    assert not out.exists()


def test_independent_outputs_for_multiple_callers(gen, tmp_path):
    def generate(person):
        folder = tmp_path / str(person)
        return gen.generate_for_case("E1", folder, seed=person)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(generate, [11, 22]))
    assert [r["seed"] for r in results] == [11, 22]
    assert results[0]["class_subject_means"] != results[1]["class_subject_means"]
    assert all(json.loads((tmp_path / str(p) / "truth.json").read_text()) == result
               for p, result in zip([11, 22], results))
