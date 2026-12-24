"""Long GPT Responses calls must stay streamed; idle SSE must not die."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pico_orchestrator import provider

_REAL_ASYNCIO_SLEEP = asyncio.sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from pico_orchestrator.provider import (
    _responses_completed_text,
    _responses_input_from_messages,
    _responses_text_delta,
    stream_chat,
)
from pico_orchestrator.sse_keepalive import (
    SSE_COMMENT_KEEPALIVE,
    SSE_STREAM_HEADERS,
    is_proxy_first_byte_timeout,
    iter_with_idle_ticks,
)
from pico_orchestrator.true_pi.runtime import should_trip_true_pi_idle_breaker
from pico_orchestrator.user_errors import user_message_for_error


def test_sse_keepalive_is_comment_not_bubble() -> None:
    assert SSE_COMMENT_KEEPALIVE.startswith(b": ")
    assert b"data:" not in SSE_COMMENT_KEEPALIVE
    assert SSE_STREAM_HEADERS["X-Accel-Buffering"] == "no"


def test_524_is_first_byte_timeout() -> None:
    class _E(Exception):
        status_code = 524

    assert is_proxy_first_byte_timeout(_E("x"))
    assert is_proxy_first_byte_timeout(
        RuntimeError("AIProxy service is temporarily unavailable")
    )
    assert not is_proxy_first_byte_timeout(RuntimeError("429 rate limit"))


def test_524_user_copy_is_honest() -> None:
    msg = user_message_for_error("HTTP 524: AIProxy service is temporarily unavailable")
    assert "太久" in msg
    assert "首包" not in msg and "524" not in msg
    assert "temporarily unavailable" not in msg.lower()


def test_openai_thinking_does_not_trip_180s_empty_loop() -> None:
    assert not should_trip_true_pi_idle_breaker(
        thinking_on=True,
        openai_responses_brain=True,
        tool_oks=0,
        tool_gap=600,
        progress_gap=600,
        breaker_seconds=180,
    )
    assert should_trip_true_pi_idle_breaker(
        thinking_on=True,
        openai_responses_brain=False,
        tool_oks=0,
        tool_gap=180,
        progress_gap=180,
        breaker_seconds=180,
    )
    assert not should_trip_true_pi_idle_breaker(
        thinking_on=False,
        openai_responses_brain=False,
        tool_oks=0,
        tool_gap=180,
        progress_gap=180,
        breaker_seconds=180,
    )


def test_responses_message_split() -> None:
    instructions, items = _responses_input_from_messages(
        [
            {"role": "system", "content": "you are pico"},
            {"role": "user", "content": "hello"},
        ]
    )
    assert instructions == "you are pico"
    assert items == [{"role": "user", "content": "hello"}]


def test_responses_delta_and_completed() -> None:
    assert _responses_text_delta({"type": "response.output_text.delta", "delta": "Hi"}) == "Hi"
    full = _responses_completed_text(
        {
            "type": "response.completed",
            "response": {
                "output": [
                    {"content": [{"type": "output_text", "text": "<!DOCTYPE html>"}]}
                ]
            },
        }
    )
    assert "<!DOCTYPE html>" in full


@pytest.mark.asyncio
async def test_idle_ticks_do_not_cancel_inner_stream() -> None:
    async def slow():
        await asyncio.sleep(0.25)
        yield "ok"

    seen: list[object] = []
    async for item in iter_with_idle_ticks(slow(), poll_s=0.05, idle_s=0.12):
        seen.append(item)
    assert None in seen
    assert "ok" in seen


@pytest.mark.asyncio
async def test_stream_chat_gpt_uses_responses_not_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-5.6-sol")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://superaichao.xin/openai")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    # sol stands in for any Responses-wire model here; the AIProxy rule (#1344) has its own tests.
    monkeypatch.setenv("PICO_LONG_SESSION_MODELS", "")

    captured: dict[str, object] = {}

    class _Stream:
        def __init__(self, events: list[dict]) -> None:
            self._events = events

        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> dict:
            if not self._events:
                raise StopAsyncIteration
            return self._events.pop(0)

    class _Responses:
        async def create(self, **kwargs: object) -> _Stream:
            captured.update(kwargs)
            return _Stream(
                [{"type": "response.output_text.delta", "delta": "hello-gpt"}]
            )

    class _Client:
        def __init__(self, **kwargs: object) -> None:
            captured["client"] = kwargs
            self.responses = _Responses()
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **_k: (_ for _ in ()).throw(
                        AssertionError("chat.completions must not be used for GPT")
                    )
                )
            )

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", _Client)
    chunks = [piece async for piece in stream_chat("hi", max_tokens=32)]
    assert chunks == ["hello-gpt"]
    assert captured.get("stream") is True
    assert captured.get("store") is False
    assert captured.get("model") == "gpt-5.6-sol"


@pytest.mark.asyncio
async def test_stream_chat_retries_524_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-5.6-sol")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://superaichao.xin/openai")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)

    calls = {"n": 0}

    class _GoodStream:
        def __init__(self) -> None:
            self._once = True

        def __aiter__(self) -> _GoodStream:
            return self

        async def __anext__(self) -> dict:
            if self._once:
                self._once = False
                return {"type": "response.output_text.delta", "delta": "ok"}
            raise StopAsyncIteration

    class _Responses:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                err = RuntimeError("AIProxy service is temporarily unavailable")
                err.status_code = 524  # type: ignore[attr-defined]
                raise err
            return _GoodStream()

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            self.responses = _Responses()

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", _Client)
    chunks = [piece async for piece in stream_chat("hi")]
    assert chunks == ["ok"]
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_stream_chat_reports_upstream_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """A length cut must reach the caller, not be rewritten as stop (#1116)."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    captured: dict = {}

    def _chunk(content: str | None, finish: str | None) -> SimpleNamespace:
        choice = SimpleNamespace(delta=SimpleNamespace(content=content), finish_reason=finish)
        return SimpleNamespace(usage=None, choices=[choice])

    class _Stream:
        def __init__(self) -> None:
            self._items = [_chunk('{"items": [', None), _chunk("", "length")]

        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> SimpleNamespace:
            if self._items:
                return self._items.pop(0)
            raise StopAsyncIteration

    class _Completions:
        async def create(self, **kwargs: object) -> _Stream:
            captured.update(kwargs)
            return _Stream()

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", _Client)
    finish: dict = {}
    chunks = [p async for p in stream_chat("hi", model="pico-fast", thinking=False, finish_out=finish)]
    assert chunks == ['{"items": [']
    assert finish == {"finish_reason": "length"}
    # pico#1320: fast lane now thinks lightly via reasoning_effort, not the
    # flash thinking-budget-0 override.
    assert captured["extra_body"] == {
        "reasoning_effort": "low",
        "extra_body": {"google": {"thinking_config": {"thinking_level": "low"}}},
    }


@pytest.mark.asyncio
async def test_stream_chat_thinking_only_is_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """Budget spent on thinking with no answer: upstream says stop, caller gets length."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)

    def _items(text: str, tokens: int) -> list[SimpleNamespace]:
        choice = SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason="stop")
        usage = {"prompt_tokens": 10, "completion_tokens": tokens, "total_tokens": 10 + tokens}
        return [
            SimpleNamespace(usage=None, choices=[choice]),
            SimpleNamespace(usage=usage, choices=[]),
        ]

    class _Stream:
        def __init__(self, items: list[SimpleNamespace]) -> None:
            self._items = items

        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> SimpleNamespace:
            if self._items:
                return self._items.pop(0)
            raise StopAsyncIteration

    plan: list[list[SimpleNamespace]] = [_items("", 61), _items("ok", 5)]

    class _Completions:
        async def create(self, **_kwargs: object) -> _Stream:
            return _Stream(plan.pop(0))

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", _Client)
    finish: dict = {}
    assert [p async for p in stream_chat("hi", max_tokens=64, finish_out=finish)] == []
    assert finish == {"finish_reason": "length"}
    finish = {}
    assert [p async for p in stream_chat("hi", max_tokens=64, finish_out=finish)] == ["ok"]
    assert finish == {"finish_reason": "stop"}


class _Overloaded(Exception):
    status_code = 503

    def __init__(self) -> None:
        super().__init__("system cpu overloaded (current: 100.0%, threshold: 90%)")


def _gemini_env(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    # No backup model: these pin one model's own retries (#1248 adds failover).
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "gemini-3.8-flash")
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("pico_orchestrator.provider.asyncio.sleep", _sleep)
    return slept


def _text_stream(*texts: str, fail_after: bool = False) -> object:
    items = [
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=SimpleNamespace(content=t), finish_reason=None)],
        )
        for t in texts
    ]

    class _Stream:
        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> SimpleNamespace:
            if items:
                return items.pop(0)
            if fail_after:
                raise _Overloaded()
            raise StopAsyncIteration

    return _Stream()


def _delayed_text_stream(delay: float) -> object:
    class _Stream:
        def __init__(self) -> None:
            self._sent = False

        def __aiter__(self) -> _Stream:
            return self

        async def __anext__(self) -> SimpleNamespace:
            if self._sent:
                raise StopAsyncIteration
            self._sent = True
            await _REAL_ASYNCIO_SLEEP(delay)
            return SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="ok"), finish_reason="stop"
                    )
                ],
            )

    return _Stream()


def _delayed_client(
    monkeypatch: pytest.MonkeyPatch, delay: float, calls: dict[str, int]
) -> None:
    class _Completions:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            return _delayed_text_stream(delay)

    client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))
    monkeypatch.setattr("pico_orchestrator.provider._llm_client", lambda _cfg: client)


@pytest.mark.asyncio
async def test_stream_chat_overload_retries_under_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """New API 503 while the host CPU is pegged (#1135): retried at once, no 3-minute backoff (pico#1271)."""
    slept = _gemini_env(monkeypatch)
    calls = {"n": 0}

    class _Completions:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] <= 1:
                raise _Overloaded()
            return _text_stream("ok")

    class _Client:
        def __init__(self, **_kwargs: object) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", _Client)
    chunks = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
    assert chunks == ["ok"]
    assert calls["n"] == 2 and slept == []


@pytest.mark.asyncio
async def test_stream_chat_overload_gives_up_and_never_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three requests at most, no sleeps; once text went out, a retry would duplicate it — raise instead."""
    slept = _gemini_env(monkeypatch)

    for fail_mid, want_calls in ((False, 3), (True, 1)):
        slept.clear()
        calls = {"n": 0}

        class _Completions:
            async def create(self, _mid: bool = fail_mid, _calls: dict = calls, **_kwargs: object) -> object:
                _calls["n"] += 1
                if _mid:
                    return _text_stream("half", fail_after=True)
                raise _Overloaded()

        def _client(_c: object = _Completions(), **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(chat=SimpleNamespace(completions=_c))

        monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", _client)
        provider._CLIENTS.clear()  # one shared client per key: drop the last case's
        with pytest.raises(RuntimeError, match="这会儿忙") as caught:  # teacher words (#1283)
            _ = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
        assert "overloaded" in str(caught.value.__cause__)
        assert calls["n"] == want_calls and slept == []


class _UrlError502(Exception):
    status_code = 502

    def __init__(self) -> None:
        super().__init__('Error code: 502 - {"message":"URLError","type":"upstream_error"}')


@pytest.mark.asyncio
async def test_stream_chat_resends_once_on_5xx_before_first_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1195: the vertex hop's fast 502 URLError is replaced at once, no backoff (pico#1257 race)."""
    slept = _gemini_env(monkeypatch)
    calls = {"n": 0}

    class _Completions:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise _UrlError502()
            return _text_stream("ok")

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_k: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
    )
    assert [p async for p in stream_chat("hi", model="pico-fast", thinking=False)] == ["ok"]
    assert calls["n"] == 2 and slept == []


@pytest.mark.asyncio
async def test_stream_chat_5xx_twice_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _gemini_env(monkeypatch)
    calls = {"n": 0}

    class _Completions:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            raise _UrlError502()

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_k: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
    )
    with pytest.raises(RuntimeError, match="URLError"):
        _ = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
    # One budget (pico#1271): three requests, then give up.
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_stream_chat_first_byte_timeout_resends_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1195: a thinking-off call silent past the first-byte limit is replaced (pico#1257 race)."""
    _gemini_env(monkeypatch)
    monkeypatch.setattr("pico_orchestrator.provider.FIRST_BYTE_TIMEOUT_S", 0.05)
    calls = {"n": 0}

    class _Hung:
        def __aiter__(self) -> _Hung:
            return self

        async def __anext__(self) -> object:
            await asyncio.Event().wait()

    class _Completions:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            return _Hung() if calls["n"] == 1 else _text_stream("ok")

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_k: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
    )
    assert [p async for p in stream_chat("hi", model="pico-fast", thinking=False)] == ["ok"]
    assert calls["n"] == 2

    calls["n"] = 0
    provider._CLIENTS.clear()

    class _AlwaysHung:
        async def create(self, **_kwargs: object) -> object:
            calls["n"] += 1
            return _Hung()

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_k: SimpleNamespace(chat=SimpleNamespace(completions=_AlwaysHung())),
    )
    with pytest.raises(RuntimeError, match="first byte timeout"):
        _ = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_score_lane_allows_gemini_first_byte_to_120_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pico_orchestrator.grading_models import grading_scope

    _gemini_env(monkeypatch)
    monkeypatch.setattr("pico_orchestrator.provider.FIRST_BYTE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("pico_orchestrator.provider.SCORE_FIRST_BYTE_TIMEOUT_S", 0.25)
    calls = {"n": 0}
    _delayed_client(monkeypatch, 0.08, calls)

    with grading_scope("school-1"):
        assert [p async for p in stream_chat("评分", model="pico-fast", thinking=False)] == [
            "ok"
        ]
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_score_lane_still_retries_after_its_first_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pico_orchestrator.grading_models import grading_scope

    _gemini_env(monkeypatch)
    monkeypatch.setattr("pico_orchestrator.provider.FIRST_BYTE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("pico_orchestrator.provider.SCORE_FIRST_BYTE_TIMEOUT_S", 0.05)
    calls = {"n": 0}
    _delayed_client(monkeypatch, 0.08, calls)

    with grading_scope("school-1"), pytest.raises(RuntimeError, match="first byte timeout"):
        _ = [p async for p in stream_chat("评分", model="pico-fast", thinking=False)]
    assert calls["n"] == 3


def test_first_byte_limits() -> None:
    assert provider.FIRST_BYTE_TIMEOUT_S == 60
    assert provider.SCORE_FIRST_BYTE_TIMEOUT_S == 120
    assert provider.TRANSCRIBE_FIRST_BYTE_TIMEOUT_S == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["pico-fast", "pico-ocr-verify"])
async def test_chat_and_verify_keep_the_60_second_first_byte_limit(
    monkeypatch: pytest.MonkeyPatch, model: str,
) -> None:
    from pico_orchestrator.grading_models import grading_scope

    _gemini_env(monkeypatch)
    monkeypatch.setattr("pico_orchestrator.provider.FIRST_BYTE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("pico_orchestrator.provider.SCORE_FIRST_BYTE_TIMEOUT_S", 0.25)
    calls = {"n": 0}
    _delayed_client(monkeypatch, 0.08, calls)

    scope = grading_scope("school-1") if model == "pico-ocr-verify" else grading_scope(None)
    with scope, pytest.raises(RuntimeError, match="first byte timeout"):
        _ = [p async for p in stream_chat("请求", model=model, thinking=False)]
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_personal_endpoint_keeps_the_60_second_first_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pico_orchestrator.grading_models import grading_scope
    from pico_orchestrator.provider import ProviderConfig, personal_provider_scope

    _gemini_env(monkeypatch)
    monkeypatch.setattr("pico_orchestrator.provider.FIRST_BYTE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("pico_orchestrator.provider.SCORE_FIRST_BYTE_TIMEOUT_S", 0.25)
    calls = {"n": 0}
    _delayed_client(monkeypatch, 0.08, calls)
    personal = ProviderConfig("personal", "sk-personal", "https://example.test/v1", "own-model")

    with (
        grading_scope("school-1"),
        personal_provider_scope(personal),
        pytest.raises(RuntimeError, match="first byte timeout"),
    ):
        _ = [p async for p in stream_chat("请求", model="pico-fast", thinking=False)]
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_thinking_on_has_no_first_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _gemini_env(monkeypatch)
    monkeypatch.setattr("pico_orchestrator.provider.FIRST_BYTE_TIMEOUT_S", 0.02)
    monkeypatch.setattr("pico_orchestrator.provider.SCORE_FIRST_BYTE_TIMEOUT_S", 0.02)
    calls = {"n": 0}
    _delayed_client(monkeypatch, 0.08, calls)

    assert [p async for p in stream_chat("请求", model="pico-fast", thinking=True)] == ["ok"]
    assert calls["n"] == 1
