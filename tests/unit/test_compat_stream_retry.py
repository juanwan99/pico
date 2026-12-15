"""pico#1672: retry notices from the shared retry layer on chat-completion streams."""

from __future__ import annotations

import json

import pytest
from app import db as db_mod
from app.auth import issue_test_token
from app.main import app
from app.rate_limit import get_chat_admission
from app.settings import get_settings
from httpx import ASGITransport, AsyncClient
from pico_orchestrator import provider, runtime, upstream
from pico_orchestrator.run_types import RunResult


def _sse_payloads(response) -> list[dict]:
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]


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


async def _chat(client, *, direct=False):
    return await client.post(
        "/v1/chat/completions",
        headers={"X-Pico-Output": "json_only_no_files"} if direct else {},
        json={
            "model": "pico-fast",
            "messages": [{"role": "user", "content": "写一份教案"}],
            "stream": True,
        },
    )


def _retry_payloads(response) -> list[dict]:
    return [payload["pico_retry"] for payload in _sse_payloads(response) if "pico_retry" in payload]


async def _direct_stream(client, monkeypatch, *, failures: int, waits: tuple[float, ...]):
    async def fake_stream(*_args, **_kwargs):
        def start(k: int):
            async def attempt():
                if k < failures:
                    raise RuntimeError("模型调用失败：upstream-secret-model http://10.0.0.1/v1")
                return "正常回答"

            return attempt()

        text, _attempt = await upstream.race(
            start,
            upstream.Call("direct"),
            relaunch=lambda _exc: True,
            pause=lambda _exc, n: waits[n],
        )
        yield text

    monkeypatch.setattr(provider, "stream_chat", fake_stream)
    return await _chat(client, direct=True)


@pytest.mark.parametrize("direct", [True, False])
async def test_one_retry_emits_one_pico_retry_frame(client, monkeypatch, direct):
    if direct:
        response = await _direct_stream(client, monkeypatch, failures=1, waits=(0.02,))
    else:

        async def retrying_turn(*, run_id, emit, **_kwargs):
            def start(k: int):
                async def attempt():
                    if k == 0:
                        raise RuntimeError("upstream 503")
                    return "正常回答"

                return attempt()

            text, _attempt = await upstream.race(
                start,
                upstream.Call("pi_step", run_id=run_id),
                relaunch=lambda _exc: True,
                pause=lambda _exc, n: 0.02,
            )
            await emit("message.stream", {"text": text})
            return RunResult(status="succeeded", final_text=text)

        monkeypatch.setattr(runtime, "run_agent_runtime", retrying_turn)
        response = await _chat(client)
    payloads = _sse_payloads(response)
    retries = [payload for payload in payloads if "pico_retry" in payload]
    assert len(retries) == 1
    assert retries[0]["pico_retry"] == {"attempt": 2, "wait_s": 0.02}
    assert retries[0]["choices"][0]["delta"] == {}
    assert "正常回答" in "".join(
        (p["choices"][0]["delta"] or {}).get("content") or "" for p in payloads
    )
    # The payload exposes only attempt/wait_s, never the upstream model or URL.
    assert set(retries[0]["pico_retry"]) == {"attempt", "wait_s"}
    assert "upstream-secret-model" not in json.dumps(retries[0]["pico_retry"])
    assert "10.0.0.1" not in json.dumps(retries[0]["pico_retry"])


async def test_two_retries_emit_attempts_two_and_three(client, monkeypatch):
    response = await _direct_stream(client, monkeypatch, failures=2, waits=(0.02, 0.03))
    assert _retry_payloads(response) == [
        {"attempt": 2, "wait_s": 0.02},
        {"attempt": 3, "wait_s": 0.03},
    ]


@pytest.mark.parametrize("direct", [True, False])
async def test_normal_stream_has_no_pico_retry_and_same_frames(client, monkeypatch, direct):
    if direct:
        response = await _direct_stream(client, monkeypatch, failures=0, waits=())
    else:

        async def normal_turn(**_kwargs):
            return RunResult(status="succeeded", final_text="正常回答")

        monkeypatch.setattr(runtime, "run_agent_runtime", normal_turn)
        response = await _chat(client)
    chunks = _sse_payloads(response)
    assert [(c["choices"][0]["delta"], c["choices"][0]["finish_reason"]) for c in chunks] == [
        ({"role": "assistant"}, None),
        ({"content": "正常回答"}, None),
        ({}, "stop"),
    ]
    assert all("pico_retry" not in c for c in chunks)


async def test_retry_on_another_run_does_not_leak_into_this_stream(client, monkeypatch):
    async def turn(**_kwargs):
        def start(_k: int):
            async def attempt():
                raise RuntimeError("other run failed")

            return attempt()

        with pytest.raises(RuntimeError):
            await upstream.race(
                start,
                upstream.Call("pi_step", run_id="another-run"),
                relaunch=lambda _exc: True,
                pause=lambda _exc, _n: 0.0,
            )
        return RunResult(status="succeeded", final_text="正常回答")

    monkeypatch.setattr(runtime, "run_agent_runtime", turn)
    response = await _chat(client)
    assert _retry_payloads(response) == []
    assert len(upstream.retry_notices("another-run")) == 2


async def test_no_retry_after_first_text(client, monkeypatch):
    async def text_then_fail(*_args, **_kwargs):
        yield "已有正文"
        raise RuntimeError("upstream failed after text")

    monkeypatch.setattr(provider, "stream_chat", text_then_fail)
    response = await _chat(client, direct=True)
    assert _retry_payloads(response) == []
    assert len([p for p in _sse_payloads(response) if "pico_error" in p]) == 1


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
