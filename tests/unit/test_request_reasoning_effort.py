"""#1183 / #1186: per-request `reasoning_effort`, Pi fast lane thinking off on
the wire for Gemini flash, and `revision` on the tip/health probes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.openai_compat import (
    ChatCompletionRequest,
    _caps_with_request_thinking,
    _caps_with_sidebar_thinking,
    _direct_thinking,
    _thinking_override,
)
from pico_orchestrator.provider import thinking_extra_body
from pico_orchestrator.run_types import RunCaps
from pico_orchestrator.true_pi.client import SubprocessTransport, true_pi_models_document
from test_openai_compat_rail_trial import rail_client as rail_client_fixture

reasoning_client = rail_client_fixture


def test_request_accepts_openai_reasoning_effort_field() -> None:
    body = ChatCompletionRequest.model_validate(
        {"messages": [{"role": "user", "content": "转写"}], "reasoning_effort": "none"}
    )
    assert body.reasoning_effort == "none"
    assert ChatCompletionRequest.model_validate({"messages": []}).reasoning_effort is None


def test_thinking_override_values() -> None:
    assert _thinking_override(None) is None
    assert _thinking_override("") is None
    assert _thinking_override("none") is False
    assert _thinking_override("NONE") is False
    assert _thinking_override("off") is False
    for level in ("minimal", "low", "medium", "high", "xhigh"):
        assert _thinking_override(level) is True
    # Unknown words never flip the lane.
    assert _thinking_override("banana") is None


def test_direct_path_thinking_choice() -> None:
    # json_only without the field stays off; a named level is honored (edu-core#4576).
    assert _direct_thinking(json_only=True, override=None) is False
    assert _direct_thinking(json_only=True, override=False) is False
    assert _direct_thinking(json_only=True, override=True) is True
    # Old callers (no field) keep the lane default.
    assert _direct_thinking(json_only=False, override=None) is None
    assert _direct_thinking(json_only=False, override=False) is False
    assert _direct_thinking(json_only=False, override=True) is True


def test_pi_caps_honor_request_and_sidebar_still_wins() -> None:
    fast = RunCaps(thinking_on=False)
    deep = RunCaps(thinking_on=True)
    assert _caps_with_request_thinking(fast, None) is fast
    assert _caps_with_request_thinking(deep, False).thinking_on is False
    assert _caps_with_request_thinking(fast, True).thinking_on is True
    # A sidebar turn stays on the fast lane but keeps the level it named (edu-core#11560).
    rail = _caps_with_sidebar_thinking(_caps_with_request_thinking(fast, True, "Medium"), edu_sidebar=True)
    assert (rail.thinking_on, rail.thinking_level) == (False, "medium")


def test_fast_lane_thinks_low_on_both_wires() -> None:
    """pico#1320 (owner 10-16): fast lane thinks lightly, deep lane thinks hard."""
    assert thinking_extra_body("gemini-3.8-flash", thinking=False)["reasoning_effort"] == "low"
    assert thinking_extra_body("gemini-3.8-flash", thinking=True)["reasoning_effort"] == "high"
    # edu-core#3508: the level New API forwards to Gemini 3
    assert thinking_extra_body("gemini-3.8-flash", thinking=False)["extra_body"] == {
        "google": {"thinking_config": {"thinking_level": "low"}}
    }
    doc = true_pi_models_document(
        provider="openai",
        model="gemini-3.8-flash",
        max_context=128_000,
        max_tokens=32_000,
        base_url="http://127.0.0.1:3000/v1",
        api="openai-completions",
        thinking=False,
    )
    model = doc["providers"]["openai"]["models"][0]
    assert model["reasoning"] is True
    assert "samplingParams" not in model
    assert model["thinkingLevelMap"]["low"] == "low"


def test_named_level_reaches_gemini() -> None:
    """edu-core#5603: 细则生成 asks medium; sent as high it thought the whole 16k away."""
    wire = thinking_extra_body("gemini-3.8-flash", thinking=True, effort="medium")
    assert wire["reasoning_effort"] == "medium"
    assert wire["extra_body"] == {"google": {"thinking_config": {"thinking_level": "medium"}}}
    assert thinking_extra_body("gemini-3.8-flash", thinking=True, effort="HIGH")["reasoning_effort"] == "high"
    # Off stays low whatever the word; no or unknown level keeps the lane's high.
    assert thinking_extra_body("gemini-3.8-flash", thinking=False, effort="none")["reasoning_effort"] == "low"
    assert thinking_extra_body("gemini-3.8-flash", thinking=True, effort=None)["reasoning_effort"] == "high"
    assert thinking_extra_body("gemini-3.8-flash", thinking=True, effort="banana")["reasoning_effort"] == "high"


def test_named_level_reaches_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    """pico#1974: with no level on the wire DeepSeek thinks at its default (high), so a named low ran as high."""
    # As a backup under a Gemini primary, then as the lane's own model.
    for model, primary in (("deepseek-flash", "gemini-3.8-flash"), ("pico-fast", "deepseek-flash")):
        monkeypatch.setenv("DEEPSEEK_MODEL", primary)
        for level in ("low", "medium", "HIGH"):
            assert thinking_extra_body(model, thinking=True, effort=level) == {
                "thinking": {"type": "enabled"},
                "reasoning_effort": level.lower(),
            }
        # Off stays off; no or unknown level keeps DeepSeek's own default.
        assert thinking_extra_body(model, thinking=False, effort="none") == {"thinking": {"type": "disabled"}}
        for level in (None, "banana"):
            assert thinking_extra_body(model, thinking=True, effort=level) == {"thinking": {"type": "enabled"}}


def test_pi_deep_lane_and_non_flash_do_not_pin_budget_zero() -> None:
    deep = true_pi_models_document(
        provider="openai",
        model="gemini-3.8-flash",
        max_context=256_000,
        max_tokens=32_000,
        api="openai-completions",
        thinking=True,
    )["providers"]["openai"]["models"][0]
    assert deep["reasoning"] is True
    assert "samplingParams" not in deep
    pro = true_pi_models_document(
        provider="openai",
        model="gemini-3.8-pro",
        max_context=128_000,
        max_tokens=8_000,
        api="openai-completions",
        thinking=False,
    )["providers"]["openai"]["models"][0]
    assert "samplingParams" not in pro
    gpt = true_pi_models_document(
        provider="openai",
        model="gpt-5.6-sol",
        max_context=128_000,
        max_tokens=8_000,
        api="openai-responses",
        thinking=False,
    )["providers"]["openai"]["models"][0]
    assert "samplingParams" not in gpt


def test_written_models_json_lets_the_fast_lane_think(tmp_path: Path) -> None:
    t = SubprocessTransport(
        session_dir=tmp_path / "sess-flash-off",
        tool_url="http://127.0.0.1:1",
        tool_token="tok",
        run_id="r-flash-off",
        provider="openai",
        model="gemini-3.8-flash",
        thinking=False,
        max_context=128_000,
        max_tokens=8_000,
        base_url="http://127.0.0.1:3000/v1",
        api="openai-completions",
    )
    written = json.loads((t.prepare_agent_home() / "models.json").read_text(encoding="utf-8"))
    model = written["providers"]["openai"]["models"][0]
    assert model["reasoning"] is True
    assert "samplingParams" not in model


def test_tip_and_health_expose_revision() -> None:
    import asyncio

    from app import main as m

    tip = asyncio.run(m.meta_tip())
    assert tip["revision"] == tip["git_sha"]
    assert len(tip["git_sha"]) >= 7



def test_request_caps_do_not_change_lane_defaults_or_leak_between_requests() -> None:
    from app.openai_compat import _caps_with_sidebar

    base = RunCaps(thinking_on=True)
    off = _caps_with_request_thinking(base, _thinking_override("none"))
    assert off.thinking_on is False
    assert off.thinking_override is False
    # Next turn / another teacher uses its own request, never the previous override.
    assert _caps_with_request_thinking(base, None) is base
    assert base.thinking_override is None
    assert base.thinking_on is True
    box = _caps_with_sidebar(base, edu_sidebar=True, box_turn=True)
    assert box.sidebar_box and box.thinking_on


async def test_direct_none_wire_snapshot(monkeypatch) -> None:
    from types import SimpleNamespace

    from pico_orchestrator import provider

    sent = []

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def close(self):
            pass

    async def create(**kwargs):
        sent.append(kwargs)
        return Stream()

    monkeypatch.setattr(provider, "_llm_client", lambda cfg: SimpleNamespace(
        responses=SimpleNamespace(create=create),
    ))
    cfg = provider.ProviderConfig(name="deepseek", api_key="test-only",
                                  base_url="http://127.0.0.1:3000/v1", model="gpt-5.6-sol")
    for json_only in (False, True):
        thinking = _direct_thinking(json_only=json_only, override=_thinking_override("none"))
        assert [piece async for piece in provider._iter_openai_responses(
            cfg, cfg.model, [], max_tokens=2048, thinking=thinking,
        )] == []
    assert sent[0] == sent[1] == {
        "model": "gpt-5.6-sol", "input": [{"role": "user", "content": ""}],
        "stream": True, "store": False,
        "max_output_tokens": 2048, "reasoning": {"effort": "low"}, "user": "pico-direct",
    }
    assert thinking_extra_body("gemini-3.8-flash", thinking=False, effort="none") == {
        "reasoning_effort": "low",
        "extra_body": {"google": {"thinking_config": {"thinking_level": "low"}}},
    }
    assert thinking_extra_body("deepseek-flash", thinking=False, effort="none") == {
        "thinking": {"type": "disabled"},
    }


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("trial", [False, True])
@pytest.mark.parametrize("effort", [None, "none", "off", "low", "medium", "high"])
async def test_request_effort_reaches_pi_in_both_api_modes(
    reasoning_client, monkeypatch, stream, trial, effort,
) -> None:
    from app.openai_compat import EDU_SIDEBAR_MARK
    from app.settings import get_settings
    from pico_orchestrator import runtime
    from pico_orchestrator.run_types import RunResult

    monkeypatch.setenv("PICO_RAIL_TRIAL_MODELS", "gpt-5.6-sol" if trial else "")
    get_settings.cache_clear()
    seen = []

    async def fake_pi_run(*, caps, **kwargs):
        seen.append(caps)
        return RunResult(status="succeeded", final_text="正常回答")

    monkeypatch.setattr(runtime, "run_agent_runtime", fake_pi_run)
    response = await reasoning_client.post("/v1/chat/completions", json={
        "model": "pico-fast", "stream": stream,
        **({"reasoning_effort": effort} if effort is not None else {}),
        "messages": [
            {"role": "system", "content": EDU_SIDEBAR_MARK},
            {"role": "user", "content": "【模型偏好：gpt-5.6-sol】普通请求" if trial else "普通请求"},
        ],
    })
    assert response.status_code == 200, response.text
    caps, = seen
    assert caps.thinking_on is False
    assert caps.thinking_override is (
        False if effort in {"none", "off"} else None if trial or effort is None else True
    )
    assert caps.thinking_level == (effort if caps.thinking_override else "")
    if trial:
        assert caps.backend_model == "gpt-5.6-sol"
