"""pico#1379: exam marking rides its own token and switchable models (edu-core#4576)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator import brain_ha
from pico_orchestrator.grading_models import current_grading_school, grading_model, grading_scope
from pico_orchestrator.provider import (
    OCR_LANE,
    RUBRIC_LANE,
    resolve_model_id,
    resolve_provider_for_model,
    rubric_backend_model,
    runtime_policy_for_model,
    thinking_extra_body,
)


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-chat")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PICO_OCR_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("PICO_GRADING_API_KEY", "sk-grading")
    path = tmp_path / "grading-models.json"
    monkeypatch.setenv("PICO_GRADING_MODELS_PATH", str(path))
    return path


_NEXT_MTIME = 0.0


def _write(path: Path, data: dict) -> None:
    global _NEXT_MTIME
    path.write_text(json.dumps(data), encoding="utf-8")
    # mtime granularity: make each write visibly newer
    st = path.stat()
    _NEXT_MTIME = max(st.st_mtime + 1 + len(data.get("schools", {})), _NEXT_MTIME + 1, time.time())
    os.utime(path, (st.st_atime, _NEXT_MTIME))


def _lanes() -> tuple[str, str]:
    cfg = resolve_provider_for_model("pico-fast")
    assert cfg is not None
    return resolve_model_id(OCR_LANE, cfg), resolve_model_id("pico-fast", cfg)


def test_chat_is_untouched_and_marking_keeps_todays_models_without_a_file(relay: Path) -> None:
    assert _lanes() == ("gemini-3.8-flash", "deepseek-flash")
    assert resolve_provider_for_model("pico-fast").api_key == "sk-chat"
    with grading_scope("school-a"):
        assert current_grading_school() == "school-a"
        assert _lanes() == ("gemini-3.8-flash", "deepseek-flash")
        # own New API token even before any model is switched
        assert resolve_provider_for_model("pico-fast").api_key == "sk-grading"
    assert current_grading_school() is None


def test_no_grading_key_falls_back_to_the_chat_key(relay: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PICO_GRADING_API_KEY")
    with grading_scope("school-a"):
        assert resolve_provider_for_model("pico-fast").api_key == "sk-chat"


def test_switch_takes_effect_without_restart_and_per_school(relay: Path) -> None:
    _write(relay, {"default": {"ocr": "gemini-3.8-flash", "score": "deepseek-flash"}})
    with grading_scope("g26"):
        assert _lanes() == ("gemini-3.8-flash", "deepseek-flash")
    _write(relay, {"default": {"score": "deepseek-flash"}, "schools": {"g26": {"score": "gemini-3.8-flash"}}})
    with grading_scope("g26"):
        assert _lanes() == ("gemini-3.8-flash", "gemini-3.8-flash")
        # Gemini on the wire, not DeepSeek's thinking object (empty answers otherwise)
        assert runtime_policy_for_model("pico-fast")["backend_model"] == "gemini-3.8-flash"
        assert "thinking" not in thinking_extra_body("pico-fast", thinking=False)
    with grading_scope("fengxi"):
        assert _lanes() == ("gemini-3.8-flash", "deepseek-flash")
    # chat never reads the marking file
    assert _lanes() == ("gemini-3.8-flash", "deepseek-flash")


def test_rubric_lane_uses_school_override_then_ocr_fallback_and_stays_scoped(
    relay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PICO_RUBRIC_MODEL", "gemini-rubric-env")
    _write(
        relay,
        {
            "default": {"ocr": "gemini-ocr", "rubric": "gemini-rubric-default"},
            "schools": {"g26": {"rubric": "gemini-rubric-school"}},
        },
    )
    with grading_scope("g26"):
        cfg = resolve_provider_for_model(RUBRIC_LANE)
        assert cfg is not None and cfg.api_key == "sk-grading"
        assert rubric_backend_model() == "gemini-rubric-school"
        assert resolve_model_id(RUBRIC_LANE, cfg) == "gemini-rubric-school"
        assert runtime_policy_for_model(RUBRIC_LANE)["thinking"] is False
    with grading_scope("fengxi"):
        assert rubric_backend_model() == "gemini-rubric-default"
    _write(relay, {"default": {"ocr": "gemini-ocr"}})
    with grading_scope("fengxi"):
        assert rubric_backend_model() == "gemini-ocr"
    # A chat request cannot read school/default rubric overrides.
    cfg = resolve_provider_for_model(RUBRIC_LANE)
    assert cfg is not None and cfg.api_key == "sk-chat"
    assert resolve_model_id(RUBRIC_LANE, cfg) == "gemini-rubric-env"


def test_rubric_lane_pins_model_across_a_mid_request_hot_switch(
    relay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PICO_RUBRIC_MODEL", "gemini-rubric-env")
    _write(relay, {"default": {"rubric": "gemini-rubric-before"}})
    with grading_scope("g26"):
        cfg = resolve_provider_for_model(RUBRIC_LANE)
        assert cfg is not None
        assert resolve_model_id(RUBRIC_LANE, cfg) == "gemini-rubric-before"
        _write(relay, {"default": {"rubric": "gemini-rubric-after"}})
        assert resolve_model_id(RUBRIC_LANE, cfg) == "gemini-rubric-before"


@pytest.mark.asyncio
async def test_rubric_lane_keeps_the_standard_first_byte_limit(
    relay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    from pico_orchestrator import provider

    monkeypatch.setenv("PICO_RUBRIC_MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(provider, "FIRST_BYTE_TIMEOUT_S", 0.01)
    monkeypatch.setattr(provider, "SCORE_FIRST_BYTE_TIMEOUT_S", 0.25)
    calls = {"n": 0}

    class _DelayedStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0.03)
            return SimpleNamespace(
                usage=None,
                choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")],
            )

        async def close(self):
            return None

    class _Client:
        class chat:
            class completions:
                @staticmethod
                async def create(**_kwargs):
                    calls["n"] += 1
                    return _DelayedStream()

    monkeypatch.setattr(provider, "_llm_client", lambda _cfg: _Client())
    with grading_scope("school-1"), pytest.raises(RuntimeError, match="first byte timeout"):
        _ = [p async for p in provider.stream_chat("细则", model=RUBRIC_LANE)]
    assert calls["n"] == 3


def test_broken_file_keeps_last_good_models(relay: Path) -> None:
    _write(relay, {"default": {"score": "gemini-3.8-flash"}})
    assert grading_model("score", "x") == "gemini-3.8-flash"
    relay.write_text("{half", encoding="utf-8")
    os.utime(relay, (relay.stat().st_atime, relay.stat().st_mtime + 50))
    assert grading_model("score", "x") == "gemini-3.8-flash"


def test_marking_channel_gap_does_not_mark_chat_model_down(relay: Path) -> None:
    """The grading group may lack a channel chat has: no global mark_down from marking."""
    import asyncio

    from pico_orchestrator import provider

    brain_ha._down_until.clear()

    async def run() -> None:
        with grading_scope("g26"):
            gen = provider.stream_chat("hi", model="pico-fast", thinking=False)
            with pytest.raises(RuntimeError):
                async for _ in gen:
                    pass

    orig = provider._llm_client

    class _Client:
        class chat:
            class completions:
                @staticmethod
                async def create(**_k):
                    raise RuntimeError("no available channel for model")

    provider._llm_client = lambda _cfg: _Client()
    try:
        asyncio.run(run())
    finally:
        provider._llm_client = orig
    assert not any(brain_ha.is_down(m) for m in ("deepseek-flash", "gemini-3.8-flash"))


def test_retired_score2_key_is_not_read(relay: Path) -> None:
    """edu-core#5598: marking scores once; an old score2 key never picks the scorer."""
    _write(relay, {"default": {"score": "gemini-3.8-flash", "score2": "deepseek-flash"}})
    with grading_scope("g26"):
        assert _lanes() == ("gemini-3.8-flash", "gemini-3.8-flash")


def test_ocr_verify_lane_distinct_default_and_hot_switch(
    relay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pico#1502: pico-ocr-verify uses verify role -> PICO_OCR_VERIFY_MODEL -> product fast brain
    (never follows score when ocr == score), and is recognized as a UI lane for billing."""
    from pico_orchestrator.provider import OCR_VERIFY_LANE
    from pico_orchestrator.usage_parse import billed_model_id, is_ui_lane

    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("PICO_OCR_MODEL", "gpt-6.1-terra")
    _write(relay, {"default": {"ocr": "gpt-6.1-terra", "score": "gpt-6.1-terra"}})
    with grading_scope("fengxi"):
        cfg = resolve_provider_for_model(OCR_VERIFY_LANE)
        assert cfg is not None and cfg.api_key == "sk-grading"
        assert resolve_model_id(OCR_VERIFY_LANE, cfg) == "gpt-6.2-sol"
        assert runtime_policy_for_model(OCR_VERIFY_LANE)["backend_model"] == "gpt-6.2-sol"
    _write(
        relay,
        {
            "default": {"ocr": "gpt-6.1-terra", "score": "gpt-6.1-terra", "verify": "gpt-6.2-sol"},
            "schools": {"g26": {"verify": "gemini-3.8-flash"}},
        },
    )
    with grading_scope("g26"):
        cfg = resolve_provider_for_model(OCR_VERIFY_LANE)
        assert cfg is not None
        assert resolve_model_id(OCR_VERIFY_LANE, cfg) == "gemini-3.8-flash"
        assert "thinking" not in thinking_extra_body(OCR_VERIFY_LANE, thinking=False)
    with grading_scope("fengxi"):
        cfg = resolve_provider_for_model(OCR_VERIFY_LANE)
        assert cfg is not None
        assert resolve_model_id(OCR_VERIFY_LANE, cfg) == "gpt-6.2-sol"
    # Outside grading scope, grading-models.json is ignored.
    cfg_chat = resolve_provider_for_model(OCR_VERIFY_LANE)
    assert cfg_chat is not None and cfg_chat.api_key == "sk-chat"
    assert resolve_model_id(OCR_VERIFY_LANE, cfg_chat) == "gpt-6.2-sol"
    assert is_ui_lane(OCR_VERIFY_LANE)
    assert billed_model_id(OCR_VERIFY_LANE, backend="gpt-6.2-sol") == "gpt-6.2-sol"
    assert billed_model_id(OCR_VERIFY_LANE) == "gpt-6.2-sol"


def test_ocr_verify_lane_never_fails_over_to_primary_ocr_and_reports_model(
    relay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pico#1502: verify lane must never fail over onto brain_candidates (which could be
    the primary OCR model), picks chat/completions for Gemini even when brain is GPT,
    and always writes finish_out['model'] for accurate billing across hot-switches."""
    import asyncio
    from types import SimpleNamespace

    from pico_orchestrator import provider
    from pico_orchestrator.provider import OCR_VERIFY_LANE

    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-6.2-sol")
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "gpt-6.1-terra,gemini-3.8-flash")
    _write(relay, {"default": {"ocr": "gpt-6.1-terra", "score": "gpt-6.1-terra", "verify": "gpt-6.2-sol"}})

    seen_models: list[str] = []

    class _FailResponsesClient:
        class responses:
            @staticmethod
            async def create(**kw):
                seen_models.append(kw["model"])
                raise RuntimeError("503 service unavailable")

    orig_client = provider._llm_client
    provider._llm_client = lambda _cfg: _FailResponsesClient()
    try:
        async def run_fail() -> None:
            with grading_scope("fengxi"):
                gen = provider.stream_chat("check", model=OCR_VERIFY_LANE, thinking=False)
                with pytest.raises(RuntimeError):
                    async for _ in gen:
                        pass

        asyncio.run(run_fail())
    finally:
        provider._llm_client = orig_client
    assert seen_models and set(seen_models) == {"gpt-6.2-sol"}, f"must not fail over: {seen_models}"

    # Verify switched to Gemini while brain is GPT must use chat/completions (not /responses)
    # and report actual answering model in finish_out['model'].
    _write(relay, {"default": {"verify": "gemini-3.8-flash"}})
    seen_chat: list[str] = []

    class _OkGeminiClient:
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    seen_chat.append(kw["model"])

                    async def _stream():
                        yield SimpleNamespace(
                            usage=None,
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(content='{"text":"ok"}'),
                                    finish_reason="stop",
                                )
                            ],
                        )

                    class _S:
                        def __aiter__(self):
                            return _stream()

                        async def close(self):
                            return None

                    return _S()

        class responses:
            @staticmethod
            async def create(**_kw):
                raise AssertionError("Gemini verify must not hit /responses")

    provider._llm_client = lambda _cfg: _OkGeminiClient()
    finish: dict[str, object] = {}
    try:
        async def run_gemini() -> str:
            with grading_scope("g26"):
                parts = [
                    p
                    async for p in provider.stream_chat(
                        "check", model=OCR_VERIFY_LANE, thinking=False, finish_out=finish
                    )
                ]
                return "".join(parts)

        out = asyncio.run(run_gemini())
    finally:
        provider._llm_client = orig_client
    assert out == '{"text":"ok"}'
    assert seen_chat == ["gemini-3.8-flash"]
    assert finish.get("model") == "gemini-3.8-flash"

    # Long-session models (e.g. gpt-5.6-sol) are rejected on verify lane before calling upstream.
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "gpt-5.6-sol")
    _write(relay, {"default": {"ocr": "gpt-6.1-terra"}})
    with grading_scope("fengxi"), pytest.raises(RuntimeError, match="多轮会话"):
        asyncio.run(
            _drain(provider.stream_chat("check", model=OCR_VERIFY_LANE, thinking=False))
        )

    # Per-request verify model is pinned across mid-request hot-switches (require_rate & call share one model).
    monkeypatch.delenv("PICO_OCR_VERIFY_MODEL", raising=False)
    _write(relay, {"default": {"verify": "gpt-6.2-sol"}})
    with grading_scope("fengxi"):
        cfg1 = resolve_provider_for_model(OCR_VERIFY_LANE)
        assert cfg1 is not None
        assert resolve_model_id(OCR_VERIFY_LANE, cfg1) == "gpt-6.2-sol"
        _write(relay, {"default": {"verify": "unpriced-model"}})
        os.utime(relay, (relay.stat().st_atime, relay.stat().st_mtime + 10))
        assert resolve_model_id(OCR_VERIFY_LANE, cfg1) == "gpt-6.2-sol"
    with grading_scope("fengxi"):
        cfg2 = resolve_provider_for_model(OCR_VERIFY_LANE)
        assert cfg2 is not None
        assert resolve_model_id(OCR_VERIFY_LANE, cfg2) == "unpriced-model"

    # Verify lane with thinking=None defaults to low reasoning effort and rejects response.failed after partial text.
    _write(relay, {"default": {"ocr": "gpt-6.1-terra", "verify": "gpt-6.2-sol"}})
    os.utime(relay, (relay.stat().st_atime, relay.stat().st_mtime + 20))
    seen_effort: list[object] = []

    class _PartialFailResponsesClient:
        class responses:
            @staticmethod
            async def create(**kw):
                seen_effort.append(kw.get("reasoning"))

                async def _stream():
                    yield {"type": "response.output_text.delta", "delta": '{"text":"42'}
                    yield {"type": "response.failed", "response": {"error": {"message": "cut"}}}

                class _S:
                    def __aiter__(self):
                        return _stream()

                    async def close(self):
                        return None

                return _S()

    provider._llm_client = lambda _cfg: _PartialFailResponsesClient()
    try:
        with grading_scope("fengxi"), pytest.raises(RuntimeError, match="response\\.failed"):
            asyncio.run(_drain(provider.stream_chat("check", model=OCR_VERIFY_LANE)))
    finally:
        provider._llm_client = orig_client
    assert seen_effort == [{"effort": "low"}]

    # On New API loopback, Gemini brain + GPT OCR still routes GPT OCR to /responses.
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    seen_ocr_responses: list[str] = []

    class _OkGptOcrClient:
        class responses:
            @staticmethod
            async def create(**kw):
                seen_ocr_responses.append(kw["model"])

                async def _stream():
                    yield {"type": "response.output_text.delta", "delta": '{"text":"7"}'}
                    yield {"type": "response.completed", "response": {"output_text": '{"text":"7"}'}}

                class _S:
                    def __aiter__(self):
                        return _stream()

                    async def close(self):
                        return None

                return _S()

        class chat:
            class completions:
                @staticmethod
                async def create(**_kw):
                    raise AssertionError("GPT OCR on New API loopback must use /responses")

    provider._llm_client = lambda _cfg: _OkGptOcrClient()
    try:
        with grading_scope("fengxi"):
            out_ocr = "".join(
                asyncio.run(_drain(provider.stream_chat("check", model=OCR_LANE, thinking=False)))
            )
    finally:
        provider._llm_client = orig_client
    assert out_ocr == '{"text":"7"}'
    assert seen_ocr_responses == ["gpt-6.1-terra"]


async def _drain(gen) -> list[str]:
    return [p async for p in gen]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "lane"),
    [("ocr", OCR_LANE), ("score", "pico-fast"), ("score", "pico-deep"),
     ("rubric", RUBRIC_LANE)],
)
async def test_grading_uses_school_config_despite_mark_down_and_hot_switch(
    relay: Path, monkeypatch: pytest.MonkeyPatch, role: str, lane: str,
) -> None:
    from types import SimpleNamespace

    from pico_orchestrator import provider

    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "deepseek-flash,grok-4.6")
    _write(relay, {
        "default": {"ocr": "gemini-3.8-flash", "score": "gemini-3.8-flash"},
        "schools": {"g26": {role: "gemini-3.6-flash"}},
    })
    brain_ha.mark_down("gemini-3.8-flash")
    brain_ha.mark_down("gemini-3.6-flash")
    calls: list[tuple[str, str]] = []

    def client(cfg):
        async def create(**kwargs):
            calls.append((cfg.api_key, kwargs["model"]))

            async def stream():
                yield SimpleNamespace(usage=None, choices=[SimpleNamespace(
                    delta=SimpleNamespace(content="ok"), finish_reason="stop",
                )])

            return stream()

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setattr(provider, "_llm_client", client)
    for school in ("g26", "fengxi"):
        with grading_scope(school):
            finish: dict[str, object] = {}
            assert await _drain(provider.stream_chat("阅卷", model=lane, finish_out=finish)) == ["ok"]
            if lane == RUBRIC_LANE:
                assert finish["model"] == (
                    "gemini-3.6-flash" if school == "g26" else "gemini-3.8-flash"
                )
    _write(relay, {"default": {role: "gemini-3.6-flash"}})
    with grading_scope("fengxi"):
        assert await _drain(provider.stream_chat("阅卷", model=lane)) == ["ok"]
    # Leaving the grading scope restores sidebar chat's fallback sorting.
    assert await _drain(provider.stream_chat("聊天", model="pico-fast")) == ["ok"]
    assert calls == [
        ("sk-grading", "gemini-3.6-flash"),
        ("sk-grading", "gemini-3.8-flash"),
        ("sk-grading", "gemini-3.6-flash"),
        ("sk-chat", "deepseek-flash"),
    ]


@pytest.mark.asyncio
async def test_non_grading_chat_still_fails_over_when_primary_channel_dies(
    relay: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from pico_orchestrator import provider

    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "deepseek-flash,grok-4.6")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    _write(relay, {"default": {"score": "gemini-3.8-flash"}})
    calls: list[str] = []

    async def create(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "gemini-3.8-flash":
            raise RuntimeError("no available channel for model")

        async def stream():
            yield SimpleNamespace(usage=None, choices=[SimpleNamespace(
                delta=SimpleNamespace(content="ok"), finish_reason="stop",
            )])

        return stream()

    api = SimpleNamespace(create=create)
    monkeypatch.setattr(
        provider, "_llm_client", lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=api)),
    )
    assert current_grading_school() is None
    finish: dict = {}
    assert await _drain(provider.stream_chat("聊天", model="pico-fast", finish_out=finish)) == ["ok"]
    assert calls == ["gemini-3.8-flash", "deepseek-flash"]
    assert finish["model"] == "deepseek-flash"
    assert brain_ha.is_down("gemini-3.8-flash")


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [None, {}])
async def test_score_without_file_or_override_stays_on_resolved_model(
    relay: Path, monkeypatch: pytest.MonkeyPatch, config: dict | None,
) -> None:
    from types import SimpleNamespace

    from pico_orchestrator import provider, upstream

    if config is not None:
        _write(relay, config)
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "gemini-3.8-flash")
    calls: list[str] = []

    async def create(**kwargs):
        calls.append(kwargs["model"])
        raise RuntimeError("no available channel for model")

    api = SimpleNamespace(create=create)
    monkeypatch.setattr(
        provider, "_llm_client", lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=api)),
    )
    with grading_scope("g26"), pytest.raises(RuntimeError):
        await _drain(provider.stream_chat("评分", model="pico-fast"))
    assert calls == ["deepseek-flash"] * upstream.CALL_BUDGET


@pytest.mark.asyncio
async def test_concurrent_schools_keep_their_own_score_model(
    relay: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from pico_orchestrator import provider

    _write(relay, {
        "default": {"score": "gemini-3.8-flash"},
        "schools": {"g26": {"score": "gemini-3.6-flash"}},
    })
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "deepseek-flash")
    brain_ha.mark_down("gemini-3.8-flash")
    brain_ha.mark_down("gemini-3.6-flash")

    async def create(**kwargs):
        async def stream():
            await asyncio.sleep(0)
            yield SimpleNamespace(usage=None, choices=[SimpleNamespace(
                delta=SimpleNamespace(content=kwargs["model"]), finish_reason="stop",
            )])

        return stream()

    api = SimpleNamespace(create=create)
    monkeypatch.setattr(
        provider, "_llm_client", lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=api)),
    )

    async def score(school):
        with grading_scope(school):
            return await _drain(provider.stream_chat("评分", model="pico-fast"))

    assert await asyncio.gather(score("g26"), score("fengxi")) == [
        ["gemini-3.6-flash"], ["gemini-3.8-flash"],
    ]
    assert current_grading_school() is None
