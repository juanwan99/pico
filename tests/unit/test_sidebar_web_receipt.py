"""#1749: only this sidebar Pi run's web events reach the completion."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from app import db, openai_compat
from app.auth import issue_test_token
from app.settings import get_settings
from pico_orchestrator import provider, runtime, web_tools
from pico_orchestrator.run_types import RunResult
from sqlalchemy import event


@pytest.fixture
async def reads(tmp_path, monkeypatch):
    monkeypatch.setenv("PICO_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'sidebar.db'}")
    monkeypatch.setenv("PICO_JWT_SECRET", "test-secret-at-least-32-bytes-long!!")
    monkeypatch.setenv("PICO_ENV", "development")
    monkeypatch.setenv("PICO_EDU_BASE_URL", "")
    monkeypatch.setenv("PICO_RUNNER_URL", "")
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    # The sidebar hook wraps the current runtime once. Restore its flag with the fake.
    monkeypatch.setattr(runtime, "_edu_sidebar_pi_hint", False, raising=False)
    get_settings.cache_clear()
    await db.init_db()
    queries = []

    @event.listens_for(db._engine.sync_engine, "before_cursor_execute")
    def count_reads(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and "search.sources" in parameters:
            queries.append(parameters)

    yield queries
    await db._engine.dispose()
    get_settings.cache_clear()


async def _chat(*, stream=False, member="a", entry="sidebar.propose", prompt="查一下", **extra):
    token = issue_test_token(school_id="school-a", membership_id=member, entry=entry)
    messages = [{"role": "user", "content": prompt}]
    if entry.startswith("sidebar."):
        messages.insert(0, {"role": "system", "content": openai_compat.EDU_SIDEBAR_MARK})
    return await openai_compat.chat_completions(
        openai_compat.ChatCompletionRequest(
            model="pico-fast", messages=messages, stream=stream, **extra
        ),
        authorization=f"Bearer {token}",
        x_conversation_id="same-conversation",
        x_workspace_id=None,
        x_pico_membership_id=None,
        x_pico_display_name=None,
        x_pico_output=None,
        x_pico_plan=None,
        settings=get_settings(),
    )


async def _frames(response):
    raw = [chunk async for chunk in response.body_iterator]
    assert raw.pop() == b"data: [DONE]\n\n"
    frames = [json.loads(chunk.removeprefix(b"data: ")) for chunk in raw]
    assert frames[-1]["choices"][0]["finish_reason"] == "stop"
    assert all("pico_web_search" not in frame for frame in frames[:-1])
    return frames


def _sources(tool, *urls, message=""):
    return {
        "tool": tool,
        "retrieved": bool(urls),
        "honest_miss": not urls,
        "sources": [{"url": url} for url in urls],
        "message": message,
    }


@pytest.mark.parametrize("stream", [False, True])
async def test_all_calls_in_order_with_mutations_and_final_text(reads, monkeypatch, stream):
    urls = [f"https://example.org/{i}" for i in range(8)]
    mutation = {"affordanceId": "shell.nav", "params": {"tab": "home"}}

    async def run(*, emit, **kwargs):
        await emit("search.sources", _sources("kb_search", "https://example.org/kb"))
        await emit("search.sources", _sources("web_search", "http://localhost", urls[0]))
        await emit("search.sources", _sources("web_fetch", urls[0] + "#ws_call_id=abc"))
        await emit("search.sources", _sources("web_fetch", urls[1]))
        await emit("search.sources", _sources("web_search", *urls[2:]))
        await emit("search.sources", _sources("web_search", message="检索超时"))
        return RunResult(
            status="succeeded",
            final_text="正文",
            page_mutations=[mutation],
            token_usage={"completion_tokens": 17},
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    reply = await _chat(stream=stream, metadata={"affordances": [{"id": "shell.nav"}]})
    if stream:
        frames = await _frames(reply)
        assert frames[1]["choices"][0]["delta"]["content"] == "正文"
        reply = frames[-1]
    else:
        assert reply["choices"][0]["message"]["content"] == "正文"
    assert reply["pico_mutations"] == [mutation]
    assert "usage" not in reply
    hits = reply["pico_web_search"]
    assert hits["retrieved"] is True and hits["honest_miss"] is False
    assert "超时" not in hits["message"]
    assert [s["url"] for s in hits["sources"]] == urls[:6]
    assert len(reads) == 1


async def test_first_delta_precedes_later_fetch_and_receipt(reads, monkeypatch):
    release = asyncio.Event()
    url = "https://example.org/page"

    async def run(*, emit, **kwargs):
        await emit("message.stream", {"text": "首段"})
        await release.wait()
        await emit("search.sources", _sources("web_fetch", url))
        await emit("message.stream", {"text": "末段"})
        return RunResult(status="succeeded", final_text="首段末段")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    response = await _chat(stream=True)
    it = response.body_iterator
    await anext(it)  # assistant role
    try:
        first = json.loads((await asyncio.wait_for(anext(it), 5)).removeprefix(b"data: "))
        assert first["choices"][0]["delta"] == {"content": "首段"}
        assert "pico_web_search" not in first and not reads
    finally:
        release.set()
    last, finish = await _frames(response)
    assert last["choices"][0]["delta"] == {"content": "末段"}
    assert finish["pico_web_search"]["sources"][0]["url"] == url
    assert len(reads) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "tool,message", [("web_search", "检索失败"), ("web_fetch", "未读取到正文")]
)
async def test_only_misses(reads, monkeypatch, stream, tool, message):
    async def run(*, emit, **kwargs):
        await emit("search.sources", _sources("kb_search", "https://example.org/kb"))
        await emit("search.sources", _sources(tool, message=message))
        return RunResult(status="succeeded", final_text="没有查到")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    reply = await _chat(stream=stream)
    hits = ((await _frames(reply))[-1] if stream else reply)["pico_web_search"]
    assert hits["retrieved"] is False and hits["honest_miss"] is True
    assert hits["sources"] == [] and hits["message"] == message


async def test_same_conversation_concurrent_members_and_next_turn(reads, monkeypatch):
    both = asyncio.Barrier(2)

    async def run(*, emit, principal, prompt, **kwargs):
        if prompt == "校内":
            await emit("search.sources", _sources("kb_search", "https://example.org/kb"))
        else:
            url = f"https://example.org/{principal.membership_id}"
            await emit("search.sources", _sources("web_search", url))
            await both.wait()
        return RunResult(status="succeeded", final_text="答复")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    a, b = await asyncio.wait_for(asyncio.gather(_chat(), _chat(member="b")), 10)
    next_turn = await _frames(await _chat(stream=True, prompt="校内"))
    assert "pico_web_search" not in next_turn[-1]
    for member, reply in zip(("a", "b"), (a, b)):
        urls = [s["url"] for s in reply["pico_web_search"]["sources"]]
        assert urls == [f"https://example.org/{member}"]


@pytest.mark.parametrize("entry", ["sidebar.propose", "workbench.chat", "sidebar.lesson-chat"])
async def test_no_web_or_other_seat(reads, monkeypatch, entry):
    async def run(*, emit, **kwargs):
        if entry != "sidebar.propose":
            await emit("search.sources", _sources("web_search", "https://example.org/"))
        return RunResult(status="succeeded", final_text="答复")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    if entry == "sidebar.lesson-chat":
        monkeypatch.setenv("PICO_RUNNER_URL", "http://runner")
    assert "pico_web_search" not in await _chat(entry=entry)
    assert "pico_web_search" not in (await _frames(await _chat(entry=entry, stream=True)))[-1]
    if entry != "sidebar.propose":
        assert not reads


@pytest.mark.parametrize("status", ["failed", "exception", "cancelled"])
async def test_no_receipt_on_error_or_cancel(reads, monkeypatch, status):
    async def run(*, emit, **kwargs):
        await emit("search.sources", _sources("web_fetch", "https://example.org/"))
        if status == "exception":
            raise RuntimeError("upstream failed")
        return RunResult(status=status, final_text="", error="upstream failed")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    frames = await _frames(await _chat(stream=True))
    assert any("pico_error" in frame for frame in frames) == (status != "cancelled")
    assert "pico_web_search" not in frames[-1]
    reply = await _chat()
    assert reply.status_code == (409 if status == "cancelled" else 502)
    assert "pico_web_search" not in json.loads(reply.body)
    assert not reads


@pytest.mark.parametrize("extra", [{}, {"web_search": True}])
async def test_json_only_direct_and_replay_ignore_retired_flag(reads, monkeypatch, extra):
    calls = []
    prompt = '{"output":"json_only_no_files","asked":"填表"}'

    async def direct(text, **kwargs):
        calls.append(text)
        yield '{"summary":"完成"}'

    search = AsyncMock(return_value=_sources("web_search", message="未命中"))
    monkeypatch.setattr(web_tools, "web_search_handler", search)
    monkeypatch.setattr(provider, "stream_chat", direct)
    first = await _chat(prompt=prompt, **extra)
    again = await _chat(prompt=prompt, **extra)
    search.assert_not_awaited()
    assert calls == [prompt] and not reads
    assert "pico_web_search" not in first
    assert again.headers["X-Pico-Replay"] == "1" and json.loads(again.body) == first


async def test_disconnect_after_fetch_cancels_without_receipt(reads, monkeypatch):
    stopped = asyncio.Event()

    async def run(*, emit, **kwargs):
        await emit("search.sources", _sources("web_fetch", "https://example.org/"))
        await emit("message.stream", {"text": "首段"})
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    it = (await _chat(stream=True)).body_iterator
    assert b'"role": "assistant"' in await anext(it)
    first = await anext(it)
    assert "首段" in first.decode() and b"pico_web_search" not in first
    await asyncio.wait_for(it.aclose(), 5)
    assert stopped.is_set() and not reads
