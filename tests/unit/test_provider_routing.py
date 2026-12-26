"""E0/E1/E2: default-path model routing — never send Kimi ids to DeepSeek."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.provider import (
    DEFAULT_DEEPSEEK_MODEL,
    RUBRIC_LANE,
    owned_by_for_model,
    resolve_model_id,
    resolve_provider,
    resolve_provider_for_model,
    runtime_policy_for_model,
    should_circuit_break,
    thinking_extra_body,
)


@pytest.fixture
def deepseek_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)


@pytest.fixture
def both_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-test")
    monkeypatch.setenv("KIMI_MODEL", "kimi-k2.6")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")


def test_product_default_provider_is_deepseek(deepseek_only: None) -> None:
    cfg = resolve_provider()
    assert cfg is not None
    assert cfg.name == "deepseek"
    assert cfg.model == "deepseek-v4-flash"


def test_kimi_ui_default_remounts_to_deepseek_when_no_kimi_key(
    deepseek_only: None,
) -> None:
    """Owner repro: default kimi-k2.6 + DeepSeek-only server must not 404."""
    cfg = resolve_provider_for_model("kimi-k2.6")
    assert cfg is not None
    assert cfg.name == "deepseek"
    model_id = resolve_model_id("kimi-k2.6", cfg)
    assert model_id == DEFAULT_DEEPSEEK_MODEL
    assert model_id != "kimi-k2.6"


def test_deepseek_model_stays_on_deepseek(deepseek_only: None) -> None:
    cfg = resolve_provider_for_model("deepseek-chat")
    assert cfg is not None
    assert cfg.name == "deepseek"
    assert resolve_model_id("deepseek-chat", cfg) == "deepseek-chat"
    assert resolve_model_id("deepseek-reasoner", cfg) == "deepseek-reasoner"


def test_agent_model_uses_product_default(deepseek_only: None) -> None:
    cfg = resolve_provider_for_model("pico-agent")
    assert cfg is not None
    assert cfg.name == "deepseek"
    assert resolve_model_id("pico-agent", cfg) == "deepseek-v4-flash"


def test_pico_fast_flash_deep_reasoner(deepseek_only: None) -> None:
    cfg = resolve_provider_for_model("pico-fast")
    assert cfg is not None
    assert cfg.name == "deepseek"
    assert resolve_model_id("pico-fast", cfg) == "deepseek-v4-flash"
    assert resolve_model_id("pico-deep", cfg) == "deepseek-reasoner"


def test_kimi_model_uses_kimi_when_key_present(both_keys: None) -> None:
    cfg = resolve_provider_for_model("kimi-k2.6")
    assert cfg is not None
    assert cfg.name == "kimi"
    assert resolve_model_id("kimi-k2.6", cfg) == "kimi-k2.6"


def test_preferred_deepseek_when_both_keys(both_keys: None) -> None:
    cfg = resolve_provider()
    assert cfg is not None
    assert cfg.name == "deepseek"


def test_owned_by_is_honest() -> None:
    assert owned_by_for_model("deepseek-chat") == "deepseek"
    assert owned_by_for_model("kimi-k2.6") == "kimi"
    assert owned_by_for_model("pico-agent") == "pico"
    # Never brand DeepSeek rows as pico-kimi
    assert owned_by_for_model("deepseek-chat") != "pico-kimi"


def test_runtime_policy_dual_mode_contract() -> None:
    """Pico 快速 = flash; Pico 深度 = reasoner. LAW #865: no Pico window cap."""
    fast = runtime_policy_for_model("pico-fast")
    deep = runtime_policy_for_model("pico-deep")
    assert fast["ui_model"] == "pico-fast"
    assert deep["ui_model"] == "pico-deep"
    assert fast["backend_model"] == "deepseek-v4-flash"
    assert deep["backend_model"] == "deepseek-reasoner"
    # Flash thinking-off is a DeepSeek empty-200 quirk, not a 12-step/128k cap.
    assert fast["thinking"] is False
    assert deep["thinking"] is True
    assert fast["max_steps"] == deep["max_steps"] == 60
    assert fast["max_tokens"] == deep["max_tokens"] == 32000
    assert fast["max_context"] == deep["max_context"] == 256000
    assert fast["fallback"] == "deepseek-v4-flash"
    assert deep["fallback"] == "deepseek-reasoner"
    assert thinking_extra_body("pico-fast") == {"thinking": {"type": "disabled"}}
    assert thinking_extra_body("pico-deep") == {"thinking": {"type": "enabled"}}
    assert thinking_extra_body("pico-deep", thinking=False) == {
        "thinking": {"type": "disabled"}
    }


def test_thinking_extra_body_gemini_reasoning_effort_low_high(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pico#1320: both lanes think via reasoning_effort now — fast = low, deep =
    high — same for flash and pro; no more DeepSeek thinking.disabled payload."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    # edu-core#3508: New API drops reasoning_effort for gemini-3; the level rides extra_body.google.
    low = {"reasoning_effort": "low", "extra_body": {"google": {"thinking_config": {"thinking_level": "low"}}}}
    high = {"reasoning_effort": "high", "extra_body": {"google": {"thinking_config": {"thinking_level": "high"}}}}
    assert thinking_extra_body("pico-fast") == low
    assert thinking_extra_body("pico-deep") == high
    assert thinking_extra_body("gemini-3.8-flash", thinking=False) == low
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.1-pro")
    assert thinking_extra_body("pico-fast") == low
    # edu-core#3509: the DeepSeek backup under a Gemini primary gets its own wire
    assert thinking_extra_body("deepseek-flash", thinking=False) == {"thinking": {"type": "disabled"}}
    assert thinking_extra_body("deepseek-flash", thinking=True) == {"thinking": {"type": "enabled"}}


def test_gemini_thinking_wire_levels() -> None:
    from pico_orchestrator.provider import gemini_thinking_wire

    def level(effort):
        return gemini_thinking_wire(effort)["extra_body"]["google"]["thinking_config"]["thinking_level"]

    assert [level(e) for e in ("none", "minimal", "low", "medium", "high", "xhigh")] == [
        "minimal", "minimal", "low", "medium", "high", "high",
    ]
    assert gemini_thinking_wire("") == gemini_thinking_wire(None) == gemini_thinking_wire("max") == {}


def test_circuit_breaker_only_in_thinking_on_lane() -> None:
    # Fast lane never trips regardless of repeated empties.
    assert not should_circuit_break(
        tool_exec_count=0,
        repeated_no_progress=10,
        wall_seconds=500.0,
        thinking_on=False,
    )
    # Deep lane: no tool progress twice → trip.
    assert should_circuit_break(
        tool_exec_count=0,
        repeated_no_progress=2,
        wall_seconds=10.0,
        thinking_on=True,
    )
    # Deep lane: long stall with zero tool exec → trip.
    assert should_circuit_break(
        tool_exec_count=0,
        repeated_no_progress=0,
        wall_seconds=200.0,
        thinking_on=True,
    )
    # Deep lane: repeated_no_progress >= 4 → trip even with some tool exec.
    assert should_circuit_break(
        tool_exec_count=1,
        repeated_no_progress=4,
        wall_seconds=20.0,
        thinking_on=True,
    )
    # Healthy deep lane: tool progress resets the counter → no trip.
    assert not should_circuit_break(
        tool_exec_count=3,
        repeated_no_progress=1,
        wall_seconds=60.0,
        thinking_on=True,
    )


def test_coerce_legacy_kimi_pref_onto_deepseek_allowlist() -> None:
    sys.path.insert(0, str(ROOT / "services" / "api"))
    from app.openai_compat import _coerce_default_model
    from app.settings import Settings

    settings = Settings(
        _env_file=None,
        pico_env="production",
        deepseek_api_key="sk-ds",
        pico_model_provider="deepseek",
        pico_allowed_models="pico-fast,pico-deep",
    )
    assert _coerce_default_model("kimi-k2.6", settings) == "deepseek-v4-flash"
    assert _coerce_default_model("deepseek-chat", settings) == "deepseek-chat"
    # When Kimi remains allowlisted, keep it
    dual = Settings(
        _env_file=None,
        pico_env="production",
        deepseek_api_key="sk-ds",
        kimi_api_key="sk-kimi",
        pico_model_provider="deepseek",
        pico_allowed_models="deepseek-v4-flash,kimi-k2.6,pico-fast",
    )
    assert _coerce_default_model("kimi-k2.6", dual) == "kimi-k2.6"


def test_list_models_filters_to_dual_mode_only() -> None:
    """F4: /v1/models exposes exactly pico-fast / pico-deep — old SKUs filtered."""
    import asyncio

    sys.path.insert(0, str(ROOT / "services" / "api"))
    from app.auth import issue_test_token
    from app.openai_compat import list_models
    from app.settings import Settings

    settings = Settings(
        _env_file=None,
        pico_env="production",
        deepseek_api_key="sk-ds",
        pico_model_provider="deepseek",
        # Deliberately broad allowlist including legacy SKUs — must be filtered.
        pico_allowed_models="deepseek-chat,deepseek-reasoner,kimi-k2.6,pico-agent,pico-fast,pico-deep",
    )
    token = issue_test_token(
        school_id="school-a",
        membership_id="member-a",
        settings=settings,
    )

    async def _call() -> dict:
        return await list_models(f"Bearer {token}", settings)

    result = asyncio.run(_call())
    ids = [m["id"] for m in result["data"]]
    assert ids == ["pico-fast", "pico-deep"]
    assert "deepseek-chat" not in ids
    assert "deepseek-reasoner" not in ids
    assert "kimi-k2.6" not in ids
    assert "pico-agent" not in ids

    # Even with no allowlist, the list stays the two product modes.
    dev = Settings(
        _env_file=None,
        pico_env="development",
        deepseek_api_key="sk-ds",
        pico_model_provider="deepseek",
    )
    dev_token = issue_test_token(
        school_id="school-a",
        membership_id="member-a",
        settings=dev,
    )

    async def _call_dev() -> dict:
        return await list_models(f"Bearer {dev_token}", dev)

    dev_result = asyncio.run(_call_dev())
    dev_ids = [m["id"] for m in dev_result["data"]]
    assert set(dev_ids) == {"pico-fast", "pico-deep"}


def test_openai_responses_brain_keeps_gpt_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-aiproxy-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-5.6-sol")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://superaichao.xin/openai")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    from pico_orchestrator.provider import (
        product_backend_model,
        resolve_model_id,
        resolve_provider,
        runtime_policy_for_model,
        uses_openai_responses_brain,
    )

    cfg = resolve_provider()
    assert cfg is not None
    assert uses_openai_responses_brain(cfg)
    assert product_backend_model(deep=False) == "gpt-5.6-sol"
    assert product_backend_model(deep=True) == "gpt-5.6-sol"
    assert resolve_model_id("pico-fast", cfg) == "gpt-5.6-sol"
    assert resolve_model_id("pico-deep", cfg) == "gpt-5.6-sol"
    assert runtime_policy_for_model("pico-fast")["backend_model"] == "gpt-5.6-sol"
    assert runtime_policy_for_model("pico-deep")["backend_model"] == "gpt-5.6-sol"
    assert runtime_policy_for_model("pico-fast")["thinking"] is False
    assert runtime_policy_for_model("pico-deep")["thinking"] is True


def test_gemini_on_new_api_uses_openai_overlay_not_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-newapi-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    monkeypatch.delenv("PICO_BRAIN_DEEP_MODEL", raising=False)
    from pico_orchestrator.provider import (
        is_gemini_model,
        product_backend_model,
        resolve_model_id,
        resolve_provider,
        uses_new_api_openai_overlay,
        uses_openai_responses_brain,
    )

    cfg = resolve_provider()
    assert cfg is not None
    assert is_gemini_model("gemini-3.8-flash")
    assert uses_new_api_openai_overlay(cfg)
    assert not uses_openai_responses_brain(cfg)
    assert product_backend_model(deep=False) == "gemini-3.8-flash"
    # Owner named 3.8 Flash as the brain. Do not invent 2.5-pro for deep.
    assert product_backend_model(deep=True) == "gemini-3.8-flash"
    assert product_backend_model(deep=True) != "gemini-2.5-pro"
    assert resolve_model_id("pico-fast", cfg) == "gemini-3.8-flash"
    assert resolve_model_id("pico-deep", cfg) == "gemini-3.8-flash"


def test_grok_on_new_api_is_openai_responses_brain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-newapi-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "grok-4.6")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    from pico_orchestrator.provider import (
        is_openai_responses_model,
        product_backend_model,
        resolve_model_id,
        resolve_provider,
        uses_openai_responses_brain,
    )

    cfg = resolve_provider()
    assert cfg is not None
    assert is_openai_responses_model("grok-4.6")
    assert uses_openai_responses_brain(cfg)
    assert product_backend_model(deep=False) == "grok-4.6"
    assert resolve_model_id("pico-fast", cfg) == "grok-4.6"


def test_openai_responses_brain_via_new_api_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-newapi-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-5.6-sol")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    from pico_orchestrator.provider import resolve_provider, uses_openai_responses_brain

    cfg = resolve_provider()
    assert cfg is not None
    assert uses_openai_responses_brain(cfg)
    assert cfg.base_url.endswith("/v1")
    assert cfg.model == "gpt-5.6-sol"


def test_deepseek_url_does_not_count_as_openai_responses(
    deepseek_only: None,
) -> None:
    from pico_orchestrator.provider import resolve_provider, uses_openai_responses_brain

    cfg = resolve_provider()
    assert cfg is not None
    assert not uses_openai_responses_brain(cfg)


@pytest.fixture
def deepseek_brain_gemini_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live shape after edu-core#3522: DeepSeek official behind New API is the brain."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-newapi-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PICO_OCR_MODEL", "gemini-3.8-flash")
    monkeypatch.delenv("PICO_BRAIN_DEEP_MODEL", raising=False)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)


def test_deepseek_brain_lanes_name_deepseek_not_legacy_ids(deepseek_brain_gemini_ocr: None) -> None:
    """New API channel 4 maps deepseek-v4-flash / deepseek-reasoner onto Gemini:
    the lanes must name deepseek-flash itself or the switch silently stays on Gemini."""
    from pico_orchestrator.provider import product_backend_model

    cfg = resolve_provider()
    assert cfg is not None
    assert product_backend_model(deep=False) == "deepseek-flash"
    assert product_backend_model(deep=True) == "deepseek-flash"
    assert resolve_model_id("pico-fast", cfg) == "deepseek-flash"
    assert resolve_model_id("pico-deep", cfg) == "deepseek-flash"
    assert runtime_policy_for_model("pico-deep")["backend_model"] == "deepseek-flash"
    # DeepSeek's own thinking switch on the brain lanes
    assert thinking_extra_body("pico-fast", thinking=False) == {"thinking": {"type": "disabled"}}
    assert thinking_extra_body("pico-deep") == {"thinking": {"type": "enabled"}}


def test_ocr_lane_runs_on_ocr_model_with_gemini_wire(deepseek_brain_gemini_ocr: None) -> None:
    from pico_orchestrator.provider import gemini_thinking_wire, ocr_backend_model

    cfg = resolve_provider()
    assert cfg is not None
    assert ocr_backend_model() == "gemini-3.8-flash"
    assert resolve_model_id("pico-ocr", cfg) == "gemini-3.8-flash"
    policy = runtime_policy_for_model("pico-ocr")
    assert policy["backend_model"] == "gemini-3.8-flash"
    assert policy["thinking"] is False
    # Gemini must not get DeepSeek's thinking object (empty content)
    assert thinking_extra_body("pico-ocr", thinking=False) == {
        "reasoning_effort": "low",
        **gemini_thinking_wire("low"),
    }


def test_ocr_lane_without_env_follows_fast_lane(
    deepseek_brain_gemini_ocr: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pico_orchestrator.provider import ocr_backend_model, ocr_verify_backend_model

    monkeypatch.delenv("PICO_OCR_MODEL")
    assert ocr_backend_model() == "deepseek-flash"
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "gpt-6.2-sol")
    assert ocr_verify_backend_model() == "gpt-6.2-sol"
    monkeypatch.delenv("PICO_OCR_VERIFY_MODEL")
    assert ocr_verify_backend_model() == "deepseek-flash"


def test_rubric_lane_follows_rubric_then_ocr_env(deepseek_brain_gemini_ocr: None, monkeypatch) -> None:
    from pico_orchestrator.provider import rubric_backend_model

    monkeypatch.setenv("PICO_RUBRIC_MODEL", "gemini-rubric")
    cfg = resolve_provider_for_model(RUBRIC_LANE)
    assert cfg is not None
    assert resolve_model_id(RUBRIC_LANE, cfg) == "gemini-rubric"
    assert runtime_policy_for_model(RUBRIC_LANE)["backend_model"] == "gemini-rubric"
    monkeypatch.delenv("PICO_RUBRIC_MODEL")
    assert rubric_backend_model() == "gemini-3.8-flash"


def test_exam_read_model_keeps_personal_provider_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from pico_orchestrator.provider import ProviderConfig, exam_read_model, personal_provider_scope

    monkeypatch.setenv("PICO_EXAM_READ_MODEL", "deepseek-flash")
    cfg = ProviderConfig("personal", "sk-test", "https://example.test/v1", "personal-model")

    with personal_provider_scope(cfg):
        assert exam_read_model() == cfg.model


def test_ocr_lane_candidates_keep_deepseek_as_backup(
    deepseek_brain_gemini_ocr: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pico_orchestrator.brain_ha import brain_candidates

    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "gemini-3.8-flash,deepseek-flash,grok-4.6,gpt-5.6-sol")
    assert brain_candidates("deepseek-flash") == ["deepseek-flash", "gemini-3.8-flash", "grok-4.6"]
    assert brain_candidates("gemini-3.8-flash") == ["gemini-3.8-flash", "deepseek-flash", "grok-4.6"]

