"""pico#1672: retry notices from the shared retry layer on chat-completion streams."""

from __future__ import annotations

import asyncio
import json

import pytest
from app import db as db_mod
from app.auth import EXAM_GRADING_SCOPE, SCHOOL_RUN_SCOPE, issue_test_token
from app.main import app
from app.openai_compat import EDU_SIDEBAR_MARK
from app.rate_limit import get_chat_admission
from app.settings import get_settings
from httpx import ASGITransport, AsyncClient, Request, Response
from openai import APIStatusError
from pico_orchestrator import runtime, upstream
from pico_orchestrator.run_types import RunResult
from test_upstream import _Chunks, _env, _relay, _Status


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'compat.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_EDU_BASE_URL", "")
    monkeypatch.setattr(db_mod, "_engine", None)
    monkeypatch.setattr(db_mod, "_Session", None)
    get_settings.cache_clear()
    get_chat_admission().reset()
    await db_mod.init_db()
    token = issue_test_token(school_id="school-a", membership_id="m-a")
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://pico",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client
    await db_mod._engine.dispose()
    get_chat_admission().reset()
    get_settings.cache_clear()


async def _chat(client, *, direct=False, token=None, model="pico-fast"):
    headers = {"X-Pico-Output": "json_only_no_files"} if direct else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": model,
            "messages": [{"role": "user", "content": "写一份教案"}],
            "stream": True,
        },
    )


def _assert_stream(
    response, *, waits=(), text="正常回答", failed=False, progress=None, model="pico-fast"
):
    assert response.status_code == 200
    data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert data[-1] == "[DONE]"
    chunks = [json.loads(line) for line in data[:-1]]

    def frame(delta, finish=None, **extra):
        return {
            "id": chunks[0]["id"],
            "object": "chat.completion.chunk",
            "created": chunks[0]["created"],
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            **extra,
        }

    expected = [frame({"role": "assistant"})]
    for attempt, wait in enumerate(waits, 2):
        expected.append(frame({}, pico_retry={"attempt": attempt, "wait_s": wait}))
    if progress:
        expected.append(frame({}, pico_progress=progress))
    if text:
        expected.append(frame({"content": text}))
    if failed:
        error = chunks[-2]
        message = error["choices"][0]["delta"]["content"]
        assert message.startswith("【错误】")
        expected.append(frame({"content": message}, pico_error=error["pico_error"]))
    expected.append(frame({}, "stop"))
    assert chunks == expected


@pytest.mark.parametrize(
    "outcomes, waits",
    [
        pytest.param(("正常回答",), (), id="first-success"),
        pytest.param((403, "正常回答"), (0.0,), id="switch-success"),
        pytest.param((403, 400), (0.0,), id="switch-failure"),
        pytest.param((403, 403), (0.0,), id="no-more-candidates"),
        pytest.param((503, "正常回答"), (0.02,), id="short-wait"),
        pytest.param((503, 503, "正常回答"), (0.02, 0.03), id="two-retries"),
        pytest.param((503, 503, 503), (0.0, 0.0), id="exhausted"),
        pytest.param((503, ""), (0.0,), id="empty-after-retry"),
    ],
)
async def test_direct_stream_retry_order(client, monkeypatch, outcomes, waits):
    _env(monkeypatch)
    calls = await _check_direct_stream(client, monkeypatch, "pico-fast", outcomes, waits)
    if outcomes[0] == 403:
        assert calls[0] != calls[1]


async def _check_direct_stream(client, monkeypatch, lane, outcomes, waits):
    run_ids = []

    def answer(model, n):
        run_ids.append(upstream.CALLER.get().run_id)
        outcome = outcomes[n - 1]
        if isinstance(outcome, str):
            return _Chunks(outcome)
        if isinstance(outcome, tuple):
            status, message = outcome
            response = Response(
                status, text=message, request=Request("POST", "/chat/completions"),
                headers={"Retry-After": "0.02"},
            )
            raise APIStatusError(message, response=response, body=message)
        exc = _Status(outcome, f"request failed for {model}")
        if outcome in (401, 403, 404):
            exc.headers = {"Retry-After": "1"}  # switching skips the relay's pause
        elif n <= len(waits) and waits[n - 1]:
            exc.headers = {"Retry-After": str(waits[n - 1])}
        raise exc

    calls = _relay(monkeypatch, answer)
    response = await _chat(client, direct=True, model=lane)
    assert len(calls) == len(outcomes)
    assert len(set(run_ids)) == 1
    assert upstream.retry_notices(run_ids[0]) == [
        upstream.RetryNotice(attempt, wait) for attempt, wait in enumerate(waits, 2)
    ]
    text = outcomes[-1] if isinstance(outcomes[-1], str) else ""
    _assert_stream(response, waits=waits, text=text, failed=not text, model=lane)
    return calls


def _kimi_primary(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "kimi")
    monkeypatch.setenv("KIMI_API_KEY", "sk-kimi-test")
    monkeypatch.setenv("KIMI_MODEL", "kimi-k2.6")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")


@pytest.mark.parametrize(
    "status",
    [
        401,
        404,
        pytest.param((401, "Access denied"), id="plain-401"),
        pytest.param((404, "Not Found"), id="plain-404"),
    ],
)
@pytest.mark.parametrize(
    "backup, waits",
    [
        pytest.param(("正常回答",), (0.0,), id="success"),
        pytest.param((400,), (0.0,), id="failure"),
        pytest.param((503, "正常回答"), (0.0, 0.02), id="retry-backup"),
    ],
)
async def test_direct_kimi_switch(client, monkeypatch, status, backup, waits):
    _kimi_primary(monkeypatch)
    calls = await _check_direct_stream(client, monkeypatch, "pico-agent", (status, *backup), waits)
    assert calls == ["kimi-k2.6"] + ["deepseek-flash"] * len(backup)


@pytest.mark.parametrize("status", [401, 404])
@pytest.mark.parametrize(
    "backup, waits",
    [
        pytest.param((503, "正常回答"), (0.0, 0.02), id="retry-eligible-backup"),
        pytest.param((400,), (0.0,), id="eligible-backup-fails"),
        pytest.param((), (), id="no-eligible-backup"),
    ],
)
async def test_kimi_switch_skips_long_session_models(client, monkeypatch, status, backup, waits):
    _kimi_primary(monkeypatch)
    restricted = "deepseek-flash" if backup else "deepseek-flash,gemini-3.8-flash"
    monkeypatch.setenv("PICO_LONG_SESSION_MODELS", restricted)
    calls = await _check_direct_stream(client, monkeypatch, "pico-agent", (status, *backup), waits)
    assert calls == ["kimi-k2.6"] + ["gemini-3.8-flash"] * len(backup)


@pytest.mark.parametrize(
    "outcomes, waits",
    [
        pytest.param((401, "正常回答"), (1.0,), id="unauthorized"),
        pytest.param((404, "正常回答"), (1.0,), id="missing-model"),
        pytest.param(((404, "model_not_found"), "正常回答"), (0.02,), id="model-not-found"),
        pytest.param(((404, "Not Found"), 404, 404), (0.02, 1.0), id="missing-exhausted"),
        pytest.param((503, 401, 401), (0.02, 1.0), id="unauthorized-after-retry"),
        pytest.param((503, "正常回答"), (0.02,), id="retry-same-model"),
    ],
)
async def test_kimi_verify_stays_pinned(client, monkeypatch, tmp_path, outcomes, waits):
    _kimi_primary(monkeypatch)
    monkeypatch.setenv("PICO_GRADING_MODELS_PATH", str(tmp_path / "grading-models.json"))
    monkeypatch.setenv("PICO_OCR_VERIFY_MODEL", "gemini-3.8-flash")
    token = issue_test_token(
        school_id="school-a", membership_id="m-a",
        scopes=["ai:run", SCHOOL_RUN_SCOPE, EXAM_GRADING_SCOPE],
    )
    client.headers["Authorization"] = f"Bearer {token}"
    calls = await _check_direct_stream(client, monkeypatch, "pico-ocr-verify", outcomes, waits)
    assert calls == ["gemini-3.8-flash"] * len(outcomes)


@pytest.mark.parametrize("status", [503, 401, 404])
async def test_no_retry_after_first_text(client, monkeypatch, status):
    if status == 503:
        _env(monkeypatch)
        model = "pico-fast"
    else:
        _kimi_primary(monkeypatch)
        model = "pico-agent"
    run_ids = []

    async def text_then_fail():
        run_ids.append(upstream.CALLER.get().run_id)
        yield await anext(_Chunks("已有正文"))
        raise _Status(status, "request failed")

    calls = _relay(monkeypatch, lambda _model, _n: text_then_fail())
    response = await _chat(client, direct=True, model=model)
    assert len(calls) == 1
    assert upstream.retry_notices(run_ids[0]) == []
    _assert_stream(response, text="已有正文", failed=True, model=model)


async def test_concurrent_direct_runs_keep_their_own_retries(client, monkeypatch):
    _env(monkeypatch)
    other = issue_test_token(school_id="school-a", membership_id="m-b")
    runs = {}

    def answer(_model, _n):
        who = upstream.CALLER.get()
        first = who.member not in runs
        runs[who.member] = who.run_id
        if first and who.member == upstream.member_key("m-a"):
            raise _Status(503, "busy")
        return _Chunks("正常回答")

    calls = _relay(monkeypatch, answer)
    a, b = await asyncio.gather(_chat(client, direct=True), _chat(client, direct=True, token=other))
    assert len(calls) == 3
    assert len(set(runs.values())) == 2
    _assert_stream(b)
    _assert_stream(a, waits=(0.0,))


async def test_box_retry_precedes_progress_and_answer(client, monkeypatch):
    async def retrying_turn(*, run_id, emit, **_kwargs):
        async def attempt(k):
            if k == 0:
                raise _Status(503, "busy")
            return "进行中"

        text, _ = await upstream.race(
            attempt, upstream.Call("pi_step", run_id=run_id), relaunch=upstream.worth_retry
        )
        await emit("message.stream", {"text": text})
        return RunResult(status="succeeded", final_text="正常回答")

    monkeypatch.setenv("PICO_RUNNER_URL", "http://runner")
    monkeypatch.delenv("PICO_RUNNER_MEMBERSHIPS", raising=False)
    monkeypatch.setattr(runtime, "run_agent_runtime", retrying_turn)
    token = issue_test_token(school_id="school-a", membership_id="m-a", entry="sidebar.lesson-chat")
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}", "X-Conversation-Id": "lesson"},
        json={
            "model": "pico-fast",
            "messages": [
                {"role": "system", "content": EDU_SIDEBAR_MARK},
                {"role": "user", "content": "写一份教案"},
            ],
            "stream": True,
        },
    )
    _assert_stream(response, waits=(0.0,), progress="进行中")


async def test_normal_pi_stream_has_no_retry(client, monkeypatch):
    async def normal_turn(**_kwargs):
        return RunResult(status="succeeded", final_text="正常回答")

    monkeypatch.setattr(runtime, "run_agent_runtime", normal_turn)
    _assert_stream(await _chat(client))


async def test_race_records_notice_on_caller_run_and_not_when_budget_spent():
    def start(k: int):
        async def attempt():
            if k == 0:
                raise RuntimeError("503")
            return "ok"

        return attempt()

    with upstream.caller_scope(conversation_id="c1", run_id="run-notice"):
        assert await upstream.race(
            start,
            upstream.Call("direct"),
            relaunch=lambda _exc: True,
            pause=lambda _exc, _n: 1.25,
        ) == ("ok", 1)
    assert upstream.retry_notices("run-notice") == [
        upstream.RetryNotice(attempt=2, wait_s=1.25)
    ]
    assert upstream.retry_notices("other") == []

    def always_fail(_k: int):
        async def attempt():
            raise RuntimeError("down")

        return attempt()

    with pytest.raises(RuntimeError):
        await upstream.race(
            always_fail,
            upstream.Call("direct", run_id="run-exhausted"),
            relaunch=lambda _exc: True,
            pause=lambda _exc, _n: 0.0,
        )
    # Only the two scheduled retries are noticed, not the final failure.
    assert [n.attempt for n in upstream.retry_notices("run-exhausted")] == [2, 3]
