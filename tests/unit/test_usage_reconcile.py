"""C1 usage-reconcile: token books, export match, cancel not double-counted."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "usage-reconcile.py"

_spec = importlib.util.spec_from_file_location("usage_reconcile", SCRIPT)
assert _spec is not None and _spec.loader is not None
ur = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ur)


def test_deviation_zero_and_one_percent() -> None:
    assert ur.deviation(0, 0) == 0.0
    assert ur.deviation(100, 100) == 0.0
    assert ur.deviation(100, 101) < 0.02
    assert ur.deviation(100, 90) == 0.1


def test_unknown_tokens_excluded_from_sums() -> None:
    book = ur.pico_token_book(
        [
            {
                "kind": "llm",
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "tokens_unknown": False,
                "idempotency_key": "llm:r1",
            },
            {
                "kind": "llm",
                "prompt_tokens": None,
                "completion_tokens": None,
                "tokens_unknown": True,
                "idempotency_key": "llm:r2",
            },
        ]
    )
    assert book["unknown"] == 1
    assert book["known"] == 1
    assert book["total_tokens"] == 120


def test_pico_token_book_prefers_ledger_total_with_reasoning() -> None:
    book = ur.pico_token_book(
        [
            {
                "kind": "llm",
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 150,
                "tokens_unknown": False,
                "idempotency_key": "llm:r1",
            }
        ]
    )
    assert book["prompt_tokens"] == 100
    assert book["completion_tokens"] == 20
    assert book["total_tokens"] == 150
    assert book["duplicate_idempotency"] == 0


def test_cancel_same_run_is_one_idempotency_key() -> None:
    book = ur.pico_token_book(
        [
            {
                "kind": "llm",
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "tokens_unknown": False,
                "idempotency_key": "llm:run-a",
            },
            {
                "kind": "llm",
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "tokens_unknown": False,
                "idempotency_key": "llm:run-a",
            },
        ]
    )
    assert book["duplicate_idempotency"] == 1
    report = ur.reconcile(pico_book=book, newapi_book=None, export_vs_ledger=None)
    assert report["ok"] is False


def test_reconcile_under_one_percent() -> None:
    pico = {
        "total_tokens": 1000,
        "duplicate_idempotency": 0,
    }
    newapi = {"ok": True, "total_tokens": 1005}
    export = ur.export_matches_ledger(["a", "b"], ["a", "b"])
    report = ur.reconcile(pico_book=pico, newapi_book=newapi, export_vs_ledger=export)
    assert export["deviation"] == 0.0
    assert report["ok"] is True
    assert report["token_deviation"] is not None
    assert report["token_deviation"] < 0.01


def test_newapi_missing_is_honest_not_zero_billed() -> None:
    pico = {"total_tokens": 100, "duplicate_idempotency": 0}
    report = ur.reconcile(
        pico_book=pico,
        newapi_book={"ok": False, "reason": "no logs table", "total_tokens": 0},
        export_vs_ledger=None,
    )
    assert report["token_deviation"] is None
    assert report["ok"] is True


def test_headline_ok_ignores_embed_mix() -> None:
    pico_rows = [
        {
            "kind": "llm",
            "model": "gpt-5.6-sol",
            "prompt_tokens": 800,
            "completion_tokens": 200,
            "tokens_unknown": False,
            "idempotency_key": "llm:r1",
        }
    ]
    newapi_rows = [
        {"model_name": "gpt-5.6-sol", "prompt_tokens": 800, "completion_tokens": 200},
        {"model_name": "embedding-3", "prompt_tokens": 400, "completion_tokens": 0},
    ]
    pico = ur.pico_token_book(pico_rows)
    newapi = ur.newapi_token_book(newapi_rows)
    blended = ur.deviation(pico["total_tokens"], newapi["total_tokens"])
    assert blended > 0.2
    report = ur.reconcile(
        pico_book=pico,
        newapi_book=newapi,
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
    )
    assert report["ok"] is True
    assert report["by_model"]["gpt-5.6-sol"]["comparable"] is True
    assert report["by_model"]["embedding-3"]["comparable"] is False
    assert report["by_model"]["embedding-3"]["lane"] == "embed"


def test_run_join_two_completions_match_one_pico_row() -> None:
    pico_rows = [
        {
            "kind": "llm",
            "model": "gemini-3.8-flash",
            "run_id": "r1",
            "prompt_tokens": 80,
            "completion_tokens": 20,
            "total_tokens": 100,
            "tokens_unknown": False,
            "idempotency_key": "llm:r1",
            "created_at": "2026-09-20 00:00:10",
        }
    ]
    runs = {
        "r1": {
            "id": "r1",
            "started_at": "2026-09-20 00:00:00",
            "ended_at": "2026-09-20 00:01:00",
        }
    }
    t0 = int(datetime(2026, 9, 20, 0, 0, 10, tzinfo=UTC).timestamp())
    newapi_rows = [
        {
            "id": 1,
            "created_at": t0,
            "model_name": "gemini-3.8-flash",
            "prompt_tokens": 50,
            "completion_tokens": 10,
        },
        {
            "id": 2,
            "created_at": t0 + 20,
            "model_name": "gemini-3.8-flash",
            "prompt_tokens": 30,
            "completion_tokens": 10,
        },
        {
            "id": 3,
            "created_at": t0 + 3600,
            "model_name": "gemini-3.8-flash",
            "prompt_tokens": 999,
            "completion_tokens": 1,
        },
        {
            "id": 4,
            "created_at": t0,
            "model_name": "rerank-pro",
            "prompt_tokens": 40,
            "completion_tokens": 0,
        },
    ]
    joined = ur.join_newapi_to_llm_runs(pico_rows, runs, newapi_rows)
    assert joined is not None
    assert joined["assigned_events"] == 2
    assert joined["assigned_tokens"] == 100
    assert joined["unattributed_events"] == 1
    assert joined["unattributed_tokens"] == 1000
    pico = ur.pico_token_book(pico_rows)
    report = ur.reconcile(
        pico_book=pico,
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
        run_join=joined,
    )
    # run-aligned still matches, but the 1000 tokens outside any run are spend nobody recorded
    assert report["by_model"]["gemini-3.8-flash"]["token_deviation"] == 0.0
    assert report["by_model"]["gemini-3.8-flash"]["newapi"]["events"] == 2
    assert report["run_join"]["unattributed_tokens"] == 1000
    assert report["ok"] is False, "a call outside every run window is unrecorded spend (edu-core#4331)"
    assert report["spend"]["pico_calls"] == 2 and report["spend"]["newapi_calls"] == 3
    assert report["spend"]["pico_tokens"] == 100 and report["spend"]["newapi_tokens"] == 1100
    assert "assigned_rows" not in report["run_join"]


def test_unknown_run_spend_is_gated() -> None:
    pico_rows = [
        {
            "kind": "llm",
            "model": "gpt-5.6-sol",
            "run_id": "ok",
            "prompt_tokens": 10,
            "completion_tokens": 0,
            "total_tokens": 10,
            "tokens_unknown": False,
            "idempotency_key": "llm:ok",
            "created_at": "2026-09-20 00:00:05",
        },
        {
            "kind": "llm",
            "model": "gpt-5.6-sol",
            "run_id": "fail",
            "tokens_unknown": True,
            "idempotency_key": "llm:fail",
            "created_at": "2026-09-20 00:00:05",
        },
    ]
    runs = {
        "ok": {"started_at": "2026-09-20 00:00:00", "ended_at": "2026-09-20 00:00:10"},
        "fail": {"started_at": "2026-09-20 00:00:11", "ended_at": "2026-09-20 00:00:20"},
    }
    t_ok = int(datetime(2026, 9, 20, 0, 0, 5, tzinfo=UTC).timestamp())
    t_fail = int(datetime(2026, 9, 20, 0, 0, 15, tzinfo=UTC).timestamp())
    newapi_rows = [
        {"id": 1, "created_at": t_ok, "model_name": "gpt-5.6-sol", "prompt_tokens": 10, "completion_tokens": 0},
        {"id": 2, "created_at": t_fail, "model_name": "gpt-5.6-sol", "prompt_tokens": 80, "completion_tokens": 0},
    ]
    joined = ur.join_newapi_to_llm_runs(pico_rows, runs, newapi_rows)
    assert joined is not None
    report = ur.reconcile(
        pico_book=ur.pico_token_book(pico_rows),
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
        run_join=joined,
    )
    assert report["by_model"]["gpt-5.6-sol"]["token_deviation"] == 0.0
    assert report["by_model"]["gpt-5.6-sol"]["newapi"]["total_tokens"] == 10
    # the failed run spent 80 tokens upstream with no usage in the ledger: that is the gap to find
    assert report["ok"] is False
    assert report["spend"]["call_deviation"] == 0.0
    assert report["spend"]["by_model"]["gpt-5.6-sol"]["pico_unknown_rows"] == 1


@pytest.mark.parametrize(("recorded", "files", "ok"), [
    (52, 4, True),
    (48, 4, False),  # Four file receipts must not cover four missing chat calls.
    (52, 0, True),
    (48, 0, False),
])
def test_spend_separates_ingest_from_gateway_calls(recorded, files, ok) -> None:
    # Hold tokens constant so only the call count can trip the gate.
    pico_rows = [
        {"kind": "llm", "model": "deepseek-flash", "membership_id": f"m{i}",
         "total_tokens": 2600, "extra": {"calls": recorded // 2}, "idempotency_key": f"llm:{i}"}
        for i in range(2)
    ] + [
        {"kind": "api", "source": "kb_ingest", "model": "kb-ingest-file",
         "membership_id": f"m{i % 2}", "tokens_unknown": True, "idempotency_key": f"kb_ingest:{i}"}
        for i in range(files)
    ]
    newapi_rows = [{"model_name": "deepseek-flash", "prompt_tokens": 100} for _ in range(52)]
    report = ur.reconcile(
        pico_book=ur.pico_token_book(pico_rows),
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
    )
    spend = report["spend"]
    assert report["ok"] is spend["ok"] is ok
    assert report["threshold"] == 0.01
    assert spend["pico_tokens"] == spend["newapi_tokens"] == 5200
    assert spend["pico_calls"] == recorded and spend["newapi_calls"] == 52
    assert spend["call_deviation"] == (52 - recorded) / 52
    assert set(spend["by_model"]) == {"deepseek-flash"}
    assert report["pico"]["unknown"] == files
    if files:
        assert spend["non_gateway_calls"] == {"kb-ingest-file": files}
        assert report["by_model"]["kb-ingest-file"]["pico"]["events"] == files
    else:
        assert "non_gateway_calls" not in spend


def test_spend_separates_tools_and_personal_endpoint_from_same_gateway_model() -> None:
    pico_rows = [
        {"kind": "search", "source": tool, "model": tool, "tokens_unknown": True,
         "idempotency_key": f"search:{tool}"}
        for tool in ("web_search", "web_fetch")
    ] + [
        {"kind": "sandbox", "source": "sandbox", "tokens_unknown": True, "idempotency_key": "s"},
        {"kind": "llm", "model": "deepseek-flash", "total_tokens": 30,
         "extra": {"bill_to": "personal", "calls": 2}, "idempotency_key": "llm:own"},
        {"kind": "api", "source": "exam_super_import", "model": "deepseek-flash",
         "total_tokens": 100, "extra": {"calls": 1}, "idempotency_key": "exam_super_import:1"},
    ]
    newapi_rows = [{"model_name": "deepseek-flash", "prompt_tokens": 100}]
    report = ur.reconcile(
        pico_book=ur.pico_token_book(pico_rows),
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
    )
    assert report["ok"] is True
    assert report["pico"]["total_tokens"] == 130
    assert report["spend"]["pico_tokens"] == 100
    assert report["spend"]["pico_calls"] == 1
    assert report["spend"]["non_gateway_calls"] == {
        "web_search": 1, "web_fetch": 1, "sandbox": 1, "personal": 2,
    }


def test_personal_run_window_cannot_claim_missing_gateway_call() -> None:
    now = datetime(2026, 12, 25, tzinfo=UTC)
    pico_rows = [
        {"kind": "llm", "model": "deepseek-flash", "run_id": "own",
         "created_at": now.isoformat(), "extra": {"bill_to": "personal"}},
        {"kind": "llm", "model": "deepseek-flash", "run_id": "old",
         "created_at": (now - timedelta(hours=1)).isoformat()},
    ]
    newapi_rows = [{"model_name": "deepseek-flash", "created_at": int(now.timestamp())}]
    joined = ur.join_newapi_to_llm_runs(pico_rows, {}, newapi_rows)
    assert joined["assigned_events"] == 0
    assert not ur.spend_check(pico_rows, newapi_rows, joined, ur.THRESHOLD)["ok"]


def test_spend_without_gateway_activity() -> None:
    empty = ur.spend_check([], [], None, ur.THRESHOLD)
    assert empty["ok"] and empty["pico_calls"] == empty["newapi_calls"] == 0
    assert "non_gateway_calls" not in empty
    ingest = {"kind": "api", "model": "kb-ingest-file", "tokens_unknown": True}
    assert ur.spend_check([ingest], [], None, ur.THRESHOLD) == {
        **empty, "non_gateway_calls": {"kb-ingest-file": 1},
    }


def test_spend_counts_rows_outside_runs_by_their_calls() -> None:
    """答案抽取不是 run：一次请求一行，extra.calls 记它向上游发了几次（edu-core#4331）。"""
    pico_rows = [
        {
            "kind": "api",
            "source": "exam_answer_extract",
            "model": "deepseek-flash",
            "prompt_tokens": 900,
            "completion_tokens": 300,
            "total_tokens": 1200,
            "tokens_unknown": False,
            "idempotency_key": "exam_answer_extract:s:1",
            "extra": {"calls": 3},
        }
    ]
    newapi_rows = [
        {"id": i, "created_at": 0, "model_name": "deepseek-flash", "prompt_tokens": 300, "completion_tokens": 100}
        for i in range(3)
    ]
    report = ur.reconcile(
        pico_book=ur.pico_token_book(pico_rows),
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
        run_join=ur.join_newapi_to_llm_runs(pico_rows, {}, newapi_rows),
    )
    assert report["ok"] is True
    assert report["spend"]["pico_calls"] == 3 and report["spend"]["token_deviation"] == 0.0
    # the same day before the fix: the row was missing
    report = ur.reconcile(
        pico_book=ur.pico_token_book([]),
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=[],
        newapi_rows=newapi_rows,
    )
    assert report["ok"] is False and report["spend"]["call_deviation"] == 1.0


def test_non_stream_call_inside_run_window_not_double_counted() -> None:
    """读卷（非流式）的调用落在同时段聊天 run 的窗口里，不再被 run 再算一次（edu-core#4331 上线对账 601 vs 591）。"""
    now = datetime(2026, 10, 30, 14, 0, tzinfo=UTC)
    pico_rows = [
        {
            "kind": "llm",
            "run_id": "r1",
            "model": "deepseek-flash",
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "tokens_unknown": False,
            "created_at": now.isoformat(),
            "idempotency_key": "llm:r1",
        },
        {
            "kind": "api",
            "source": "exam_answer_extract",
            "model": "deepseek-flash",
            "prompt_tokens": 600,
            "completion_tokens": 200,
            "total_tokens": 800,
            "tokens_unknown": False,
            "idempotency_key": "exam_answer_extract:req:1",
            "extra": {"calls": 2},
        },
    ]
    runs = {"r1": {"started_at": now.isoformat(), "ended_at": (now + timedelta(seconds=30)).isoformat()}}
    ts = int(now.timestamp()) + 10
    newapi_rows = [
        {"id": 1, "created_at": ts, "model_name": "deepseek-flash", "prompt_tokens": 100, "completion_tokens": 20, "is_stream": 1},
        {"id": 2, "created_at": ts, "model_name": "deepseek-flash", "prompt_tokens": 300, "completion_tokens": 100, "is_stream": 0},
        {"id": 3, "created_at": ts, "model_name": "deepseek-flash", "prompt_tokens": 300, "completion_tokens": 100, "is_stream": 0},
    ]
    joined = ur.join_newapi_to_llm_runs(pico_rows, runs, newapi_rows)
    assert joined["assigned_events"] == 1 and joined["unattributed_events"] == 2
    report = ur.reconcile(
        pico_book=ur.pico_token_book(pico_rows),
        newapi_book=ur.newapi_token_book(newapi_rows),
        export_vs_ledger=None,
        pico_rows=pico_rows,
        newapi_rows=newapi_rows,
        run_join=joined,
    )
    assert report["spend"]["pico_calls"] == 3 and report["spend"]["newapi_calls"] == 3
    assert report["ok"] is True


def test_run_join_skipped_without_run_id() -> None:
    pico_rows = [
        {
            "kind": "llm",
            "model": "gpt-5.6-sol",
            "prompt_tokens": 80,
            "completion_tokens": 20,
            "tokens_unknown": False,
            "idempotency_key": "llm:r1",
        }
    ]
    assert ur.join_newapi_to_llm_runs(pico_rows, {}, [{"model_name": "gpt-5.6-sol"}]) is None


def test_unknown_llm_breakdown_keeps_reason() -> None:
    rows = [
        {
            "kind": "llm",
            "model": "gpt-5.6-sol",
            "tokens_unknown": True,
            "source": "openai_compat",
            "extra": {"reason": "provider_usage_missing", "fail_without_usage": True},
        }
    ]
    out = ur.unknown_llm_breakdown(rows)
    assert len(out) == 1
    assert out[0]["reason"] == "provider_usage_missing"
    assert out[0]["fail_without_usage"] is True


def test_read_pico_and_newapi_sqlite(tmp_path: Path) -> None:
    pico = tmp_path / "pico.db"
    con = sqlite3.connect(pico)
    con.execute(
        """
        CREATE TABLE usage_events (
            id TEXT, kind TEXT, model TEXT, prompt_tokens INT, completion_tokens INT,
            total_tokens INT, tokens_unknown INT, idempotency_key TEXT, extra_json TEXT,
            created_at TEXT
        )
        """
    )
    now = datetime.now(UTC).replace(tzinfo=None)
    con.execute(
        "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("e1", "llm", "gpt-5.6-sol", 80, 20, 100, 0, "llm:r1", "{}", now.isoformat(sep=" ")),
    )
    con.commit()
    con.close()

    newapi = tmp_path / "one-api.db"
    con = sqlite3.connect(newapi)
    con.execute(
        """
        CREATE TABLE logs (
            created_at INT, prompt_tokens INT, completion_tokens INT,
            model_name TEXT, token_name TEXT, type INT
        )
        """
    )
    ts = int(now.timestamp())
    con.execute(
        "INSERT INTO logs VALUES (?,?,?,?,?,?)",
        (ts, 80, 20, "gpt-5.6-sol", "pico-gateway", 2),
    )
    con.commit()
    con.close()

    since = now - timedelta(hours=1)
    until = now + timedelta(hours=1)
    pico_rows = ur.read_pico_usage(pico, since=since, until=until)
    assert pico_rows["ok"] is True
    assert len(pico_rows["rows"]) == 1
    na = ur.read_newapi_logs(
        newapi,
        since_unix=ts - 10,
        until_unix=ts + 10,
        token_name="pico-gateway",
    )
    assert na["ok"] is True
    book_p = ur.pico_token_book(pico_rows["rows"])
    book_n = ur.newapi_token_book(na["rows"])
    report = ur.reconcile(pico_book=book_p, newapi_book=book_n, export_vs_ledger=None)
    assert report["ok"] is True
    assert report["token_deviation"] == 0.0


def test_spend_uses_run_calls_from_ledger() -> None:
    """edu-core#4350: a chat run row carries its answered requests; no run-window guess."""
    pico_rows = [
        {
            "kind": "llm",
            "model": "deepseek-flash",
            "prompt_tokens": 900,
            "completion_tokens": 300,
            "total_tokens": 1200,
            "tokens_unknown": False,
            "idempotency_key": "llm:r1",
            "run_id": "r1",
            "extra": {"calls": 3},
        },
        {
            "kind": "llm",
            "model": "deepseek-flash",
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "tokens_unknown": True,
            "idempotency_key": "llm:r2",
            "run_id": "r2",
            "extra": {"calls": 0, "fail_without_usage": True},
        },
    ]
    newapi_rows = [
        {"id": i, "created_at": 0, "model_name": "deepseek-flash", "prompt_tokens": 300, "completion_tokens": 100}
        for i in range(3)
    ]
    spend = ur.spend_check(pico_rows, newapi_rows, None, 0.01)
    assert spend["ok"] is True
    assert spend["pico_calls"] == 3 and spend["calls_from"] == "ledger"


def test_page_check_per_teacher_and_total() -> None:
    rows = [
        {"school_id": "s1", "membership_id": "m1", "kind": "llm", "total_tokens": 100, "extra": {"calls": 4}},
        {"school_id": "s1", "membership_id": "m1", "kind": "llm", "total_tokens": None, "extra": {"calls": 1}},
        {"school_id": "s1", "membership_id": "m2", "kind": "search", "total_tokens": None, "extra": {}},
        {"school_id": "s2", "membership_id": "m9", "kind": "llm", "total_tokens": 999, "extra": {"calls": 9}},
    ]
    ledger = ur.ledger_month_by_member(rows, "s1")
    page = {
        "month": "2026-10",
        "teachers": [
            {"membership_id": "m1", "used_tokens": 100, "calls": 5},
            {"membership_id": "m2", "used_tokens": 0, "calls": 1},
        ],
        "public_total": {"total_tokens": 0, "calls": 0},
        "school_total": {"total_tokens": 100, "calls": 6},
    }
    assert ur.page_check(page, ledger, 0.01)["ok"] is True
    page["teachers"][0]["used_tokens"] = 0  # the old page: tokens always 0
    got = ur.page_check(page, ledger, 0.01)
    assert got["ok"] is False and got["teachers_off"][0]["membership_id"] == "m1"
    assert ur.beijing_month_bounds("2026-12")[1].isoformat() == "2026-12-31T16:00:00+00:00"


def test_page_splits_member_and_school_for_the_same_teacher() -> None:
    teacher = {"school_id": "s1", "membership_id": "m1", "kind": "llm"}
    rows = [
        {**teacher, "total_tokens": 10, "extra": {"bill_to": "member", "calls": 2}},
        {**teacher, "total_tokens": 20, "extra": {}},
        {**teacher, "total_tokens": 70, "extra": {"bill_to": "school", "calls": 4}},
    ]
    page = {
        "teachers": [{"membership_id": "m1", "used_tokens": 30, "calls": 3}],
        "public_total": {"total_tokens": 70, "calls": 4},
        "school_total": {"total_tokens": 100, "calls": 7},
    }
    ledger = ur.ledger_month_by_member(rows, "s1")
    assert ur.page_check(page, ledger, 0.01)["ok"] is True
    page["school_total"] = {"total_tokens": 30, "calls": 3}
    got = ur.page_check(page, ledger, 0.01)
    assert got["ok"] is False
    assert got["ledger_total"] == {"tokens": 100, "calls": 7}


def test_page_excludes_personal_endpoint_from_teacher_and_school() -> None:
    rows = [{
        "school_id": "s1", "membership_id": "m1", "kind": "llm", "total_tokens": 90,
        "extra": {"bill_to": "personal", "calls": 3},
    }]
    page = {
        "teachers": [{"membership_id": "m1", "used_tokens": 0, "calls": 0}],
        "public_total": {"total_tokens": 0, "calls": 0},
        "school_total": {"total_tokens": 0, "calls": 0},
    }
    got = ur.page_check(page, ur.ledger_month_by_member(rows, "s1"), 0.01)
    assert got["ok"] is True
    assert got["ledger_total"] == {"tokens": 0, "calls": 0}


@pytest.mark.parametrize(("tokens", "calls", "ok"), [
    (100, 100, True), (99, 99, True), (98, 100, False), (100, 98, False),
])
def test_page_only_school_checks_public_even_when_school_total_matches(tokens, calls, ok) -> None:
    rows = [
        {"school_id": school, "membership_id": member, "kind": "llm", "total_tokens": n,
         "extra": {"bill_to": "school", "calls": n}}
        for school, member, n in [("s1", "m1", 40), ("s1", "m2", 60), ("s2", "m3", 80)]
    ]
    page = {
        "teachers": [],
        "public_total": {"total_tokens": tokens, "calls": calls},
        "school_total": {"total_tokens": 100, "calls": 100},
    }
    got = ur.page_check(page, ur.ledger_month_by_member(rows, "s1"), 0.01)
    assert got["ok"] is ok
    assert got["public_total"]["page"] == {"tokens": tokens, "calls": calls}
    assert got["public_total"]["ledger"] == {"tokens": 100, "calls": 100}


def test_page_missing_public_total_fails_even_for_empty_month() -> None:
    page = {"teachers": [], "school_total": {"total_tokens": 0, "calls": 0}}
    ledger = ur.ledger_month_by_member([], "s1")
    got = ur.page_check(page, ledger, 0.01)
    assert got["ok"] is False
    assert got["public_total"]["page"] is None
    assert got["public_total"]["ledger"] == {"tokens": 0, "calls": 0}
    page["public_total"] = {"total_tokens": 0, "calls": 0}
    assert ur.page_check(page, ledger, 0.01)["ok"] is True


def _at(sec: float) -> datetime:
    return datetime(2026, 10, 30, 17, 0, tzinfo=UTC) + timedelta(seconds=sec)


def test_snap_quiet_moves_edge_before_whole_run() -> None:
    """A run's calls come back to back: the edge goes before the first, not into a gap of 5 s."""
    base = _at(0).timestamp()
    spans = [(base - 100, base - 40), (base - 35, base + 30)]
    got = ur.snap_quiet(_at(0), spans, quiet_s=20)
    assert got is not None and got.timestamp() < base - 120
    assert ur.snap_quiet(_at(0), [(base + 60, base + 90)], quiet_s=20) == _at(0)
    busy = [(base - 4000, base + 10)]
    assert ur.snap_quiet(_at(0), busy, quiet_s=20, lookback_s=1800) is None


@pytest.mark.parametrize("token_args", [
    ["--token-name", "pico-gateway"],
    ["--token-name", "pico-gateway", "--token-name", "pico-grading"],
    ["--token-name", "pico-gateway,pico-grading"],
])
def test_main_snaps_window_off_a_straddling_run(tmp_path: Path, capsys, token_args) -> None:
    """edu-core#4350 10-30 13:21: an answer-extract run of 3 calls straddled since; the
    ledger row (end of run) was in, one gateway call was out, so Pico read 1.7% high."""
    pico = tmp_path / "pico.db"
    con = sqlite3.connect(pico)
    con.execute(
        """
        CREATE TABLE usage_events (
            id TEXT, kind TEXT, model TEXT, prompt_tokens INT, completion_tokens INT,
            total_tokens INT, tokens_unknown INT, idempotency_key TEXT, extra_json TEXT,
            created_at TEXT
        )
        """
    )
    con.execute("CREATE TABLE runs (id TEXT, started_at TEXT, ended_at TEXT, created_at TEXT)")

    def naive(sec: float) -> str:
        return _at(sec).replace(tzinfo=None).isoformat(sep=" ")

    con.execute(
        "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("e1", "api", "deepseek-flash", 300, 0, 300, 0, "x:1", '{"calls": 3}', naive(31)),
    )
    con.execute(
        "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("e2", "api", "deepseek-flash", 100, 0, 100, 0, "x:2", '{"calls": 1}', naive(600)),
    )
    con.commit()
    con.close()
    newapi = tmp_path / "one-api.db"
    con = sqlite3.connect(newapi)
    con.execute(
        """
        CREATE TABLE logs (
            created_at INT, use_time INT, prompt_tokens INT, completion_tokens INT,
            model_name TEXT, token_name TEXT, type INT
        )
        """
    )
    for end in (-30, 0, 30):  # three 25 s calls; the asked since (t=-10) cuts the run
        con.execute(
            "INSERT INTO logs VALUES (?,?,?,?,?,?,?)",
            (int(_at(end).timestamp()), 25, 100, 0, "deepseek-flash",
             "pico-grading" if len(token_args) > 2 or "," in token_args[-1]
             else "pico-gateway", 2),
        )
    con.execute(
        "INSERT INTO logs VALUES (?,?,?,?,?,?,?)",
        (int(_at(600).timestamp()), 5, 100, 0, "deepseek-flash", "pico-gateway", 2),
    )
    con.commit()
    con.close()
    argv = [
        "--pico-db", str(pico), "--newapi-db", str(newapi), *token_args,
        "--since", _at(-10).isoformat(), "--until", _at(900).isoformat(),
    ]
    assert ur.main([*argv, "--no-snap"]) == 1
    raw = json.loads(capsys.readouterr().out)
    assert raw["spend"]["pico_calls"] == 4 and raw["spend"]["newapi_calls"] == 3

    assert ur.main(argv) == 0
    snapped = json.loads(capsys.readouterr().out)
    assert snapped["spend"]["pico_calls"] == snapped["spend"]["newapi_calls"] == 4
    assert snapped["window"]["snapped_to_quiet"] == {"since": True, "until": True}
    assert snapped["window"]["asked"]["since"] == _at(-10).isoformat()


@pytest.fixture
def multi_token_dbs(tmp_path: Path) -> tuple[Path, Path]:
    """Chat plus grading for two members; unrelated tokens share the same time window."""
    pico = tmp_path / "pico.db"
    with sqlite3.connect(pico) as con:
        con.execute("""
            CREATE TABLE usage_events (
                id TEXT, kind TEXT, model TEXT, prompt_tokens INT, completion_tokens INT,
                total_tokens INT, tokens_unknown INT, idempotency_key TEXT, extra_json TEXT,
                created_at TEXT, membership_id TEXT
            )
        """)
        for event, model, tokens, calls, lane, member, end in [
            ("chat", "gemini-3.8-flash", 200, 2, "chat", "m1", 100),
            ("grading1", "gemini-3.8-flash", 100, 1, "grading", "m2", 200),
            ("grading2", "gpt-6.1-terra", 100, 1, "grading", "m2", 260),
        ]:
            con.execute(
                "INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (event, "llm", model, tokens, 0, tokens, 0, f"llm:{event}",
                 json.dumps({"calls": calls, "lane": lane}),
                 _at(end).replace(tzinfo=None).isoformat(sep=" "), member),
            )
    newapi = tmp_path / "one-api.db"
    with sqlite3.connect(newapi) as con:
        con.execute("""
            CREATE TABLE logs (
                created_at INT, use_time INT, prompt_tokens INT, completion_tokens INT,
                model_name TEXT, token_name TEXT, type INT
            )
        """)
        for end, used, model, token in [
            (100, 10, "gemini-3.8-flash", "pico-gateway"),
            (100, 10, "gemini-3.8-flash", "pico-gateway"),
            (200, 100, "gemini-3.8-flash", "pico-grading"),
            (260, 30, "gpt-6.1-terra", "pico-grading"),
            (400, 390, "embedding-3", "pico-kb"),
            (500, 490, "gemini-3.8-flash", "模型测试"),
        ]:
            con.execute(
                "INSERT INTO logs VALUES (?,?,?,?,?,?,?)",
                (int(_at(end).timestamp()), used, 100, 0, model, token, 2),
            )
    return pico, newapi


@pytest.mark.parametrize(("argv", "expected"), [
    ([], []),
    (["--token-name", "pico-gateway"], ["pico-gateway"]),
    (["--token-name", "", "--token-name", " , "], []),
    (["--token-name", "pico-gateway", "--token-name", "pico-grading"],
     ["pico-gateway", "pico-grading"]),
    (["--token-name", " pico-gateway, ,pico-grading,pico-gateway,",
      "--token-name", "pico-grading", "--token-name", ""],
     ["pico-gateway", "pico-grading"]),
])
def test_token_name_cli_parsing(argv, expected) -> None:
    assert ur._parse_args(argv).token_name == expected


@pytest.mark.parametrize(("token_name", "expected"), [
    (None, ["pico-gateway", "pico-gateway", "pico-grading", "pico-grading",
            "pico-kb", "模型测试"]),
    ("", ["pico-gateway", "pico-gateway", "pico-grading", "pico-grading",
          "pico-kb", "模型测试"]),
    ([], ["pico-gateway", "pico-gateway", "pico-grading", "pico-grading",
          "pico-kb", "模型测试"]),
    (["", " , "], ["pico-gateway", "pico-gateway", "pico-grading", "pico-grading",
                    "pico-kb", "模型测试"]),
    ("pico-gateway", ["pico-gateway", "pico-gateway"]),
    ([" pico-gateway,", "pico-gateway", ""], ["pico-gateway", "pico-gateway"]),
    (["pico-gateway", "pico-grading"],
     ["pico-gateway", "pico-gateway", "pico-grading", "pico-grading"]),
    (" pico-gateway, ,pico-grading,pico-gateway,",
     ["pico-gateway", "pico-gateway", "pico-grading", "pico-grading"]),
])
def test_readers_use_same_token_filter(multi_token_dbs, token_name, expected) -> None:
    pico, newapi = multi_token_dbs
    logs = ur.read_newapi_logs(
        newapi, since_unix=int(_at(0).timestamp()), until_unix=int(_at(600).timestamp()),
        token_name=token_name,
    )
    assert logs["ok"] is True
    assert sorted(row["token_name"] for row in logs["rows"]) == sorted(expected)
    spans = ur.read_busy_spans(newapi, pico, lo=_at(0), hi=_at(600), token_name=token_name)
    durations = {100: 10, 200: 100, 260: 30, 400: 390, 500: 490}
    assert sorted(spans) == sorted(
        (_at(end).timestamp() - durations[end], _at(end).timestamp())
        for row in logs["rows"]
        for end in [int(row["created_at"] - _at(0).timestamp())]
    )
    if set(expected) == {"pico-gateway", "pico-grading"}:
        # Grading is still in flight at 150; excluded long probes must not move the edge.
        quiet = ur.snap_quiet(_at(150), spans)
        assert _at(69.99) < quiet < _at(70)
    elif set(expected) == {"pico-gateway"}:
        assert ur.snap_quiet(_at(150), spans) == _at(150)


@pytest.mark.parametrize("token_args", [
    ["--token-name", "pico-gateway", "--token-name", "pico-grading"],
    ["--token-name", "pico-gateway,pico-grading"],
    ["--token-name", " pico-gateway,,pico-grading,pico-gateway, ",
     "--token-name", "pico-grading", "--token-name", ""],
])
def test_main_merges_chat_and_grading(multi_token_dbs, capsys, token_args) -> None:
    pico, newapi = multi_token_dbs
    assert ur.main([
        "--pico-db", str(pico), "--newapi-db", str(newapi), *token_args,
        "--since", _at(0).isoformat(), "--until", _at(600).isoformat(),
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["spend"]["ok"] is True
    assert report["spend"]["token_deviation"] == report["spend"]["call_deviation"] == 0.0
    assert report["spend"]["pico_tokens"] == report["spend"]["newapi_tokens"] == 400
    assert report["spend"]["pico_calls"] == report["spend"]["newapi_calls"] == 4
    assert report["newapi"]["events"] == 4  # identical chat rows remain separate calls
    assert set(report["by_model"]) == {"gemini-3.8-flash", "gpt-6.1-terra"}


@pytest.mark.parametrize("with_tables", [False, True])
@pytest.mark.parametrize("token_name", [None, "", [], ["", " , "],
                                       "pico-gateway", ["pico-gateway", "pico-grading"]])
def test_empty_newapi_readers(tmp_path: Path, with_tables, token_name) -> None:
    pico, newapi = tmp_path / "pico.db", tmp_path / "one-api.db"
    with sqlite3.connect(pico):
        pass
    with sqlite3.connect(newapi) as con:
        if with_tables:
            con.execute("""
                CREATE TABLE logs (created_at INT, use_time INT, prompt_tokens INT,
                                   completion_tokens INT, token_name TEXT)
            """)
    logs = ur.read_newapi_logs(
        newapi, since_unix=0, until_unix=100, token_name=token_name,
    )
    assert logs["ok"] is with_tables and logs["rows"] == []
    assert ur.read_busy_spans(
        newapi, pico, lo=_at(0), hi=_at(600), token_name=token_name,
    ) == []
