"""Machine-readable failure metadata on chat-completion streams."""

from __future__ import annotations

import json

import pytest
from app import db as db_mod
from app.auth import issue_test_token
from app.main import app
from app.settings import get_settings
from fastapi.testclient import TestClient
from pico_orchestrator.run_types import RunResult


def _sse_payloads(response) -> list[dict]:
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]


def _compat_stream(tmp_path, monkeypatch, runtime_result, *, model: str = "pico-fast"):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'compat.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_EDU_BASE_URL", "")
    db_mod._engine = None
    db_mod._Session = None
    get_settings.cache_clear()

    async def fake_runtime(**_kwargs):
        if isinstance(runtime_result, BaseException):
            raise runtime_result
        return runtime_result

    monkeypatch.setattr("pico_orchestrator.runtime.run_agent_runtime", fake_runtime)
    token = issue_test_token(
        school_id="school-a", membership_id="m-a", scopes=["ai:run"], settings=get_settings()
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}", "X-Pico-Membership-Id": "school-a:m-a"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": "写一份教案"}],
                "stream": True,
            },
        )
    db_mod._engine = None
    db_mod._Session = None
    get_settings.cache_clear()
    return response


def _error_chunks(response) -> list[dict]:
    return [payload for payload in _sse_payloads(response) if "pico_error" in payload]


def test_box_error_chunk_carries_pico_error(tmp_path, monkeypatch) -> None:
    response = _compat_stream(tmp_path, monkeypatch, RuntimeError("upstream failed"))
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


def test_direct_stream_error_keeps_text_and_adds_pico_error(tmp_path, monkeypatch) -> None:
    async def broken_stream(*_args, **_kwargs):
        yield "已有正文"
        raise RuntimeError("upstream failed")

    monkeypatch.setattr("pico_orchestrator.provider.stream_chat", broken_stream)
    monkeypatch.setattr("app.openai_compat._use_direct_model", lambda *args, **kwargs: True)
    response = _compat_stream(
        tmp_path, monkeypatch, RunResult(status="succeeded", final_text=""), model="pico-fast"
    )
    payloads = _sse_payloads(response)
    content = "".join(
        (payload["choices"][0]["delta"] or {}).get("content") or "" for payload in payloads
    )
    assert "已有正文" in content
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    assert chunks[0]["choices"][0]["delta"]["content"].startswith("【错误】")


@pytest.mark.parametrize(
    ("final_text", "error", "code", "retryable"),
    [
        ("已有正文", "timeout", "timeout", False),
        ("", "output exhausted", "output.truncated", False),
        ("", "empty model output: thinking used the whole token budget", None, False),
        ("已有正文", "upstream failed", None, True),
    ],
)
def test_failed_box_turn_carries_pico_error_with_or_without_text(
    tmp_path, monkeypatch, final_text: str, error: str, code: str | None, retryable: bool
) -> None:
    response = _compat_stream(
        tmp_path,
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


def test_box_wall_timeout_error_is_not_retryable_and_keeps_plain_text(
    tmp_path, monkeypatch
) -> None:
    response = _compat_stream(tmp_path, monkeypatch, RuntimeError("true pi timeout after 600s"))
    chunks = _error_chunks(response)
    assert len(chunks) == 1
    assert not chunks[0]["choices"][0]["delta"]["content"].startswith("【错误】")
    assert chunks[0]["pico_error"]["retryable"] is False
    assert chunks[0]["pico_error"]["owner"] == "budget_limit"


def test_cancelled_box_turn_has_no_pico_error(tmp_path, monkeypatch) -> None:
    response = _compat_stream(
        tmp_path,
        monkeypatch,
        RunResult(status="cancelled", final_text="", error="cancelled", code="cancelled"),
    )
    assert response.status_code == 200
    assert _error_chunks(response) == []


def test_normal_box_stream_has_no_failure_fields(tmp_path, monkeypatch) -> None:
    response = _compat_stream(
        tmp_path, monkeypatch, RunResult(status="succeeded", final_text="正常回答")
    )
    assert response.status_code == 200
    assert all(
        "pico_error" not in payload and "pico_retry" not in payload
        for payload in _sse_payloads(response)
    )


def test_failure_response_owner_and_retryability_are_shared() -> None:
    from app.openai_compat import _failure_response

    body = json.loads(
        _failure_response("timeout", status="failed", run_id="r", run_code="timeout").body
    )
    assert body["error"]["owner"] == "budget_limit"
    assert body["error"]["retryable"] is False
