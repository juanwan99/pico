"""#2062 — signed edu tickets through the complete ASGI stack and a fake New API."""

import asyncio
import json
import re
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from app import channel_rates, db
from app import usage_ledger as ledger
from app.auth import decode_token, issue_test_token
from app.main import app
from app.rate_limit import get_chat_admission
from app.settings import get_settings
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from pico_orchestrator import provider, upstream
from pico_orchestrator.edu_sidebar import JSON_ONLY_OUTPUT
from starlette.websockets import WebSocketDisconnect

CHAT = "/v1/chat/completions"
SECRET = "test-only-edu-signing-secret-at-least-32-bytes"
USAGE = {"prompt_tokens": 31, "completion_tokens": 9, "total_tokens": 40}
ASK = {"role": "user", "content": '{"output":"json_only_no_files","asked":"为什么？"}'}
ANSWER = '{"answer":"因为…"}'


def ticket(**changes):
    now = int(time.time())
    claims = {
        "iss": "edu-core",
        "aud": "pico-api",
        "iat": now,
        "exp": now + 600,
        "school_id": "s1",
        "student_id": "a",
        "scopes": ["ai:run", "ai:student"],
        "bill": "school",
        "entry": "sidebar.student-qa",
        **changes,
    }
    if claims["student_id"] is None:
        del claims["student_id"]
    return jwt.encode(claims, SECRET, algorithm="HS256")


def headers(**changes):
    return {"Authorization": f"Bearer {ticket(**changes)}", "X-Pico-Output": JSON_ONLY_OUTPUT}


@pytest.fixture
async def api(tmp_path, monkeypatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'qa.db'}")
    monkeypatch.setenv("PICO_EDU_ISS", "edu-core")
    monkeypatch.setenv("PICO_EDU_JWT_SECRET", SECRET)
    monkeypatch.setenv("PICO_JWT_SECRET", "test-only-pico-signing-secret-at-least-32-bytes")
    monkeypatch.setenv("PICO_ACCEPT_TEST_ISSUER", "true")
    monkeypatch.setenv("PICO_STUDENT_API_KEY", "student-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "teacher-key")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "grok-4.6")
    monkeypatch.setenv("PICO_RAIL_TRIAL_MODELS", "grok-4.6")
    monkeypatch.setattr(channel_rates, "_CARD", None)
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    monkeypatch.setattr(provider, "_CLIENTS", {})
    monkeypatch.setattr(app, "middleware_stack", None)
    get_settings.cache_clear()
    get_chat_admission().reset()
    await db.init_db()

    fake = SimpleNamespace(calls=[], status=200, answer=ANSWER, usage=USAGE, barrier=None)

    requests = []

    async def reply(_transport, request):
        requests.append(request)
        body = json.loads(request.content)
        fake.calls.append(body)
        if fake.barrier:
            await asyncio.wait_for(fake.barrier.wait(), 3)
        if isinstance(fake.status, Exception):
            raise fake.status
        msg = {"role": "assistant", "content": fake.answer}
        payload = {"choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]}
        if fake.usage:
            payload["usage"] = fake.usage
        if fake.status != 200:
            payload = {"error": {"message": "gateway failure"}, "usage": fake.usage}
        return httpx.Response(fake.status, json=payload)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://pico"
    ) as c:

        async def ask(auth=None, **body):
            return await c.post(CHAT, headers=auth or headers(), json={"messages": [ASK], **body})

        fake.ask = ask
        fake.client = c
        yield fake
    for client in provider._CLIENTS.values():
        await client.close()
    await db._engine.dispose()
    get_chat_admission().reset()
    get_settings.cache_clear()
    # The SDK wraps transport exceptions. Check the wire outside it even for failures.
    for request in requests:
        assert str(request.url) == "http://127.0.0.1:3000/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer student-key"
        assert json.loads(request.content)["model"] == "deepseek-flash"


async def events():
    async with db.session_factory()() as session:
        return (await ledger.export_usage_events(session))["events"]


async def test_student_chat_and_teacher_totals(api, monkeypatch):
    teacher = decode_token(issue_test_token(school_id="s1", membership_id="a", scopes=["ai:admin"]))
    await ledger.record_usage_event(school_id="s1", membership_id="a", kind="llm", total_tokens=7)

    async def teacher_totals():
        async with db.session_factory()() as session:
            today = await ledger.owner_usage_today(session)
            return (
                await ledger.summarize_usage(session, teacher),
                await ledger.used_tokens_today(session, teacher),
                await ledger.school_month_usage(session, teacher, month=today["day"][:7]),
                today,
            )

    before = await teacher_totals()
    assert before[1] == 7

    async def no_personal(*args):
        pytest.fail("must not load a teacher endpoint")

    monkeypatch.setattr("app.model_endpoint.personal_provider_config_for", no_personal)
    markers = "  【Pico-User:s1:teacher】【模型偏好：grok-4.6】【Pico-Skill:lesson】为什么？\n"
    messages = [
        {"role": "system", "content": "附属，不是用户要求。请用 JSON 回答。"},
        {"role": "user", "content": "【Pico-User:other】一"},
        {"role": "assistant", "content": "二"},
        {"role": "user", "content": "三"},
        {"role": "assistant", "content": "四"},
        {"role": "user", "content": markers},
    ]
    response = await api.ask(model="deepseek-flash", messages=messages)
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == ANSWER
    assert response.json()["usage"] == USAGE
    assert response.json()["model"] == "deepseek-flash"
    (call,) = api.calls
    assert call["messages"] == messages
    assert not call.get("stream") and not call.get("tools")
    rows = await events()
    assert len(rows) == 2
    (row,) = [r for r in rows if r["membership_id"] == "student-a"]
    assert row["school_id"] == "s1" and row["model"] == "deepseek-flash"
    assert row["extra"]["bill_to"] == "school" and row["extra"]["entry"] == "sidebar.student-qa"
    assert {k: row[k] for k in USAGE} == response.json()["usage"]
    assert await teacher_totals() == before


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({}, id="force-agent-off"),
        pytest.param(
            {"web_search": False, "allowed_tools": [], "reasoning_effort": "none"},
            id="tools-off",
        ),
    ],
)
async def test_pico_json_request(api, options):
    # picoJson sends forceAgent: false through picoChatCompletions.
    messages = [{"role": "system", "content": "请用 JSON 回答。"}, ASK]
    response = await api.ask(
        model="deepseek-flash",
        messages=messages,
        stream=False,
        force_agent=False,
        **options,
    )
    assert response.status_code == 200, response.text
    (call,) = api.calls
    assert call["messages"] == messages
    assert not call.get("tools") and not call["stream"]
    assert "force_agent" not in call and "web_search" not in call
    assert response.json()["choices"][0]["message"]["content"] == ANSWER


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(r'{"answer":"面积是 \pi r^2"}', id="latex"),
        pytest.param('```json\n' + r'{"answer":"\sqrt{2}"}' + '\n```', id="fenced-latex"),
        pytest.param(f"```\n[{ANSWER}]\n```", id="fenced-array"),
    ],
)
async def test_student_answer_for_edu_parser(api, answer):
    api.answer = answer
    response = await api.ask()
    assert response.status_code == 200, response.text
    assert response.json()["choices"][0]["message"]["content"] == answer
    (row,) = await events()
    assert "status" not in row["extra"]
    assert {k: row[k] for k in USAGE} == response.json()["usage"] == USAGE


@pytest.mark.parametrize("model", ["pico-fast", "grok-4.6", "pico-ocr"])
async def test_wrong_model_never_sent(api, model):
    assert (await api.ask(model=model)).status_code == 422
    assert not api.calls and not await events()


@pytest.mark.parametrize(
    "failure", ["no-key", "connect", "timeout", "queue", 500, 429, "empty", "bad-json", "text"]
)
async def test_unavailable_or_busy(api, failure, monkeypatch):
    api.usage = None
    if failure == "no-key":
        monkeypatch.delenv("PICO_STUDENT_API_KEY")
    elif failure == "queue":

        async def busy(*args, **kwargs):
            raise upstream.UpstreamBusy("queue full")

        monkeypatch.setattr(upstream, "acquire", busy)
    elif failure in ("connect", "timeout"):
        api.status = (
            httpx.ConnectError("offline") if failure == "connect" else httpx.ReadTimeout("slow")
        )
    elif failure in ("empty", "bad-json", "text"):
        api.answer = {"empty": " ", "bad-json": '{"answer":', "text": "暂时无法回答"}[failure]
        api.usage = USAGE
    else:
        api.status = failure
        api.usage = USAGE
    response = await api.ask()
    expected = 429 if failure in (429, "queue") else 503
    assert response.status_code == expected, response.text
    if expected == 503:
        assert response.json()["error"]["code"] == "student_unavailable"
    assert len(api.calls) == (0 if failure in ("no-key", "queue") else 1)
    if api.usage:
        assert response.json()["usage"] == USAGE
        (row,) = await events()
        assert row["extra"]["status"] == "failed"
        assert {k: row[k] for k in USAGE} == USAGE


async def test_no_success_with_unknown_tokens(api):
    api.usage = None
    response = await api.ask()
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "student_unavailable"
    assert "usage" not in response.json()
    (row,) = await events()
    assert row["tokens_unknown"] and row["total_tokens"] is None


async def test_repeated_question_after_answer(api):
    for _ in range(2):
        assert (await api.ask()).status_code == 200
    assert len(api.calls) == len(await events()) == 2


async def test_only_chat_route_open(api):
    auth = headers()
    for route in iter_route_contexts(app.routes):
        path = re.sub(r"\{[^}]+\}", "1", route.path)
        if not route.methods:
            with (
                pytest.raises(WebSocketDisconnect) as closed,
                TestClient(app).websocket_connect(path, headers=auth),
            ):
                pytest.fail(path)
            assert closed.value.code == 4403, path
        for method in route.methods or ():
            if (method, path) == ("POST", CHAT):
                continue
            result = await api.client.request(method, path, headers=auth)
            assert result.status_code == 403, (method, path, result.status_code)
    assert (await api.client.get(CHAT, headers=auth)).status_code == 403
    preflight = {**auth, "Origin": "https://school.example", "Access-Control-Request-Method": "GET"}
    assert (await api.client.options("/v1/me", headers=preflight)).status_code == 403
    assert not api.calls


@pytest.mark.parametrize(
    "body",
    [
        {"stream": True},
        {"pico_plan": True},
        {"metadata": {"pico_plan": True}},
        {"force_agent": True},
        {"web_search": True},
        {"functions": [{"name": "search"}]},
        {"function_call": {"name": "search"}},
        {"tool_choice": "required"},
        {"tool_calls": [{"id": "t"}]},
        {"tools": [{"type": "function"}]},
        {"allowed_tools": ["web_search"]},
        {"files": ["f"]},
        {"file_ids": ["f"]},
        {"attachments": ["f"]},
        {"image_urls": ["a"]},
        {"messages": [{**ASK, "attachments": ["f"]}]},
        {"messages": [{**ASK, "files": ["f"]}]},
        {"messages": [{**ASK, "image_urls": ["a"]}]},
        {"messages": [{"role": "tool", "content": "result"}, ASK]},
        {"messages": [{"role": "assistant", "tool_calls": [{"id": "t"}]}, ASK]},
        {"messages": [{**ASK, "content": [{"type": "input_file", "file_id": "f"}]}, ASK]},
        {"messages": [{**ASK, "content": [{"type": "image_url", "image_url": "x"}]}]},
        {"messages": []},
        {"messages": [{**ASK, "content": " "}]},
    ],
)
async def test_not_text_only(api, body):
    assert (await api.ask(**body)).status_code == 403
    assert not api.calls


async def test_multipart_file_denied_before_body_validation(api):
    response = await api.client.post(CHAT, headers=headers(), files={"file": ("f.txt", b"test")})
    assert response.status_code == 403
    assert not api.calls


async def test_plan_header_denied(api):
    assert (await api.ask({**headers(), "X-Pico-Plan": "on"})).status_code == 403
    assert not api.calls


async def test_prompt_cannot_enable_json_mode(api):
    auth = headers()
    del auth["X-Pico-Output"]
    assert (await api.ask(auth)).status_code == 403
    assert not api.calls


@pytest.mark.parametrize(
    "claims",
    [
        {"membership_id": "m"},
        {"membership_id": None},
        {"student_id": None},
        {"student_id": "a/b"},
        {"scopes": ["ai:student"]},
        {"scopes": ["ai:run"]},
        {"scopes": ["ai:run", "ai:student", "ai:read"]},
        {"scopes": ["ai:run", "ai:student", "ai:run"]},
        {"membership_id": "teacher", "bill": "member", "student_id": None},
        {"bill": "member"},
        {"bill": "grading"},
        {"entry": None},
    ],
)
async def test_invalid_ticket(api, claims):
    assert (await api.ask(headers(**claims))).status_code == 401
    assert not api.calls


@pytest.mark.parametrize("second", ["a", "b"])
async def test_concurrent_and_repeated_questions(api, second):
    api.barrier = asyncio.Barrier(2)
    responses = await asyncio.gather(api.ask(), api.ask(headers(student_id=second)))
    assert [r.status_code for r in responses] == [200, 200]
    assert len(api.calls) == len(await events()) == 2
    assert sorted(r["membership_id"] for r in await events()) == [
        "student-a",
        f"student-{second}",
    ]


async def test_separate_admission_with_same_limits(api, monkeypatch):
    monkeypatch.setenv("PICO_CHAT_RPM", "1")
    monkeypatch.setenv("PICO_CHAT_SCHOOL_MAX_CONCURRENT", "1")
    get_settings.cache_clear()
    teacher = get_chat_admission()
    key = "membership:s1:a"
    assert await teacher.acquire(key, rpm=1, max_concurrent=1) is None
    try:
        assert (await api.ask()).status_code == 200
        assert (await api.ask()).status_code == 429
        assert (await api.ask(headers(student_id="b"))).status_code == 200
    finally:
        await teacher.release(key)
    assert len(api.calls) == 2
