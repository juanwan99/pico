"""Points meter: channel cost × 2.5 × 1000, no wallet."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))

from app.channel_rates import reset_rate_card
from app.points_meter import (
    milli_from_row,
    points_from_row,
    points_from_tokens,
    quote_points_from_input_len,
    quote_units_from_input_len,
    resident_quote_floor,
    tokens_from_row,
)

SIMPLE = {
    "sell_markup": 2.5,
    "points_per_yuan": 1000,
    "channels": [
        {
            "id": "t:llm",
            "kind": "llm",
            "model": "gpt-5.6-sol",
            "input_yuan_per_million": 400,
            "output_yuan_per_million": 400,
            "cache_read_yuan_per_million": 40,
            "cache_write_yuan_per_million": 500,
        }
    ],
}


@pytest.fixture(autouse=True)
def _rates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICO_CHANNEL_RATES", json.dumps(SIMPLE))
    reset_rate_card()
    yield
    reset_rate_card()


def test_thousand_fresh_input_is_one_yuan_sell() -> None:
    assert points_from_tokens(1000) == "1000.000"


def test_zero_tokens() -> None:
    assert points_from_tokens(0) == "0.000"


def test_unknown_row_has_no_tokens() -> None:
    assert (
        tokens_from_row(
            tokens_unknown=True,
            total_tokens=12,
            prompt_tokens=4,
            completion_tokens=8,
        )
        is None
    )
    assert (
        points_from_row(
            tokens_unknown=True,
            total_tokens=12,
            prompt_tokens=4,
            completion_tokens=8,
            kind="llm",
            model="gpt-5.6-sol",
        )
        is None
    )


def test_quote_covers_resident_even_when_empty() -> None:
    empty = quote_points_from_input_len(0)
    short = quote_points_from_input_len(14)
    assert empty != "0.000"
    assert short != empty
    assert empty.count(".") == 1


def test_quote_teacher_text_alone_is_opt_in() -> None:
    assert quote_points_from_input_len(0, resident_tokens=0) == "0.000"
    quoted = quote_points_from_input_len(40, resident_tokens=0)
    assert quoted != "0.000"
    assert quote_units_from_input_len(14) == 8


def test_quote_does_not_expose_scale_in_string() -> None:
    quoted = quote_points_from_input_len(1000)
    assert "×" not in quoted
    assert "token" not in quoted.lower()
    assert str(resident_quote_floor()) not in quoted


def test_physical_tokens_keep_provider_total() -> None:
    n = tokens_from_row(
        tokens_unknown=False,
        prompt_tokens=8393,
        completion_tokens=25,
        total_tokens=8418,
    )
    assert n == 8418


def test_cache_hit_cheaper_than_fresh() -> None:
    fresh = points_from_row(
        tokens_unknown=False,
        prompt_tokens=8000,
        completion_tokens=0,
        total_tokens=8000,
        extra={"cached_tokens": 0},
        kind="llm",
        model="gpt-5.6-sol",
    )
    cached = points_from_row(
        tokens_unknown=False,
        prompt_tokens=8000,
        completion_tokens=0,
        total_tokens=8000,
        extra={"cached_tokens": 7680},
        kind="llm",
        model="gpt-5.6-sol",
    )
    assert fresh is not None and cached is not None
    assert float(cached) < float(fresh)


def test_reasoning_is_not_billed_again() -> None:
    extra = {"cached_tokens": 0, "reasoning_tokens": 25}
    assert (
        points_from_row(
            tokens_unknown=False,
            prompt_tokens=10,
            completion_tokens=25,
            total_tokens=35,
            extra=extra,
            kind="llm",
            model="gpt-5.6-sol",
        )
        == points_from_row(
            tokens_unknown=False,
            prompt_tokens=10,
            completion_tokens=25,
            total_tokens=35,
            extra={"cached_tokens": 0},
            kind="llm",
            model="gpt-5.6-sol",
        )
    )


def test_quote_tracks_last_weighted_bill() -> None:
    actual = points_from_row(
        tokens_unknown=False,
        prompt_tokens=8393,
        completion_tokens=25,
        total_tokens=8418,
        kind="llm",
        model="gpt-5.6-sol",
    )
    milli = milli_from_row(
        tokens_unknown=False,
        prompt_tokens=8393,
        completion_tokens=25,
        total_tokens=8418,
        kind="llm",
        model="gpt-5.6-sol",
    )
    quoted = quote_points_from_input_len(14, resident_milli=milli)
    assert actual is not None and quoted is not None
    assert float(quoted) >= float(actual)


def test_api_row_with_chat_model_pays_its_tokens() -> None:
    """Exam extract logs kind=api + the chat model it called; it was 0 points."""
    row = {"tokens_unknown": False, "prompt_tokens": 1000, "completion_tokens": 0, "total_tokens": 1000}
    as_api = points_from_row(**row, extra={"bill_to": "school"}, kind="api", model="gpt-5.6-sol")
    assert as_api == points_from_row(**row, kind="llm", model="gpt-5.6-sol") == "1000.000"
    assert points_from_row(**row, kind="api", model="no-such-model") is None


def test_api_row_without_model_is_not_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed exam extract (no model, no tokens) once matched the sole api rate."""
    card = {**SIMPLE, "channels": [{"id": "t:kb", "kind": "api", "model": "kb-ingest-file", "per_call_yuan": 0.02}]}
    monkeypatch.setenv("PICO_CHANNEL_RATES", json.dumps(card))
    reset_rate_card()
    row = {"tokens_unknown": True, "prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
    assert points_from_row(**row, extra={"bill_to": "member"}, kind="api", model=None) is None
    assert points_from_row(**row, extra={"query_count": 1}, kind="api", model="kb-ingest-file") == "50.000"


@pytest.mark.parametrize("status,expected", [("failed", "0.000"), ("cancelled", "1000.000"),
                                            ("paused", "1000.000"), ("succeeded", "1000.000")])
def test_run_outcome_prices_without_changing_provider_tokens(status, expected):
    row = {"tokens_unknown": False, "prompt_tokens": 1000, "completion_tokens": 0, "total_tokens": 1000}
    assert points_from_row(**row, kind="llm", model="gpt-5.6-sol",
                           extra={"status": status}) == expected
    assert tokens_from_row(**row) == 1000
    assert points_from_row(**row, kind="llm", model="gpt-5.6-sol",
                           extra={"status": status, "bill_to": "personal"}) == "0.000"


def test_failed_run_keeps_unpriced_and_not_ok_rows_none(monkeypatch: pytest.MonkeyPatch) -> None:
    card = {
        **SIMPLE,
        "channels": [
            *SIMPLE["channels"],
            {"id": "t:search", "kind": "search", "model": "web_search", "per_call_yuan": 0.02},
        ],
    }
    monkeypatch.setenv("PICO_CHANNEL_RATES", json.dumps(card))
    reset_rate_card()
    unknown = {
        "tokens_unknown": True,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
    }
    assert points_from_row(**unknown, kind="sandbox", model=None, extra={"status": "failed", "ok": True}) is None
    assert points_from_row(**unknown, kind="api", model=None, extra={"status": "failed"}) is None
    assert points_from_row(**unknown, kind="search", model="web_search",
                           extra={"status": "failed", "ok": False}) is None
    assert points_from_row(**unknown, kind="llm", model="gpt-5.6-sol",
                           extra={"status": "failed"}) == "0.000"
    assert points_from_row(**unknown, kind="search", model="web_search",
                           extra={"status": "failed", "ok": True}) == "0.000"
