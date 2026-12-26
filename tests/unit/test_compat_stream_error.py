"""Machine-readable failure metadata on chat-completion streams."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app import db as db_mod
from app import openai_compat
from app.auth import issue_test_token
from app.main import app
from app.rate_limit import get_chat_admission
from app.settings import get_settings
from httpx import ASGITransport, AsyncClient, Request
from openai import APIConnectionError
from pico_orchestrator import pi_runtime, provider, runtime, upstream
from pico_orchestrator.page_mutations import PageMutationBook
from pico_orchestrator.pi_runtime import _failed_result
from pico_orchestrator.run_types import RunResult
from pico_orchestrator.true_pi.events import EMPTY_RESPONSE_ERROR
from pico_orchestrator.user_errors import FAIL_CODES, enrich_fail_payload, user_message_for_error
from sqlalchemy import select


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


async def _chat(client, *, stream=True, direct=False):
    return await client.post(
        "/v1/chat/completions",
        headers={"X-Pico-Output": "json_only_no_files"} if direct else {},
        json={
            "model": "pico-fast",
            "messages": [{"role": "user", "content": "写一份教案"}],
            "stream": stream,
        },
    )


async def _compat_stream(client, monkeypatch, runtime_result):
    async def fake_runtime(**_kwargs):
        if isinstance(runtime_result, BaseException):
            raise runtime_result
        return runtime_result

    monkeypatch.setattr(runtime, "run_agent_runtime", fake_runtime)
    return await _chat(client)


def _machine_fields(response):
    error = response.json()["error"]
    return {key: error[key] for key in ("code", "retryable", "owner")}


def _error_chunks(response) -> list[dict]:
    return [payload for payload in _sse_payloads(response) if "pico_error" in payload]


async def test_box_error_chunk_carries_pico_error(client, monkeypatch) -> None:
    response = await _compat_stream(client, monkeypatch, RuntimeError("upstream failed"))
    assert response.status_code == 200
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    assert chunks[0]["choices"][0]["delta"]["content"].startswith("【错误】")
    assert set(chunks[0]["pico_error"]) == {"code", "retryable", "owner"}
    from app.openai_compat import _failure_response

    expected = json.loads(_failure_response("upstream failed", status="failed", run_id="r").body)[
        "error"
    ]
    assert chunks[0]["pico_error"] == {key: expected[key] for key in ("code", "retryable", "owner")}


async def test_direct_stream_error_keeps_text_and_adds_pico_error(client, monkeypatch) -> None:
    async def broken_stream(*_args, **_kwargs):
        yield "已有正文"
        raise RuntimeError("upstream failed")

    monkeypatch.setattr(provider, "stream_chat", broken_stream)
    response = await _chat(client, direct=True)
    payloads = _sse_payloads(response)
    content = "".join(
        (payload["choices"][0]["delta"] or {}).get("content") or "" for payload in payloads
    )
    assert "已有正文" in content
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    assert chunks[0]["choices"][0]["delta"]["content"].startswith("【错误】")
    assert chunks[0]["pico_error"] == _machine_fields(
        await _chat(client, direct=True, stream=False)
    )


@pytest.mark.parametrize("exhausted", [True, False])
async def test_direct_empty_stream(client, monkeypatch, exhausted):
    async def empty_stream(_prompt, *, usage_out, finish_out, max_tokens, **_kwargs):
        finish_out["finish_reason"] = "length"
        usage_out["completion_tokens"] = max_tokens if exhausted else 1
        if not exhausted:
            yield "  "

    monkeypatch.setattr(provider, "stream_chat", empty_stream)
    response = await _chat(client, direct=True)
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    assert _sse_payloads(response)[-1]["choices"][0]["finish_reason"] == "length"
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        assert run.status == "failed"
        assert json.loads(run.token_usage_json)["completion_tokens"] > 0
    other = await _chat(client, direct=True, stream=False)
    assert (
        chunks[0]["pico_error"]
        == _machine_fields(other)
        == {
            "code": "output_exhausted" if exhausted else "empty_output",
            "retryable": not exhausted,
            "owner": "model_upstream",
        }
    )
    assert other.json()["error"]["message"] in chunks[0]["choices"][0]["delta"]["content"]


@pytest.mark.parametrize("path", ["direct", "failed", "exception"])
@pytest.mark.parametrize("flag_only", [False, True])
async def test_cancel_wins_before_failure(client, monkeypatch, path, flag_only):
    async def stop(run_id):
        if flag_only:
            async with db_mod.session_factory()() as session:
                run = await session.get(db_mod.RunRow, run_id)
                run.cancel_requested = 1
                await session.commit()
        else:
            stopped = await client.post(f"/v1/runs/{run_id}/cancel")
            assert stopped.json()["run"]["status"] == "cancelled"

    async def broken_stream(*_args, **_kwargs):
        yield "第一段"
        await stop(upstream.CALLER.get().run_id)
        raise RuntimeError("upstream failed")

    async def failed_turn(*, run_id, emit, **_kwargs):
        await emit("message.stream", {"text": "第一段"})
        if path == "exception":
            raise RuntimeError("upstream failed")
        await stop(run_id)
        return RunResult(status="failed", final_text="第一段", error="upstream failed")

    if path == "exception":
        # Stop after the exception handler's cancellation check, before the UPDATE.
        finalize = openai_compat._finalize_run

        async def stop_before_update(run_id, **kwargs):
            await stop(run_id)
            return await finalize(run_id, **kwargs)

        monkeypatch.setattr(openai_compat, "_finalize_run", stop_before_update)

    monkeypatch.setattr(provider, "stream_chat", broken_stream)
    monkeypatch.setattr(runtime, "run_agent_runtime", failed_turn)
    response = await _chat(client, direct=path == "direct")
    async with db_mod.session_factory()() as session:
        assert await session.scalar(select(db_mod.RunRow.status)) == "cancelled"
    assert "第一段" in response.text and response.text.endswith("data: [DONE]\n\n")
    assert not _error_chunks(response)


async def test_nonstream_cancel_drops_late_runtime_code(client, monkeypatch):
    async def failed_turn(*, run_id, **_kwargs):
        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.json()["run"]["status"] == "cancelled"
        return RunResult(
            status="failed", final_text="", error="timed out", code="true_pi.rpc_error"
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", failed_turn)
    response = await _chat(client, stream=False)
    assert response.status_code == 409
    assert _machine_fields(response) == {
        "code": "run_cancelled",
        "retryable": False,
        "owner": "teacher_cancel",
    }


async def test_failure_code_is_scoped_to_the_current_run(client, monkeypatch):
    async def failed_turn(*, emit, principal, **_kwargs):
        if principal.membership_id == "m-a":
            return await _failed_result(emit, code="pi.runtime_error", reason="runtime failed")
        return RunResult(status="failed", final_text="", error="upstream failed")

    monkeypatch.setattr(runtime, "run_agent_runtime", failed_turn)
    first = await _chat(client, stream=False)
    token = issue_test_token(school_id="school-a", membership_id="m-b")
    client.headers["Authorization"] = f"Bearer {token}"
    (chunk,) = _error_chunks(await _chat(client))
    assert chunk["pico_error"] == {
        "code": "upstream_error",
        "retryable": True,
        "owner": "model_upstream",
    }
    assert first.json()["error"]["owner"] == "infra"


@pytest.mark.parametrize("stream", [True, False])
async def test_delivery_gate_failure(client, monkeypatch, stream):
    claim = "文件 rules.md 已生成，请下载。"

    async def promised_file(*, emit, **_kwargs):
        await emit("message.stream", {"text": claim})
        return RunResult(status="succeeded", final_text=claim)

    monkeypatch.setattr(runtime, "run_agent_runtime", promised_file)
    response = await _chat(client, stream=stream)
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        assert run.status == "failed" and "声称已交文件" in run.error
    if stream:
        chunks = _error_chunks(response)
        assert len(chunks) == 1
        assert claim in response.text
        assert user_message_for_error(run.error) in chunks[0]["choices"][0]["delta"]["content"]
        assert chunks[0]["pico_error"]["code"] == "upstream_error"
    else:
        assert response.status_code == 502
        assert response.json()["error"]["detail"] == run.error


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "code,reason,owner",
    [
        ("timeout", "Pi agent timeout after 600s", "budget_limit"),
        ("pi.runtime_error", "runtime failed", "infra"),
    ],
)
async def test_hosted_failure_status_code(client, monkeypatch, stream, code, reason, owner):
    async def hosted(*, emit, **_kwargs):
        return await _failed_result(emit, code=code, reason=reason, final_parts=["已有正文"])

    monkeypatch.setattr(runtime, "run_agent_runtime", hosted)
    response = await _chat(client, stream=stream)
    if stream:
        (chunk,) = _error_chunks(response)
        fields = chunk["pico_error"]
        if code == "timeout":
            assert "【错误】" not in chunk["choices"][0]["delta"]["content"]
    else:
        fields = _machine_fields(response)
    assert fields == {
        "code": "upstream_timeout" if code == "timeout" else "upstream_error",
        "retryable": False,
        "owner": owner,
    }


async def test_result_code_takes_priority_over_timeout_words_and_event(client, monkeypatch):
    async def failed_turn(*, emit, **_kwargs):
        await emit("run.status", {"status": "failed", "code": "timeout"})
        return RunResult(
            status="failed",
            final_text="已有正文",
            code="true_pi.rpc_error",
            error="request timeout after 10s",
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", failed_turn)
    (chunk,) = _error_chunks(await _chat(client))
    assert (
        chunk["pico_error"]
        == _machine_fields(await _chat(client, stream=False))
        == {
            "code": "upstream_timeout",
            "retryable": True,
            "owner": "infra",
        }
    )


@pytest.mark.parametrize(
    ("final_text", "error", "code", "retryable"),
    [
        ("已有正文", "timeout", "timeout", False),
        ("", "output exhausted", "output.truncated", False),
        ("已有正文", "upstream failed", None, True),
    ],
)
async def test_failed_box_turn_carries_pico_error_with_or_without_text(
    client, monkeypatch, final_text: str, error: str, code: str | None, retryable: bool
) -> None:
    response = await _compat_stream(
        client,
        monkeypatch,
        RunResult(status="failed", final_text=final_text, error=error, code=code),
    )
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    from app.openai_compat import _failure_response

    expected = json.loads(
        _failure_response(error, status="failed", run_id="r", run_code=code).body
    )["error"]
    assert chunks[0]["pico_error"] == {key: expected[key] for key in ("code", "retryable", "owner")}
    assert chunks[0]["pico_error"]["retryable"] is retryable


async def test_box_wall_timeout_error_is_not_retryable_and_keeps_plain_text(
    client, monkeypatch
) -> None:
    response = await _compat_stream(client, monkeypatch, RuntimeError("true pi timeout after 600s"))
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    assert not chunks[0]["choices"][0]["delta"]["content"].startswith("【错误】")
    assert chunks[0]["pico_error"]["retryable"] is False
    assert chunks[0]["pico_error"]["owner"] == "budget_limit"
    assert chunks[0]["pico_error"]["code"] == "upstream_timeout"
    assert _machine_fields(await _chat(client, stream=False)) == chunks[0]["pico_error"]


async def test_cancelled_box_turn_has_no_pico_error(client, monkeypatch) -> None:
    response = await _compat_stream(
        client,
        monkeypatch,
        RunResult(status="cancelled", final_text="", error="cancelled", code="cancelled"),
    )
    assert response.status_code == 200
    assert _error_chunks(response) == []


@pytest.mark.parametrize("direct", [False, True])
async def test_normal_stream_has_no_failure_fields(client, monkeypatch, direct) -> None:
    async def answer(*_args, **_kwargs):
        yield "正常回答"

    if direct:
        monkeypatch.setattr(provider, "stream_chat", answer)
        response = await _chat(client, direct=True)
    else:
        response = await _compat_stream(
            client, monkeypatch, RunResult(status="succeeded", final_text="正常回答")
        )
    assert response.status_code == 200
    chunks = _sse_payloads(response)
    assert [(c["choices"][0]["delta"], c["choices"][0]["finish_reason"]) for c in chunks] == [
        ({"role": "assistant"}, None),
        ({"content": "正常回答"}, None),
        ({}, "stop"),
    ]
    assert response.text.endswith("data: [DONE]\n\n")
    assert all("pico_error" not in c and "pico_retry" not in c for c in chunks)


def test_failure_response_owner_and_retryability_are_shared() -> None:
    from app.openai_compat import _failure_response

    body = json.loads(
        _failure_response("timeout", status="failed", run_id="r", run_code="timeout").body
    )
    assert set(body["error"]) == {"code", "retryable", "owner", "message", "detail", "type"}
    assert body["error"]["owner"] == "budget_limit"
    assert body["error"]["retryable"] is False


@pytest.mark.parametrize("cancel", [True, False])
async def test_sidebar_cancel_after_proposal(client, monkeypatch, cancel):
    async def propose(*, caps, run_id, **_kwargs):
        book = PageMutationBook(caps.page_affordances)
        assert book.propose({"affordanceId": "shell.nav", "params": {"tab": "home"}})["direct"]
        if cancel:
            stopped = await client.post(f"/v1/runs/{run_id}/cancel")
            assert stopped.json()["run"]["status"] == "cancelled"
        return RunResult(
            status="succeeded",
            final_text="已跳转",
            page_mutations=book.mutations,
            change_proposal=book.change_proposal(),
            token_usage={"completion_tokens": 17},
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", propose)
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "pico-fast",
            "stream": True,
            "messages": [
                {"role": "system", "content": openai_compat.EDU_SIDEBAR_MARK},
                {"role": "user", "content": "回到首页"},
            ],
            "metadata": {"affordances": [{"id": "shell.nav", "direct": True}]},
        },
    )
    chunks = _sse_payloads(response)
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        assert run.status == ("cancelled" if cancel else "succeeded")
        assert json.loads(run.token_usage_json)["completion_tokens"] == 17
    assert not _error_chunks(response)
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert response.text.endswith("data: [DONE]\n\n")
    if cancel:
        assert chunks[-1]["pico_mutations"] == []
        assert all("content" not in c["choices"][0]["delta"] for c in chunks)
    else:
        assert chunks[-1]["pico_mutations"][0]["affordanceId"] == "shell.nav"
        assert "已跳转" in response.text


@pytest.mark.parametrize("stream", [True, False])
async def test_proposal_call_only_with_empty_text_is_not_empty_response(
    client, monkeypatch, stream
):
    call = {"tool": "propose_page_mutation", "actions": [{"idempotency_key": "k1"}]}

    async def propose(**_kwargs):
        return RunResult(status="succeeded", final_text="", proposal_call=call)

    monkeypatch.setattr(runtime, "run_agent_runtime", propose)
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "pico-fast",
            "stream": stream,
            "messages": [
                {"role": "system", "content": openai_compat.EDU_SIDEBAR_MARK},
                {"role": "user", "content": "提交课程"},
            ],
            "metadata": {"affordances": [{"id": "button:submit"}]},
        },
    )
    assert response.status_code == 200
    body = _sse_payloads(response)[-1] if stream else response.json()
    assert body["pico_proposal_call"] == call and body["pico_mutations"] == []
    assert FAIL_CODES["pi.empty_response"].text not in response.text
    assert "pico_error" not in response.text
    async with db_mod.session_factory()() as session:
        assert await session.scalar(select(db_mod.RunRow.status)) == "succeeded"


@pytest.mark.parametrize("stream", [True, False])
async def test_failed_turn_does_not_leak_proposal_call_or_mutations(
    client, monkeypatch, stream
):
    call = {"tool": "propose_page_mutation", "actions": [{"idempotency_key": "k1"}]}

    async def failed_with_proposal(**_kwargs):
        return RunResult(
            status="failed",
            final_text="",
            error="delivery self check failed",
            code="delivery.self_check",
            page_mutations=[{"affordanceId": "button:submit", "params": {}}],
            proposal_call=call,
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", failed_with_proposal)
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "pico-fast",
            "stream": stream,
            "messages": [
                {"role": "system", "content": openai_compat.EDU_SIDEBAR_MARK},
                {"role": "user", "content": "提交课程"},
            ],
            "metadata": {"affordances": [{"id": "button:submit"}]},
        },
    )
    if stream:
        assert response.status_code == 200
        payloads = _sse_payloads(response)
        assert _error_chunks(response)
        assert all("pico_proposal_call" not in p for p in payloads)
        assert payloads[-1]["pico_mutations"] == []
    else:
        assert response.status_code == 502
        assert "pico_proposal_call" not in response.json()


def _responses(monkeypatch, events):
    cfg = provider.ProviderConfig("deepseek", "test", "", "gpt-test")
    monkeypatch.setattr(provider, "resolve_provider", lambda: cfg)

    async def create(*, max_output_tokens, **_kwargs):
        stream = MagicMock()
        stream.__aiter__.return_value = events(max_output_tokens)
        stream.close = AsyncMock()
        return stream

    monkeypatch.setattr(
        provider,
        "_llm_client",
        lambda _: SimpleNamespace(
            responses=SimpleNamespace(create=create),
        ),
    )


async def test_responses_failed_after_text(client, monkeypatch):
    _responses(
        monkeypatch,
        lambda _: [
            {"type": "response.output_text.delta", "delta": "第一段"},
            {
                "type": "response.failed",
                "response": {
                    "error": {"message": "server_error"},
                    "usage": {"input_tokens": 9, "output_tokens": 4},
                },
            },
        ],
    )
    response = await _chat(client, direct=True)
    other = await _chat(client, direct=True, stream=False)
    assert _sse_payloads(response)[1]["choices"][0]["delta"]["content"] == "第一段"
    (chunk,) = _error_chunks(response)
    assert other.status_code == 502 and "response.failed" in other.json()["error"]["detail"]
    assert chunk["pico_error"] == _machine_fields(other)
    assert chunk["choices"][0]["delta"]["content"] == "【错误】" + other.json()["error"]["message"]
    async with db_mod.session_factory()() as session:
        assert list(await session.scalars(select(db_mod.RunRow.status))) == ["failed", "failed"]
        usages = list(await session.scalars(select(db_mod.RunRow.token_usage_json)))
    assert all(json.loads(raw)["prompt_tokens"] == 9 for raw in usages)


@pytest.mark.parametrize("exhausted", [True, False])
async def test_responses_incomplete_usage(client, monkeypatch, exhausted):
    def events(limit):
        spent = limit if exhausted else 10
        return [
            SimpleNamespace(
                type="response.incomplete",
                response=SimpleNamespace(
                    incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                    usage=SimpleNamespace(
                        input_tokens=7,
                        output_tokens=spent,
                        output_tokens_details={"reasoning_tokens": spent},
                    ),
                ),
            )
        ]

    _responses(monkeypatch, events)
    response = await _chat(client, direct=True)
    other = await _chat(client, direct=True, stream=False)
    (chunk,) = _error_chunks(response)
    assert (
        chunk["pico_error"]
        == _machine_fields(other)
        == {
            "code": "output_exhausted" if exhausted else "empty_output",
            "retryable": not exhausted,
            "owner": "model_upstream",
        }
    )
    assert _sse_payloads(response)[-1]["choices"][0]["finish_reason"] == "length"
    async with db_mod.session_factory()() as session:
        runs = list(await session.scalars(select(db_mod.RunRow)))
        assert len(runs) == 2
        for run in runs:
            usage = json.loads(run.token_usage_json)
            assert run.status == "failed"
            assert usage["completion_tokens"] == usage["reasoning_tokens"] > 0


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("empty", [True, False])
async def test_hosted_empty_or_connection_error(client, monkeypatch, stream, empty):
    monkeypatch.setattr(runtime, "_PI_IMPL", pi_runtime.run_pi_agent)
    cfg = provider.ProviderConfig("deepseek", "test", "", "test")
    monkeypatch.setattr(pi_runtime, "resolve_provider", lambda: cfg)
    monkeypatch.setattr(pi_runtime, "_llm_client", lambda _: None)
    message = SimpleNamespace(content="", tool_calls=[])
    call = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    if not empty:
        call.side_effect = APIConnectionError(request=Request("POST", "https://example.org"))
    monkeypatch.setattr(pi_runtime, "call_once", call)
    response = await _chat(client, stream=stream)
    call.assert_awaited_once()
    if stream:
        (chunk,) = _error_chunks(response)
        fields = chunk["pico_error"]
        text = chunk["choices"][0]["delta"]["content"]
        assert chunk == _sse_payloads(response)[1]
    else:
        assert response.status_code == 502
        fields = _machine_fields(response)
        text = response.json()["error"]["message"]
    assert fields == {
        "code": "empty_output" if empty else "upstream_error",
        "owner": "model_upstream" if empty else "infra",
        "retryable": empty,
    }
    if empty:
        assert text == FAIL_CODES["pi.empty_response"].text
    else:
        assert text == "这次没连上，请检查网络或稍后重试。"
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        assert run.status == "failed"
        if empty:
            assert run.error == EMPTY_RESPONSE_ERROR
            assert user_message_for_error(run.error) == FAIL_CODES["pi.empty_response"].text


@pytest.mark.parametrize("stream", [True, False])
async def test_file_without_text_is_not_empty(client, monkeypatch, stream):
    async def deliver(*, principal, artifact_store, **_kwargs):
        await artifact_store.write(principal, title="教案.md", content="教学目标", kind="file")
        return RunResult(status="succeeded", final_text="")

    monkeypatch.setattr(runtime, "run_agent_runtime", deliver)
    response = await _chat(client, stream=stream)
    assert response.status_code == 200 and not _error_chunks(response)
    async with db_mod.session_factory()() as session:
        assert await session.scalar(select(db_mod.RunRow.status)) == "succeeded"


@pytest.mark.parametrize("outcome", ["exception", "empty", "success"])
async def test_direct_nonstream_cancel(client, monkeypatch, outcome):
    async def late_reply(*_args, **_kwargs):
        stopped = await client.post(f"/v1/runs/{upstream.CALLER.get().run_id}/cancel")
        assert stopped.json()["run"]["status"] == "cancelled"
        if outcome == "exception":
            raise RuntimeError("upstream failed")
        if outcome == "success":
            yield "迟到的回答"

    monkeypatch.setattr(provider, "stream_chat", late_reply)
    response = await _chat(client, direct=True, stream=False)
    assert response.status_code == 409
    assert _machine_fields(response) == {
        "code": "run_cancelled",
        "owner": "teacher_cancel",
        "retryable": False,
    }
    assert response.json()["error"]["detail"] == ""


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter"])
async def test_responses_incomplete_reason(client, monkeypatch, reason):
    _responses(
        monkeypatch,
        lambda limit: [
            {
                "type": "response.incomplete",
                "response": {
                    "incomplete_details": {"reason": reason},
                    "usage": {"input_tokens": 7, "output_tokens": limit},
                },
            }
        ],
    )
    response = await _chat(client, direct=True)
    (chunk,) = _error_chunks(response)
    if reason == "content_filter":
        assert chunk["pico_error"] == {
            "code": "upstream_error",
            "retryable": True,
            "owner": "model_upstream",
        }
    else:
        assert chunk["pico_error"] == {
            "code": "output_exhausted",
            "retryable": False,
            "owner": "model_upstream",
        }
    async with db_mod.session_factory()() as session:
        usage = await session.scalar(select(db_mod.RunRow.token_usage_json))
        assert json.loads(usage)["prompt_tokens"] == 7


@pytest.mark.parametrize("raised", [True, False])
async def test_event_code_does_not_change_appended_text(client, monkeypatch, raised):
    raw = "Pi agent model error (APIConnectionError)"

    async def fail(*, emit, **_kwargs):
        await emit("message.stream", {"text": "第一段"})
        await emit("run.status", {"status": "failed", "code": "pi.runtime_error"})
        if raised:
            raise RuntimeError(raw)
        return RunResult(status="failed", final_text="第一段", error=raw)

    monkeypatch.setattr(runtime, "run_agent_runtime", fail)
    (chunk,) = _error_chunks(await _chat(client))
    assert chunk["pico_error"]["owner"] == "infra"
    assert chunk["choices"][0]["delta"]["content"].strip() == "【错误】" + user_message_for_error(
        raw
    )


async def test_blank_final_text_has_one_error_on_original_prompt(client, monkeypatch):
    response = await _compat_stream(
        client, monkeypatch, RunResult(status="succeeded", final_text="  \n")
    )
    (chunk,) = _error_chunks(response)
    assert chunk == _sse_payloads(response)[1]
    assert chunk["pico_error"]["code"] == "empty_output"
    assert chunk["choices"][0]["delta"]["content"] == "这次没有生成可见回复。请再试一次。"


async def test_empty_hosted_turn_writes_failed_terminal_event(client, monkeypatch):
    async def empty(*, emit, **_kwargs):
        await emit("message.stream", {"text": ""})
        return RunResult(status="succeeded", final_text="")

    monkeypatch.setattr(runtime, "run_agent_runtime", empty)
    response = await _chat(client)
    assert response.status_code == 200
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        events = list(
            await session.scalars(select(db_mod.EventRow).where(db_mod.EventRow.run_id == run.id))
        )
    assert run.status == "failed"
    assert run.error == EMPTY_RESPONSE_ERROR
    failed = [json.loads(event.payload_json) for event in events if event.type == "run.status"]
    (empty_ev,) = [item for item in failed if item.get("code") == "pi.empty_response"]
    want = FAIL_CODES["pi.empty_response"]
    assert empty_ev["status"] == "failed"
    assert empty_ev["reason"] == EMPTY_RESPONSE_ERROR
    assert empty_ev["runtime"] == "fail-closed"
    assert empty_ev["retryable"] is want.retryable
    assert empty_ev["owner"] == want.owner
    assert empty_ev["user_message"] == want.text
    assert want.text in response.text
    tasks = (await client.get("/v1/tasks")).json()["tasks"]
    assert len(tasks) == 1
    latest = tasks[0]["latest_run"]
    assert latest["code"] == "pi.empty_response"
    assert latest["user_message"] == want.text
    assert "empty model output" not in latest["user_message"]


@pytest.mark.parametrize("stream", [True, False])
async def test_direct_pi_empty_response_maps_to_empty_output(client, monkeypatch, stream):
    assert openai_compat._failure_code(EMPTY_RESPONSE_ERROR, status="failed") == (
        502,
        "empty_output",
        True,
    )

    async def empty_fail(*, emit, **_kwargs):
        await emit(
            "run.status",
            enrich_fail_payload(
                {
                    "status": "failed",
                    "code": "pi.empty_response",
                    "reason": EMPTY_RESPONSE_ERROR,
                }
            ),
        )
        return RunResult(
            status="failed",
            final_text="",
            error=EMPTY_RESPONSE_ERROR,
            code="pi.empty_response",
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", empty_fail)
    response = await _chat(client, stream=stream)
    want = FAIL_CODES["pi.empty_response"]
    if stream:
        (chunk,) = _error_chunks(response)
        fields = chunk["pico_error"]
        text = chunk["choices"][0]["delta"]["content"]
    else:
        assert response.status_code == 502
        fields = _machine_fields(response)
        text = response.json()["error"]["message"]
    assert fields == {
        "code": "empty_output",
        "retryable": want.retryable,
        "owner": want.owner,
    }
    assert text == want.text


@pytest.mark.parametrize("stream", [True, False])
async def test_empty_reclassify_does_not_overwrite_prior_failed_run(client, monkeypatch, stream):
    async def raced_empty(*, run_id, **_kwargs):
        async with db_mod.session_factory()() as session:
            run = await session.get(db_mod.RunRow, run_id)
            run.status = "failed"
            run.error = "runner box killed"
            await db_mod.append_event(
                session,
                run_id,
                "run.status",
                enrich_fail_payload(
                    {
                        "status": "failed",
                        "code": "runner.box_killed",
                        "reason": "runner box killed",
                    }
                ),
                commit=False,
            )
            await session.commit()
        return RunResult(status="succeeded", final_text="")

    monkeypatch.setattr(runtime, "run_agent_runtime", raced_empty)
    response = await _chat(client, stream=stream)
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        events = list(
            await session.scalars(select(db_mod.EventRow).where(db_mod.EventRow.run_id == run.id))
        )
    status_events = [json.loads(ev.payload_json) for ev in events if ev.type == "run.status"]
    assert [ev.get("code") for ev in status_events] == ["runner.box_killed"]
    assert run.status == "failed" and run.error == "runner box killed"
    if stream:
        (chunk,) = _error_chunks(response)
        fields = chunk["pico_error"]
        text = chunk["choices"][0]["delta"]["content"]
    else:
        assert response.status_code == 502
        fields = _machine_fields(response)
        text = response.json()["error"]["message"]
    assert fields == {
        "code": "upstream_error",
        "retryable": False,
        "owner": "infra",
    }
    assert FAIL_CODES["pi.empty_response"].text not in text
    assert user_message_for_error("runner box killed") in text
    tasks = (await client.get("/v1/tasks")).json()["tasks"]
    assert tasks[0]["latest_run"]["code"] == "runner.box_killed"


@pytest.mark.parametrize("stream", [True, False])
async def test_empty_reclassify_does_not_append_event_after_cancel(client, monkeypatch, stream):
    async def cancelled_empty(*, run_id, **_kwargs):
        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.json()["run"]["status"] == "cancelled"
        return RunResult(status="succeeded", final_text="")

    monkeypatch.setattr(runtime, "run_agent_runtime", cancelled_empty)
    response = await _chat(client, stream=stream)
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        events = list(
            await session.scalars(select(db_mod.EventRow).where(db_mod.EventRow.run_id == run.id))
        )
    status_events = [json.loads(ev.payload_json) for ev in events if ev.type == "run.status"]
    assert all(ev.get("code") != "pi.empty_response" for ev in status_events)
    assert run.status == "cancelled"
    if stream:
        assert not _error_chunks(response)
    else:
        assert response.status_code == 409
        assert _machine_fields(response) == {
            "code": "run_cancelled",
            "retryable": False,
            "owner": "teacher_cancel",
        }


async def test_artifact_markdown_without_real_artifact_is_failed(client, monkeypatch):
    monkeypatch.setattr(
        runtime,
        "run_agent_runtime",
        AsyncMock(
            return_value=RunResult(
                status="succeeded", final_text="", artifact_markdown="# 草稿"
            )
        ),
    )
    response = await _chat(client, stream=False)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "empty_output"


async def test_cancelled_direct_failure_uses_cancelled_message(client, monkeypatch):
    async def late_error(*_args, **_kwargs):
        run_id = upstream.CALLER.get().run_id
        stopped = await client.post(f"/v1/runs/{run_id}/cancel")
        assert stopped.json()["run"]["status"] == "cancelled"
        raise RuntimeError("upstream failed")

        yield "unreachable"

    monkeypatch.setattr(provider, "stream_chat", late_error)
    response = await _chat(client, direct=True, stream=False)
    assert response.status_code == 409
    assert response.json()["error"]["message"] == user_message_for_error(None, code="cancelled")


@pytest.mark.parametrize("status,reason", [
    (503, "no available channel for model deepseek-flash"),
    (401, "invalid api key"),
    (500, "upstream error: do_request_failed"),
    (500, "upstream error: do_request_failed (request id: 2026122411524123W6PHaGlr)"),
    (500, "upstream error: do_request_failed (request id: 2026122411429123W6PHaGlr)"),
    (None, "Connection error."),
])
async def test_direct_deepseek_outage(client, monkeypatch, status, reason):
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "")
    calls = []

    async def down(**kwargs):
        calls.append(kwargs["model"])
        if status is None:
            raise APIConnectionError(request=Request("POST", "http://127.0.0.1:3000/v1"))
        error = RuntimeError(f"Error code: {status} - {reason}")
        error.status_code = status
        raise error

    endpoint = SimpleNamespace(create=down)
    fake = SimpleNamespace(chat=SimpleNamespace(completions=endpoint), responses=endpoint)
    monkeypatch.setattr(provider, "_llm_client", lambda cfg: fake)
    response = await _chat(client, direct=True)
    (error,) = _error_chunks(response)
    async with db_mod.session_factory()() as session:
        run = await session.scalar(select(db_mod.RunRow))
        assert run.status == "failed"
    assert set(calls) == {"deepseek-flash"}
    text = error["choices"][0]["delta"]["content"]
    assert text.removeprefix("【错误】") == "AI 暂时连不上，请过一会儿再发一次。不是你的问题写错。"


@pytest.mark.parametrize("partial", ['{"text": "半截截断', ""])
@pytest.mark.parametrize("finish_reason", ["content_filter", "SAFETY"])
async def test_direct_content_filter_fails_with_non_retryable_code(
    client, monkeypatch, partial, finish_reason
):
    async def filtered_stream(_prompt, *, usage_out, finish_out, **_kwargs):
        finish_out["finish_reason"] = finish_reason
        usage_out["prompt_tokens"] = 120
        usage_out["completion_tokens"] = 40
        if partial:
            yield partial

    monkeypatch.setattr(provider, "stream_chat", filtered_stream)

    non_stream = await _chat(client, direct=True, stream=False)
    assert non_stream.status_code == 502
    assert _machine_fields(non_stream) == {
        "code": "content_filter",
        "retryable": False,
        "owner": "model_upstream",
    }
    assert "安全审查" in non_stream.json()["error"]["message"]

    streamed = await _chat(client, direct=True, stream=True)
    assert streamed.status_code == 200
    chunks = _error_chunks(streamed)
    assert len(chunks) == 1
    assert chunks[0]["pico_error"] == {
        "code": "content_filter",
        "retryable": False,
        "owner": "model_upstream",
    }
    assert _sse_payloads(streamed)[-1]["choices"][0]["finish_reason"] == finish_reason
    async with db_mod.session_factory()() as session:
        runs = (await session.scalars(select(db_mod.RunRow))).all()
        assert len(runs) == 2
        assert all(r.status == "failed" for r in runs)
        extras = [json.loads(x) for x in (await session.scalars(select(db_mod.UsageEventRow.extra_json))).all()]
        assert len(extras) == 2
        assert all(e["error_code"] == "content_filter" and e["http_status"] == 502 for e in extras)


async def test_direct_length_with_text_still_returns_finish_reason(client, monkeypatch):
    async def length_stream(_prompt, *, usage_out, finish_out, **_kwargs):
        finish_out["finish_reason"] = "length"
        usage_out["completion_tokens"] = 200
        yield '{"text": "truncated"}'

    monkeypatch.setattr(provider, "stream_chat", length_stream)
    resp = await _chat(client, direct=True, stream=False)
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["finish_reason"] == "length"

