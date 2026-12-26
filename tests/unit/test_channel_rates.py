"""Channel costs and unpriced model locks."""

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
)
from pico_orchestrator.gateway import ToolError

SIMPLE = {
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


@pytest.mark.parametrize(
    "kind,model",
    [
        ("llm", "gemini-3.8-flash"),
        ("llm", "grok-4.6"),
        ("image", "gemini-nano-banana-2.1"),
        ("image", "imagen-4.0-fast-generate-001"),
        ("search", "web_search"),
    ],
)
def test_seed_channel_costs_remain_available(monkeypatch, kind, model):
    monkeypatch.delenv("PICO_CHANNEL_RATES", raising=False)
    reset_rate_card()
    assert require_rate(kind=kind, model=model).priced()


def test_channel_cost():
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
    monkeypatch.setenv("PICO_RUBRIC_MODEL", "gemini-3.8-flash")
    rubric = card.find(kind="llm", model="pico-rubric")
    assert rubric is not None and rubric.model == "gemini-3.8-flash"
    monkeypatch.setenv("PICO_RUBRIC_MODEL", "unpriced-rubric-model")
    assert card.find(kind="llm", model="pico-rubric") is None
    # pico#1502: unpriced verify backend must return None (fail-closed), never fall back to gpt-5.6-sol
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "unpriced-verify-model")
    assert card.find(kind="llm", model="pico-ocr-verify") is None
