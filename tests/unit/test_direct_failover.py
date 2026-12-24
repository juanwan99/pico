"""Direct failover (#1248), with model-pinned exam transcription/scoring (#1630/#1643)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pico_orchestrator.brain_ha import is_failover_error, should_failover
from pico_orchestrator.provider import stream_chat

AIPROXY_400 = (
    "Error code: 400 - {'error': {'message': 'AIProxy request failed. Please try again "
    "later.', 'type': 'aiproxy_api_error', 'code': 'aiproxy_api_error'}}"
)
BAD_REQUEST = "Error code: 400 - {'error': {'type': 'invalid_request_error'}}"


def _err(text: str, status: int | None = 400) -> Exception:
    exc = RuntimeError(text)
    exc.status_code = status  # type: ignore[attr-defined]
    return exc


def test_relay_400_fails_over() -> None:
    assert is_failover_error(AIPROXY_400)
    assert should_failover(SimpleNamespace(status="failed", error=AIPROXY_400, code=""))
    # A bad request moves one hop only; the backup rejecting it too is the answer.
    assert is_failover_error(BAD_REQUEST, first=True)
    assert not is_failover_error(BAD_REQUEST)


SUSPENDED_403 = (
    "Error code: 403 - {'error': {'message': 'API密钥已被暂停，请联系管理员', "
    "'type': 'permission_error', 'param': '', 'code': ''}}"
)


def test_dead_key_fails_over_from_any_hop() -> None:
    # 10-15 00:00: sol's upstream key suspended; flash on another channel was fine.
    from pico_orchestrator.brain_ha import is_model_dead

    for text in (
        SUSPENDED_403,
        'OpenAI API error (403): {"message":"API密钥已被暂停，请联系管理员","type":"permission_error"}',
        "Error code: 401 - invalid api key",
        "Error code: 429 - You exceeded your current quota (insufficient_quota)",
        "Error code: 402 - 余额不足",
    ):
        assert is_failover_error(text), text
        assert is_model_dead(text), text
    assert not is_model_dead("Error code: 429 - rate limit, slow down")
    assert not is_model_dead("timeout after 4030 ms")
    # Our own run proxy answers a bare 403 (proxy.no_run): not the model's key.
    assert not is_model_dead("OpenAI API error (403): 403 status code (no body)")
    assert not is_model_dead('{"ok": false, "code": "proxy.no_run"}')


def _setup(monkeypatch: pytest.MonkeyPatch, fallbacks: str) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gpt-5.6-sol")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", fallbacks)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    # sol stands in for any Responses-wire model here; the AIProxy rule (#1344) has its own tests.
    monkeypatch.setenv("PICO_LONG_SESSION_MODELS", "")


class _Stream:
    def __init__(self, items: list) -> None:
        self._items = items

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self):
        if self._items:
            return self._items.pop(0)
        raise StopAsyncIteration


def _client(calls: list, *, responses_error: str, chat_error: str | None = None, status=400):
    class _Responses:
        async def create(self, **kwargs):
            calls.append(("responses", kwargs))
            raise _err(responses_error, status)

    class _Completions:
        async def create(self, **kwargs):
            calls.append(("chat", kwargs))
            if chat_error:
                raise _err(chat_error)
            choice = SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")
            return _Stream([SimpleNamespace(usage=None, choices=[choice])])

    class _Client:
        def __init__(self, **_kwargs) -> None:
            self.responses = _Responses()
            self.chat = SimpleNamespace(completions=_Completions())

    return _Client


@pytest.mark.asyncio
async def test_image_call_uses_deepseek_even_with_old_model_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # deepseek-chat cannot read the image, so it is skipped, not tried.
    _setup(monkeypatch, "deepseek-chat,gemini-3.8-flash")
    calls: list = []
    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI", _client(calls, responses_error=AIPROXY_400)
    )
    finish: dict = {}
    image = {"url": "data:image/png;base64,iVBORw0KGgo=", "mime": "image/png"}
    out = [
        piece
        async for piece in stream_chat(
            "批这道题", model="pico-fast", thinking=False, finish_out=finish, images=[image]
        )
    ]
    assert out == ["ok"]
    assert [kw["model"] for _, kw in calls] == ["deepseek-flash"]
    assert finish["model"] == "deepseek-flash"


@pytest.mark.asyncio
async def test_image_outage_does_not_use_old_foreign_backup(monkeypatch):
    _setup(monkeypatch, "deepseek-chat,gemini-3.8-flash,gpt-5.6-sol")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    calls = []
    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        _client(calls, responses_error=AIPROXY_400, chat_error="no available channel"),
    )
    image = {"type": "image", "data": "YQ==", "mimeType": "image/png"}
    with pytest.raises(RuntimeError):
        [p async for p in stream_chat("看图", model="pico-fast", images=[image])]
    assert [kw["model"] for _, kw in calls] == ["deepseek-flash"]


@pytest.mark.asyncio
async def test_bad_request_stops_after_one_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, "gemini-3.8-flash,grok-4.6")
    calls: list = []
    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        _client(calls, responses_error=BAD_REQUEST, chat_error=BAD_REQUEST),
    )
    with pytest.raises(RuntimeError):
        _ = [piece async for piece in stream_chat("hi", model="pico-fast", thinking=False)]
    assert [kwargs["model"] for _, kwargs in calls] == ["gpt-5.6-sol", "gemini-3.8-flash"]


@pytest.mark.asyncio
async def test_dead_channel_skips_overload_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """New API answers 503 when a model has no channel; that is not load to wait out."""
    _setup(monkeypatch, "gemini-3.8-flash")
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("pico_orchestrator.provider.asyncio.sleep", _sleep)
    calls: list = []
    dead = "Error code: 503 - No available channel for model gpt-5.6-sol under group default"
    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        _client(calls, responses_error=dead, status=503),
    )
    out = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
    assert out == ["ok"]
    assert slept == []
    assert [kind for kind, _ in calls] == ["responses", "chat"]


@pytest.mark.asyncio
async def test_suspended_key_falls_to_backup_at_once_and_stays_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 from the primary's key answers in 0.3 s: the race must not end there."""
    _setup(monkeypatch, "gemini-3.8-flash")
    slept: list[float] = []

    async def _sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("pico_orchestrator.provider.asyncio.sleep", _sleep)
    calls: list = []
    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        _client(calls, responses_error=SUSPENDED_403, status=403),
    )
    finish: dict = {}
    out = [p async for p in stream_chat("hi", model="pico-fast", thinking=False, finish_out=finish)]
    assert out == ["ok"]
    assert slept == []
    assert [kind for kind, _ in calls] == ["responses", "chat"]
    assert finish["model"] == "gemini-3.8-flash"
    # The next call goes straight to the backup instead of hitting the dead key.
    calls.clear()
    out = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
    assert out == ["ok"]
    assert [kwargs["model"] for _, kwargs in calls] == ["gemini-3.8-flash"]


@pytest.mark.asyncio
async def test_unknown_primary_error_gets_one_backup(monkeypatch: pytest.MonkeyPatch) -> None:
    # 10-14 16:45 a 识字 call died on "Request could not be completed" with flash idle.

    _setup(monkeypatch, "gemini-3.8-flash")
    calls: list = []
    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        _client(calls, responses_error="Request could not be completed", status=500),
    )
    out = [p async for p in stream_chat("hi", model="pico-fast", thinking=False)]
    assert out == ["ok"]
    assert calls[-1][1]["model"] == "gemini-3.8-flash"


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["pico-ocr", "pico-ocr-verify"])
@pytest.mark.parametrize(
    ("status", "error", "verify_attempts"),
    [
        (500, "500 internal server error", 3),
        (502, "502 bad gateway", 3),
        (503, "503 service unavailable", 3),
        (503, "503 no available channel for model", 1),
        (None, "no available channel for model", 1),
        (400, AIPROXY_400, 3),
    ],
)
async def test_ocr_lanes_retry_without_switching_models(
    monkeypatch: pytest.MonkeyPatch, lane: str, status: int | None, error: str,
    verify_attempts: int,
) -> None:
    from pico_orchestrator import upstream

    _setup(monkeypatch, "deepseek-flash,grok-4.6")
    monkeypatch.setenv("PICO_OCR_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "gemini-3.8-flash")
    calls: list[str] = []
    failures: list[Exception] = []

    async def create(**kwargs):
        calls.append(kwargs["model"])
        exc = _err(error, status)
        failures.append(exc)
        raise exc

    api = SimpleNamespace(create=create)
    monkeypatch.setattr(
        "pico_orchestrator.provider._llm_client",
        lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=api), responses=api),
    )
    with pytest.raises(RuntimeError) as raised:
        [p async for p in stream_chat("转写", model=lane, thinking=False)]
    attempts = upstream.CALL_BUDGET if lane == "pico-ocr" else verify_attempts
    assert calls == ["gemini-3.8-flash"] * attempts
    assert raised.value.__cause__ is failures[-1]
    assert upstream.stats()["inflight"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["pico-fast", "pico-ocr"])
@pytest.mark.parametrize("school", [None, "school-a"])
async def test_personal_provider_failure_keeps_its_existing_behavior(
    monkeypatch: pytest.MonkeyPatch, lane: str, school: str | None,
) -> None:
    from pico_orchestrator.grading_models import grading_scope
    from pico_orchestrator.provider import ProviderConfig, personal_provider_scope
    from pico_orchestrator.user_errors import PERSONAL_ENDPOINT_ERROR_TAG

    _setup(monkeypatch, "deepseek-flash,gemini-3.8-flash")
    calls: list[str] = []

    async def create(**kwargs):
        calls.append(kwargs["model"])
        raise _err("no available channel for model", 503)

    api = SimpleNamespace(create=create)
    monkeypatch.setattr(
        "pico_orchestrator.provider._llm_client",
        lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=api)),
    )
    cfg = ProviderConfig("personal", "sk-personal", "https://example.test/v1", "own-model")
    with (
        grading_scope(school), personal_provider_scope(cfg),
        pytest.raises(RuntimeError, match=PERSONAL_ENDPOINT_ERROR_TAG),
    ):
        [p async for p in stream_chat("hi", model=lane, thinking=False)]
    assert calls == ["own-model"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scorer", ["gpt-6.1-terra", "gemini-3.8-flash"])
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (500, "500 internal server error"),
        (502, "502 bad gateway"),
        (503, "503 service unavailable"),
        (503, "503 no available channel for model"),
        (None, "no available channel for model"),
        (400, AIPROXY_400),
    ],
)
@pytest.mark.parametrize("recover", [False, True])
async def test_grading_score_retries_only_configured_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scorer: str,
    status: int | None, error: str, recover: bool,
) -> None:
    from pico_orchestrator import brain_ha, upstream
    from pico_orchestrator.grading_models import grading_scope

    _setup(monkeypatch, "deepseek-flash,grok-4.6")
    path = tmp_path / "grading-models.json"
    path.write_text(json.dumps({"default": {"score": scorer}}))
    monkeypatch.setenv("PICO_GRADING_MODELS_PATH", str(path))
    finish: dict = {}
    calls: list[tuple[str, str | None]] = []
    failures: list[Exception] = []

    async def create(**kwargs):
        calls.append((kwargs["model"], finish.get("model")))
        if recover and len(calls) == upstream.CALL_BUDGET:
            if kwargs["model"].startswith("gpt-"):
                return _Stream([SimpleNamespace(type="response.output_text.delta", delta="ok")])
            choice = SimpleNamespace(delta=SimpleNamespace(content="ok"), finish_reason="stop")
            return _Stream([SimpleNamespace(usage=None, choices=[choice])])
        exc = _err(error, status)
        failures.append(exc)
        raise exc

    api = SimpleNamespace(create=create)
    monkeypatch.setattr(
        "pico_orchestrator.provider._llm_client",
        lambda _cfg: SimpleNamespace(chat=SimpleNamespace(completions=api), responses=api),
    )
    with grading_scope("school-a"):
        gen = stream_chat("评分", model="pico-fast", thinking=False, finish_out=finish)
        if recover:
            assert [p async for p in gen] == ["ok"]
        else:
            with pytest.raises(RuntimeError) as raised:
                [p async for p in gen]
            assert raised.value.__cause__ is failures[-1]
    assert calls == [(scorer, scorer)] * upstream.CALL_BUDGET
    assert finish["model"] == scorer
    assert not brain_ha.down_models()
    assert upstream.stats()["inflight"] == {}


@pytest.mark.asyncio
async def test_grading_score_does_not_fall_from_kimi_to_deepseek(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from pico_orchestrator import upstream
    from pico_orchestrator.grading_models import grading_scope

    _setup(monkeypatch, "deepseek-flash")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "kimi")
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi")
    path = tmp_path / "grading-models.json"
    path.write_text(json.dumps({"default": {"score": "kimi-k2.6"}}))
    monkeypatch.setenv("PICO_GRADING_MODELS_PATH", str(path))
    calls: list[tuple[str, str]] = []

    def client(cfg):
        async def create(**kwargs):
            calls.append((cfg.name, kwargs["model"]))
            raise _err("401 invalid api key", 401)

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setattr("pico_orchestrator.provider._llm_client", client)
    with grading_scope("school-a"), pytest.raises(RuntimeError):
        [p async for p in stream_chat("评分", model="pico-fast", thinking=False)]
    assert calls == [("kimi", "kimi-k2.6")] * upstream.CALL_BUDGET
