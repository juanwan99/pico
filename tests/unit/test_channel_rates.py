"""Channel price tags: missing tag locks; points = cost × 2.5 × 1000."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))

from app.channel_rates import (
    cost_micro_yuan,
    load_rate_card,
    require_rate,
    reset_rate_card,
    sell_millipoints,
)
from app.points_meter import format_millipoints, points_from_row
from pico_orchestrator.gateway import ToolError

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
        },
        {
            "id": "t:image",
            "kind": "image",
            "model": "gemini-3.1-flash-image",
            "per_image_yuan": 0.4,
        },
    ],
}


@pytest.fixture(autouse=True)
def _rates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICO_CHANNEL_RATES", json.dumps(SIMPLE))
    reset_rate_card()
    yield
    reset_rate_card()


def test_thousand_input_tokens_cost_point_four_yuan_sells_one_yuan() -> None:
    # 1000 tokens × 400元/百万 = 0.4 元成本 × 2.5 = 1 元 = 1000 积分
    assert (
        points_from_row(
            tokens_unknown=False,
            prompt_tokens=1000,
            completion_tokens=0,
            total_tokens=1000,
            kind="llm",
            model="gpt-5.6-sol",
        )
        == "1000.000"
    )


def test_image_without_tokens_uses_per_image_yuan() -> None:
    # 0.4 元成本 × 2.5 = 1 元 = 1000 积分
    assert (
        points_from_row(
            tokens_unknown=True,
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            extra={"ok": True},
            kind="image",
            model="gemini-3.1-flash-image",
        )
        == "1000.000"
    )


def test_unpriced_model_locks() -> None:
    with pytest.raises(ToolError) as exc:
        require_rate(kind="llm", model="unknown-model")
    assert exc.value.code == "channel.unpriced"


@pytest.mark.parametrize(("model", "price"), [("gpt-6.2-sol", 2), ("gpt-6.1-terra", 1)])
def test_seed_card_uu_codex_models_are_priced(
    monkeypatch: pytest.MonkeyPatch, model: str, price: int
) -> None:
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    monkeypatch.delenv("PICO_CHANNEL_RATES_PATH", raising=False)
    reset_rate_card()
    rate = require_rate(kind="llm", model=model)
    assert rate.input_yuan_per_million == price
    assert rate.output_yuan_per_million == price


def test_seed_card_thousand_input_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()
    # pico#1315 统一价：5 元/百万输入 × 1000 token = 0.005 元 × 100 = 0.500 积分（不看模型成本）
    assert (
        points_from_row(
            tokens_unknown=False,
            prompt_tokens=1000,
            completion_tokens=0,
            total_tokens=1000,
            kind="llm",
            model="gpt-5.6-sol",
        )
        == "0.500"
    )


def test_seed_card_nano_banana_image_is_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()
    # pico#1301：1K 图标价 $0.0336 × 7.3 ≈ 0.245 元 × 2.5 × 100 = 61.25 积分；没登记会报「这一档暂时用不了」
    assert require_rate(kind="image", model="gemini-nano-banana-2.1").per_image_yuan > 0
    assert (
        points_from_row(
            tokens_unknown=True,
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            extra={"ok": True},
            kind="image",
            model="gemini-nano-banana-2.1",
        )
        == "61.250"
    )


def test_seed_card_gemini_and_grok_are_priced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()
    # 成本表照旧要有这一行（没价签就锁），老师价统一：1000 输入 = 0.500 积分
    assert (
        points_from_row(
            tokens_unknown=False,
            prompt_tokens=1000,
            completion_tokens=0,
            total_tokens=1000,
            kind="llm",
            model="gemini-3.8-flash",
        )
        == "0.500"
    )
    assert (
        points_from_row(
            tokens_unknown=False,
            prompt_tokens=1000,
            completion_tokens=0,
            total_tokens=1000,
            kind="llm",
            model="grok-4.6",
        )
        == "0.500"
    )
    gemini_out = points_from_row(
        tokens_unknown=False,
        prompt_tokens=0,
        completion_tokens=1000,
        total_tokens=1000,
        kind="llm",
        model="gemini-3.8-flash",
    )
    # 统一价 10 元/百万输出 × 1000 = 1.000 积分
    assert gemini_out == "1.000"
    gemini_cached = points_from_row(
        tokens_unknown=False,
        prompt_tokens=1000,
        completion_tokens=0,
        total_tokens=1000,
        extra={"cached_tokens": 1000},
        kind="llm",
        model="gemini-3.8-flash",
    )
    # 缓存命中统一 0.5 元/百万，不免费：1000 × 0.5 / 1e6 × 100 = 0.050 积分
    assert gemini_cached == "0.050"


@pytest.mark.parametrize(
    ("model", "input_price", "output_price", "cache_price"),
    [
        ("gemini-3.5-flash", "10.95", "65.7", "1.095"),
        ("gemini-3.1-pro-preview", "14.6", "87.6", "1.46"),
        ("gemini-4-hydrogen", "10.95", "54.75", "0.5475"),
    ],
)
def test_seed_card_new_gemini_models_are_priced(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    input_price: str,
    output_price: str,
    cache_price: str,
) -> None:
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()
    rate = require_rate(kind="llm", model=model)
    assert str(rate.input_yuan_per_million) == input_price
    assert str(rate.output_yuan_per_million) == output_price
    assert str(rate.cache_read_yuan_per_million) == cache_price
    assert points_from_row(
        tokens_unknown=False,
        prompt_tokens=1000,
        completion_tokens=0,
        total_tokens=1000,
        kind="llm",
        model=model,
    ) == "0.500"


def test_sell_markup_two_point_five() -> None:
    card = load_rate_card()
    rate = card.find(kind="llm", model="gpt-5.6-sol")
    assert rate is not None
    cost = cost_micro_yuan(
        rate,
        kind="llm",
        tokens_unknown=False,
        prompt_tokens=1000,
        completion_tokens=0,
        total_tokens=1000,
    )
    assert cost == 400_000  # 0.40 yuan
    assert sell_millipoints(cost) == 1_000_000  # 1000.000 points
    assert format_millipoints(1_000_000) == "1000.000"


def test_seed_card_teacher_price_same_for_every_model_and_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    """pico#1315：老师价不分模型、不分快速深度；4 桶各按统一价，1 元 = 100 积分。"""
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()
    card = load_rate_card(force=True)
    assert card.points_per_yuan == 100

    def pts(model: str) -> str | None:
        # 100 万新输入 + 100 万缓存读 + 100 万缓存写 + 100 万输出 = 5 + 0.5 + 5 + 10 = 20.5 元
        return points_from_row(
            tokens_unknown=False,
            prompt_tokens=3_000_000,
            completion_tokens=1_000_000,
            total_tokens=4_000_000,
            extra={"cached_tokens": 1_000_000, "cache_write_tokens": 1_000_000},
            kind="llm",
            model=model,
        )

    for model in ("gpt-5.6-sol", "gemini-3.8-flash", "grok-4.6", "gpt-4o", "pico-fast", "pico-deep"):
        assert pts(model) == "2050.000", model
    # 没价签的模型照旧锁死，不因为有统一价就放行
    assert pts("unknown-model") is None


def test_seed_card_image_and_search_keep_per_unit_price_on_new_points(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()

    def per_unit(kind: str, model: str) -> str | None:
        return points_from_row(
            tokens_unknown=True,
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            extra={"ok": True},
            kind=kind,
            model=model,
        )

    assert per_unit("image", "imagen-4.0-fast-generate-001") == "36.500"  # 0.146 × 2.5 × 100
    assert per_unit("search", "web_search") == "14.500"  # 0.058 × 2.5 × 100


def test_deepseek_brain_lanes_and_ocr_lane_price_their_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """edu-core#3522: lanes cost what they run on — deepseek-flash for the brain,
    the OCR model for pico-ocr — not the gpt-5.6-sol last resort."""
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-newapi-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PICO_OCR_MODEL", "gemini-3.8-flash")
    monkeypatch.delenv("PICO_BRAIN_DEEP_MODEL", raising=False)
    reset_rate_card()
    card = load_rate_card()
    for lane in ("pico-fast", "pico-deep"):
        rate = card.find(kind="llm", model=lane)
        assert rate is not None and rate.model == "deepseek-flash"
    ocr = card.find(kind="llm", model="pico-ocr")
    assert ocr is not None and ocr.model == "gemini-3.8-flash"
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "gpt-6.2-sol")
    verify = card.find(kind="llm", model="pico-ocr-verify")
    assert verify is not None and verify.model == "gpt-6.2-sol"
    # pico#1502: unpriced verify backend must return None (fail-closed), never fall back to gpt-5.6-sol
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "unpriced-verify-model")
    assert card.find(kind="llm", model="pico-ocr-verify") is None
