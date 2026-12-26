from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))

from app.auth import issue_test_token
from app.openai_compat import (
    _assert_model_allowed,
    _effective_max_tokens,
    _principal_from_auth,
)
from app.rate_limit import (
    ChatAdmission,
    _rate_limit_key,
    parse_chat_caps_json,
    resolve_chat_caps,
    school_from_key,
)
from app.settings import Settings


def test_host_shell_models_follow_api_allowlist() -> None:
    compose = (ROOT / "docker-compose.host.yml").read_text()
    assert "OPENAI_MODELS: ${PICO_ALLOWED_MODELS:?set PICO_ALLOWED_MODELS}" in compose
    assert "OPENAI_MODELS: moonshot-v1-8k" not in compose


def _valid_production(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "pico_env": "production",
        "pico_jwt_secret": "jwt-" + "a" * 40,
        "pico_accept_test_issuer": False,
        "pico_openai_proxy_key": "proxy-" + "b" * 40,
        # Product default brain = DeepSeek (first allowlist entry = shell default).
        "deepseek_api_key": "model-key",
        "pico_model_provider": "deepseek",
        "pico_allowed_models": "pico-fast,pico-deep",
        "pico_chat_rpm": 30,
        "pico_chat_max_concurrent": 4,
        "pico_run_max_tokens": 4096,
        "pico_dangerous_tools_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"pico_jwt_secret": "change-me-dev-only-not-for-prod-32b!"}, "PICO_JWT_SECRET"),
        ({"pico_jwt_secret": ""}, "PICO_JWT_SECRET"),
        ({"pico_openai_proxy_key": "pico-dev"}, "PICO_OPENAI_PROXY_KEY"),
        ({"kimi_api_key": "", "deepseek_api_key": ""}, "DEEPSEEK_API_KEY|KIMI_API_KEY"),
        ({"pico_allowed_models": ""}, "PICO_ALLOWED_MODELS"),
        ({"pico_allowed_models": "pico-agent"}, "provider model"),
    ],
)
def test_production_configuration_fails_closed(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _valid_production(**overrides).validate_production()


def test_production_allows_gpt55_on_pico_fast_deep_lanes() -> None:
    _valid_production(
        deepseek_model="gpt-5.6-sol",
        deepseek_base_url="https://superaichao.xin/openai",
    ).validate_production()
    with pytest.raises(ValueError, match="BREAK_GLASS"):
        _valid_production(pico_accept_test_issuer=True).validate_production()



def test_production_allows_deepseek_flash_brain_and_ocr_lane() -> None:
    """edu-core#3522: DeepSeek official (deepseek-flash) is the brain; edu marking
    asks for the pico-ocr lane. A bare model id still is not allowed."""
    settings = _valid_production(deepseek_model="deepseek-flash")
    settings.validate_production()
    _assert_model_allowed("deepseek-flash", settings)
    _assert_model_allowed("openAI/deepseek-flash", settings)
    _assert_model_allowed("pico-ocr", settings)
    _assert_model_allowed("pico-ocr-verify", settings)
    _assert_model_allowed("pico-rubric", settings)
    with pytest.raises(HTTPException):
        _assert_model_allowed("gemini-3.8-flash", settings)
    with pytest.raises(HTTPException):
        _assert_model_allowed("gpt-6.2-sol", settings)
    # edu-core#5598: marking scores once; the second-scorer lane is gone.
    with pytest.raises(HTTPException):
        _assert_model_allowed("pico-score2", settings)

def test_production_break_glass_is_explicit_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    settings = _valid_production(
        pico_accept_test_issuer=True,
        pico_allow_test_issuer_break_glass=True,
    )
    settings.validate_production()
    assert "SECURITY BREAK-GLASS" in caplog.text


def test_production_rejects_default_proxy_but_accepts_strong_internal_proxy() -> None:
    settings = _valid_production()
    with pytest.raises(HTTPException) as rejected:
        _principal_from_auth("Bearer pico-dev", settings)
    assert rejected.value.status_code == 401

    principal = _principal_from_auth(
        f"Bearer {settings.pico_openai_proxy_key}",
        settings,
    )
    assert principal.raw["proxy"] is True


def test_production_model_allowlist_rejects_unknown() -> None:
    settings = _valid_production()
    _assert_model_allowed("openAI/deepseek-chat", settings)
    _assert_model_allowed("pico-agent", settings)
    _assert_model_allowed("pico", settings)
    with pytest.raises(HTTPException) as rejected:
        _assert_model_allowed("unknown-expensive-model", settings)
    assert rejected.value.status_code == 400


def test_production_template_defaults_to_deepseek_not_kimi() -> None:
    """E1/E2E-DEFAULT: shell default must not be broken kimi-k2.x."""
    example = (ROOT / ".env.production.example").read_text(encoding="utf-8")
    assert "PICO_ALLOWED_MODELS=pico-fast,pico-deep" in example
    assert "PICO_ALLOWED_MODELS=kimi-k2.6" not in example
    compose = (ROOT / "docker-compose.host.yml").read_text(encoding="utf-8")
    assert "OPENAI_MODELS: ${PICO_ALLOWED_MODELS:?set PICO_ALLOWED_MODELS}" in compose
    assert "PICO_HOOK_SERVICE_TOKEN: ${PICO_HOOK_SERVICE_TOKEN:-}" in compose
    # Dev compose first entry = Pico dual-mode shell
    dev = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "OPENAI_MODELS: pico-fast,pico-deep" in dev


def test_requested_tokens_are_clamped_to_global_cap() -> None:
    assert _effective_max_tokens(999_999, 4096) == 4096
    assert _effective_max_tokens(512, 4096) == 512
    assert _effective_max_tokens(None, 1024) == 1024
    # json_only (edu sidebar extraction) gets room for a whole JSON (#1116).
    assert _effective_max_tokens(None, 32_000) == 2048
    assert _effective_max_tokens(None, 32_000, json_only=True) == 8192
    assert _effective_max_tokens(None, 4096, json_only=True) == 4096
    assert _effective_max_tokens(300, 32_000, json_only=True) == 300
    # edu-core#5603: thinking on → room for the thinking, not 8192
    assert _effective_max_tokens(None, 32_000, json_only=True, thinking=True) == 16_384
    assert _effective_max_tokens(None, 32_000, thinking=True) == 16_384
    assert _effective_max_tokens(None, 12_000, thinking=True) == 12_000
    assert _effective_max_tokens(4000, 32_000, json_only=True, thinking=True) == 4000


async def test_chat_admission_enforces_concurrency_and_rpm() -> None:
    admission = ChatAdmission()
    assert await admission.acquire("ip", rpm=2, max_concurrent=1) is None
    assert await admission.acquire("ip", rpm=2, max_concurrent=1) == "concurrency_limit"
    await admission.release("ip")
    assert await admission.acquire("ip", rpm=2, max_concurrent=1) is None
    await admission.release("ip")
    assert await admission.acquire("ip", rpm=2, max_concurrent=1) == "rate_limit"


async def test_chat_admission_allows_four_then_busy() -> None:
    admission = ChatAdmission()
    for _ in range(4):
        assert await admission.acquire("membership:school:m", rpm=30, max_concurrent=4) is None
    assert (
        await admission.acquire("membership:school:m", rpm=30, max_concurrent=4)
        == "concurrency_limit"
    )
    assert await admission.acquire("membership:school:other", rpm=30, max_concurrent=4) is None


@pytest.mark.asyncio
async def test_chat_admission_school_cap_across_members() -> None:
    admission = ChatAdmission()
    assert (
        await admission.acquire(
            "membership:school-a:m1", rpm=30, max_concurrent=4, school_max_concurrent=1
        )
        is None
    )
    assert (
        await admission.acquire(
            "membership:school-a:m2", rpm=30, max_concurrent=4, school_max_concurrent=1
        )
        == "concurrency_limit"
    )
    assert (
        await admission.acquire(
            "membership:school-b:m1", rpm=30, max_concurrent=4, school_max_concurrent=1
        )
        is None
    )
    snap = admission.snapshot()
    assert snap["inflight_total"] == 2
    assert snap["school_count"] == 2
    assert snap["inflight_max"] == 1
    assert "school-a" not in json.dumps(snap)


def test_resolve_chat_caps_json_override() -> None:
    settings = Settings(
        _env_file=None,
        pico_chat_rpm=30,
        pico_chat_max_concurrent=4,
        pico_chat_school_max_concurrent=16,
        pico_chat_caps_json=json.dumps(
            {
                "school:demo": {"school_max_concurrent": 2},
                "membership:demo:m1": {"rpm": 5, "max_concurrent": 1},
            }
        ),
    )
    rpm, person, school = resolve_chat_caps("membership:demo:m1", settings)
    assert rpm == 5
    assert person == 1
    assert school == 2
    assert parse_chat_caps_json("not-json") == {}
    assert school_from_key("ip:1.2.3.4") is None
    assert school_from_key("membership:demo:m1") == "demo"


async def test_chat_admission_isolated_by_membership_on_same_ip() -> None:
    settings = Settings()
    shared_scope = {
        "client": ("203.0.113.10", 1234),
        "headers": [],
    }

    def key_for(member: str) -> str:
        token = issue_test_token(
            school_id="school-a",
            membership_id=member,
            settings=settings,
        )
        scope = {
            **shared_scope,
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        return _rate_limit_key(scope, settings)

    member_a = key_for("member-a")
    member_b = key_for("member-b")
    assert member_a != member_b

    admission = ChatAdmission()
    assert await admission.acquire(member_a, rpm=1, max_concurrent=1) is None
    await admission.release(member_a)
    assert await admission.acquire(member_a, rpm=1, max_concurrent=1) == "rate_limit"
    assert await admission.acquire(member_b, rpm=1, max_concurrent=1) is None
    await admission.release(member_b)


def test_chat_rate_limit_falls_back_to_ip_without_principal() -> None:
    scope = {"client": ("203.0.113.10", 1234), "headers": []}
    assert _rate_limit_key(scope, Settings()) == "ip:203.0.113.10"


@pytest.mark.asyncio
async def test_chat_rate_limit_middleware_returns_human_chinese_429(monkeypatch) -> None:
    """R6: busy/rate-limit responses carry Chinese user_message, not bare stacks."""
    import app.rate_limit as rl
    from app.rate_limit import ChatRateLimitMiddleware
    from app.settings import Settings

    class _App:
        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    settings = Settings(_env_file=None, pico_chat_rpm=1, pico_chat_max_concurrent=0)
    monkeypatch.setattr(rl, "get_settings", lambda: settings)
    middleware = ChatRateLimitMiddleware(_App())
    scope = {
        "type": "http",
        "path": "/v1/chat/completions",
        "method": "POST",
        "client": ("203.0.113.10", 1),
        "headers": [],
    }
    messages: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        messages.append(message)

    await middleware(scope, receive, send)
    starts = [m for m in messages if m.get("type") == "http.response.start"]
    assert starts and starts[0]["status"] == 429
    body = b"".join(
        m.get("body", b"") for m in messages if m.get("type") == "http.response.body"
    ).decode("utf-8")
    assert "user_message" in body
    assert any(token in body for token in ("并发", "繁忙", "限流", "频繁"))


@pytest.mark.asyncio
async def test_ocr_lane_gets_its_own_wider_bucket(monkeypatch) -> None:
    """edu-core#3927: pico-ocr marking calls 16 at once / 300 per minute per
    person in their own bucket; the same teacher's chat stays at 4 / 30."""
    import app.rate_limit as rl
    from app.rate_limit import ChatRateLimitMiddleware

    settings = Settings(_env_file=None)
    assert (settings.pico_ocr_max_concurrent, settings.pico_ocr_rpm) == (16, 300)
    assert (settings.pico_chat_max_concurrent, settings.pico_chat_rpm) == (4, 30)
    monkeypatch.setattr(rl, "get_settings", lambda: settings)
    admission = ChatAdmission()
    monkeypatch.setattr(rl, "get_chat_admission", lambda: admission)

    import asyncio

    gate = asyncio.Event()
    seen_bodies: list[bytes] = []

    class _App:
        async def __call__(self, scope, receive, send):
            message = await receive()
            seen_bodies.append(message["body"])
            await gate.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    middleware = ChatRateLimitMiddleware(_App())
    token = issue_test_token(school_id="school-a", membership_id="m1", settings=settings)

    async def call(model: str) -> int:
        body = json.dumps({"model": model, "messages": []}).encode()
        chunks = [body[:5], body[5:]]

        async def receive():
            part = chunks.pop(0)
            return {"type": "http.request", "body": part, "more_body": bool(chunks)}

        status: list[int] = []

        async def send(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])

        scope = {
            "type": "http",
            "path": "/v1/chat/completions",
            "method": "POST",
            "client": ("203.0.113.10", 1),
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        await middleware(scope, receive, send)
        return status[0]

    ocr = [asyncio.create_task(call("pico-ocr")) for _ in range(17)]
    chat = [asyncio.create_task(call("pico-fast")) for _ in range(5)]
    await asyncio.sleep(0.05)
    gate.set()
    ocr_status = await asyncio.gather(*ocr)
    chat_status = await asyncio.gather(*chat)
    assert sorted(ocr_status) == [200] * 16 + [429]
    assert sorted(chat_status) == [200] * 4 + [429]
    # The app still reads the whole body after the middleware peeked at it.
    assert all(json.loads(b)["model"] in {"pico-ocr", "pico-fast"} for b in seen_bodies)

    rpm, person, _ = resolve_chat_caps("membership:school-a:m1:pico-ocr", settings)
    assert (rpm, person) == (300, 16)
    assert school_from_key("membership:school-a:m1:pico-ocr") == "school-a"


@pytest.mark.asyncio
async def test_exam_grading_scope_is_never_rate_limited(monkeypatch) -> None:
    """Owner 11-01「阅卷不能限速」: a marking ticket (ai:exam-grading) goes straight
    through even past the person / school caps; the same teacher's chat is still capped."""
    import asyncio

    import app.rate_limit as rl
    from app.auth import EXAM_GRADING_SCOPE
    from app.rate_limit import ChatRateLimitMiddleware

    settings = Settings(_env_file=None, pico_chat_rpm=2, pico_chat_school_max_concurrent=3)
    monkeypatch.setattr(rl, "get_settings", lambda: settings)
    monkeypatch.setattr(rl, "get_chat_admission", lambda: ChatAdmission())
    gate = asyncio.Event()

    class _App:
        async def __call__(self, scope, receive, send):
            await gate.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    middleware = ChatRateLimitMiddleware(_App())
    grading = issue_test_token(
        school_id="school-a",
        membership_id="m1",
        scopes=["ai:run", "ai:read", "ai:school-run", EXAM_GRADING_SCOPE],
        settings=settings,
    )
    chat = issue_test_token(school_id="school-a", membership_id="m1", settings=settings)

    async def call(token: str) -> int:
        async def receive():
            return {"type": "http.request", "body": b'{"model":"pico-fast"}', "more_body": False}

        status: list[int] = []

        async def send(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])

        scope = {
            "type": "http",
            "path": "/v1/chat/completions",
            "method": "POST",
            "client": ("203.0.113.10", 1),
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        await middleware(scope, receive, send)
        return status[0]

    marking = [asyncio.create_task(call(grading)) for _ in range(40)]
    chats = [asyncio.create_task(call(chat)) for _ in range(3)]
    await asyncio.sleep(0.05)
    gate.set()
    assert await asyncio.gather(*marking) == [200] * 40
    assert sorted(await asyncio.gather(*chats)) == [200, 200, 429]
