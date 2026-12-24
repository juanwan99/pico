"""#1749: only this sidebar Pi run's web events reach the completion."""

from __future__ import annotations

import asyncio
import json
import socket
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from app import channel_rates, db, openai_compat
from app.auth import issue_test_token
from app.settings import get_settings
from fastapi.responses import JSONResponse
from pico_orchestrator import pi_runtime, provider, runtime, web_tools
from pico_orchestrator.gateway import ToolError
from pico_orchestrator.run_types import RunResult
from pico_orchestrator.tools_builtin import build_default_gateway
from pico_orchestrator.true_pi.client import RpcEvent
from pico_orchestrator.true_pi.events import EventMapState, map_event
from pico_orchestrator.true_pi.tool_server import ToolServer
from sqlalchemy import event, select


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


async def _data_chunks(response):
    async for chunk in response.body_iterator:
        if not chunk.startswith(b":"):
            yield chunk


async def _frames(response):
    raw = [chunk async for chunk in _data_chunks(response)]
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


_LONG_PREFIX = "https://example.org/".ljust(400, "x")
_LONG_A = (_LONG_PREFIX + "a").ljust(500, "y")
_LONG_B = (_LONG_PREFIX + "b").ljust(500, "y")


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize(
    "urls,expected",
    [
        pytest.param([_LONG_A, _LONG_B, _LONG_A], [_LONG_A, _LONG_B], id="distinct-at-401"),
        pytest.param([_LONG_A], [_LONG_A], id="single-500"),
        pytest.param(["https://example.org/a"], ["https://example.org/a"], id="short"),
    ],
)
async def test_receipt_preserves_source_urls(reads, monkeypatch, stream, urls, expected):
    async def run(*, emit, **kwargs):
        await emit("search.sources", _sources("web_search", *urls))
        return RunResult(status="succeeded", final_text="正文")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    reply = await _chat(stream=stream)
    hits = ((await _frames(reply))[-1] if stream else reply)["pico_web_search"]
    assert hits["retrieved"] is True and hits["honest_miss"] is False
    assert [source["url"] for source in hits["sources"]] == expected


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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mutations", [[], [{"affordanceId": "shell.nav", "params": {}}]])
@pytest.mark.parametrize("batch", [False, True])
async def test_proposal_call_sits_beside_mutations(reads, monkeypatch, stream, mutations, batch):
    call = {"tool": "propose_page_mutation", "actions": [{"idempotency_key": "k1"}]}

    async def run(**kwargs):
        return RunResult(
            status="succeeded",
            final_text="正文",
            page_mutations=mutations,
            proposal_call=call if batch else None,
        )

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    reply = await _chat(stream=stream, metadata={"affordances": [{"id": "shell.nav"}]})
    if stream:
        frames = await _frames(reply)
        assert all("pico_proposal_call" not in frame for frame in frames[:-1])
        reply = frames[-1]
    assert reply["pico_mutations"] == mutations
    assert ("pico_proposal_call" in reply) is batch
    assert reply.get("pico_proposal_call") == (call if batch else None)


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
    it = _data_chunks(response)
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
    response = await _chat(stream=True)
    it = _data_chunks(response)
    assert b'"role": "assistant"' in await anext(it)
    first = await anext(it)
    assert "首段" in first.decode() and b"pico_web_search" not in first
    await asyncio.wait_for(response.body_iterator.aclose(), 5)
    assert stopped.is_set() and not reads


@pytest.fixture(
    params=[
        pytest.param((httpx.Response(404), "页面返回 HTTP 404，无法读取正文。"), id="404"),
        pytest.param((httpx.ReadTimeout("timeout"), "页面读取超时"), id="timeout"),
        pytest.param(
            (
                httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"),
                "拒绝读取非文本页面",
            ),
            id="pdf",
        ),
        pytest.param((None, "无法解析主机名：example.org"), id="dns"),
        pytest.param(
            (
                httpx.Response(302, headers={"location": "http://127.0.0.1/"}),
                "拒绝访问内网或链路本地地址",
            ),
            id="redirect",
        ),
    ]
)
def failed_page(request, monkeypatch):
    response, message = request.param
    dns = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))])
    if response is None:
        dns.side_effect = socket.gaierror()
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    fetch = AsyncMock(return_value=response)
    if isinstance(response, httpx.ReadTimeout):
        fetch.side_effect = response
    monkeypatch.setattr(web_tools, "_fetch_once", fetch)
    return {"url": "https://example.org/page"}, message, fetch


def _tool_turn(monkeypatch, hosted, tool, args, answer):
    async def true_pi(*, principal, run_id, emit, **kwargs):
        server = ToolServer(principal=principal, gateway=build_default_gateway(), run_id=run_id)
        base = await server.start()
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(
                    f"{base}/v1/tool",
                    headers={"Authorization": f"Bearer {server.token}"},
                    json={"tool": tool, "arguments": args},
                )
        finally:
            await server.stop()
        body = response.json()
        result = body["result"] if body["ok"] else body
        await map_event(
            RpcEvent({"type": "tool_execution_end", "toolName": tool, "result": result}),
            emit=emit,
            state=EventMapState(),
        )
        return RunResult(status="succeeded", final_text=answer)

    if hosted:
        monkeypatch.setenv("PICO_HOSTED_LOOP", "1")
        # Restore the runtime when the request hook replaces it with its sidebar wrapper.
        monkeypatch.setattr(
            runtime, "run_agent_runtime", AsyncMock(wraps=runtime.run_agent_runtime)
        )
        cfg = provider.ProviderConfig("deepseek", "test", "", "gpt-test")
        monkeypatch.setattr(pi_runtime, "resolve_provider", lambda: cfg)
        monkeypatch.setattr(pi_runtime, "_llm_client", lambda _: None)
        fn = SimpleNamespace(name=tool, arguments=json.dumps(args))
        call = SimpleNamespace(id="call-1", function=fn)
        messages = [
            SimpleNamespace(content="", tool_calls=[call]),
            SimpleNamespace(content=answer, tool_calls=[]),
        ]
        answers = [SimpleNamespace(choices=[SimpleNamespace(message=m)]) for m in messages]
        monkeypatch.setattr(pi_runtime, "call_once", AsyncMock(side_effect=answers))
    else:
        monkeypatch.setattr(runtime, "run_agent_runtime", true_pi)


async def _assert_failure_events(tool, message, hosted, stream):
    async with db.session_factory()() as session:
        rows = (await session.scalars(select(db.EventRow).order_by(db.EventRow.seq))).all()
    (result,) = [row for row in rows if row.type == "tool.result"]
    assert result.payload["tool"] == tool
    if stream:
        (checkpoint,) = [row.payload for row in rows if row.type == "run.checkpoint"]
        assert checkpoint["tool"] == tool
        assert checkpoint["summary"] == ""
    assert result.payload["ok"] is False
    error = json.loads(result.payload["result"])
    assert error["error"] == message
    (source,) = [row for row in rows if row.type == "search.sources"]
    assert source.seq > result.seq
    if hosted:
        assert source.payload["call_id"] == result.payload["call_id"] == "call-1"
    for key, value in _sources(tool, message=message).items():
        assert source.payload[key] == value
    return error["code"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("hosted", [False, True])
async def test_fetch_failure_receipt(reads, monkeypatch, failed_page, hosted, stream):
    args, message, fetch = failed_page
    _tool_turn(monkeypatch, hosted, "web_fetch", args, "未读到页面")
    reply = await _chat(stream=stream, prompt=args["url"])
    frames = await _frames(reply) if stream else []
    hits = (frames[-1] if stream else reply)["pico_web_search"]
    assert hits["retrieved"] is False and hits["honest_miss"] is True
    assert hits["sources"] == []
    assert hits["message"] == message
    assert len(reads) == 1
    assert fetch.await_count == (0 if fetch.return_value is None else 1)
    if stream:
        content = "".join(frame["choices"][0]["delta"].get("content", "") for frame in frames)
        assert "读页未完成" in content
        assert "已读页" not in content
    await _assert_failure_events("web_fetch", message, hosted, stream)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize(
    "tool,args",
    [("web_search", {"query": "校历"}), ("web_fetch", {"url": "https://example.org/page"})],
)
async def test_unpriced_search_receipt(reads, monkeypatch, hosted, stream, tool, args):
    card = channel_rates.load_rate_card()
    priced = tuple(row for row in card.channels if row.kind != "search")
    monkeypatch.setattr(channel_rates, "_CARD", replace(card, channels=priced))
    _tool_turn(monkeypatch, hosted, tool, args, "没有查到")
    reply = await _chat(stream=stream)
    hits = ((await _frames(reply))[-1] if stream else reply)["pico_web_search"]
    message = "这一档暂时用不了，请告诉学校管理员。"
    assert hits["retrieved"] is False and hits["honest_miss"] is True
    assert hits["sources"] == [] and hits["message"] == message
    code = await _assert_failure_events(tool, message, hosted, stream)
    assert code == "channel.unpriced"


@pytest.mark.parametrize("stream", [False, True])
async def test_hosted_empty_after_fetch_failure(reads, monkeypatch, failed_page, stream):
    args, message, _ = failed_page
    _tool_turn(monkeypatch, True, "web_fetch", args, "")
    reply = await _chat(stream=stream, prompt=args["url"])
    if stream:
        frames = await _frames(reply)
        assert [f["pico_error"]["code"] for f in frames if "pico_error" in f] == ["empty_output"]
        assert "pico_web_search" not in frames[-1]
    else:
        assert isinstance(reply, JSONResponse), reply
        assert reply.status_code == 502
        assert json.loads(reply.body)["error"]["code"] == "empty_output"
    assert not reads
    await _assert_failure_events("web_fetch", message, True, stream)


async def test_hosted_kb_failure_is_not_web(reads, monkeypatch):
    _tool_turn(monkeypatch, True, "kb_search", {"query": ""}, "没有查到")
    assert "pico_web_search" not in await _chat()
    await _assert_failure_events("kb_search", "query must be a non-empty string", True, False)


@pytest.mark.parametrize("entry", ["workbench.chat", "sidebar.lesson-chat"])
async def test_fetch_still_raises_outside_sidebar(reads, monkeypatch, failed_page, entry):
    args, message, _ = failed_page

    async def run(*, principal, **kwargs):
        with pytest.raises(ToolError) as exc:
            await web_tools.web_fetch_handler(principal, args)
        assert exc.value.message == message
        return RunResult(status="succeeded", final_text="未读到页面")

    monkeypatch.setattr(runtime, "run_agent_runtime", run)
    if entry == "sidebar.lesson-chat":
        monkeypatch.setenv("PICO_RUNNER_URL", "http://runner")
    assert "pico_web_search" not in await _chat(entry=entry)
    assert "pico_web_search" not in (await _frames(await _chat(entry=entry, stream=True)))[-1]
    assert not reads


@pytest.mark.parametrize("hosted", [False, True])
async def test_unsourced_fetch_receipt(reads, monkeypatch, hosted):
    dns = Mock()
    fetch = AsyncMock()
    monkeypatch.setattr(web_tools, "_fetch_once", fetch)
    monkeypatch.setattr("pico_orchestrator.web_guard._resolve_ips", dns)
    _tool_turn(monkeypatch, hosted, "web_fetch", {"url": "https://example.org/page"}, "先去搜索")
    reply = await _chat()
    assert reply["choices"][0]["message"]["content"] == "先去搜索"
    message = "该网址不是老师提供的，也不在搜索结果或已读网页中，未打开。可先搜索，或请老师提供网址。"
    assert await _assert_failure_events("web_fetch", message, hosted, False) == "web.no_source"
    dns.assert_not_called()
    fetch.assert_not_awaited()
