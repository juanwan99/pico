"""pico#1271 · the one door to the relay: request counts per teacher message.

Four cases the card names — in order, concurrent, 503, model switch — on both
roads out: the direct path (``provider.stream_chat``: sidebar chat, steward)
and the Pi run proxy (``ws_proxy_router``). Each asserts how many upstream
requests one message may cost.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from types import SimpleNamespace

import httpx
import pytest
from pico_orchestrator import brain_ha, upstream
from pico_orchestrator.provider import stream_chat

# --- serial retries ----------------------------------------------------------


@pytest.mark.asyncio
async def test_failure_replaced_at_once_bad_request_stops_budget_caps() -> None:
    started: list[int] = []

    async def flaky(k: int) -> str:
        started.append(k)
        if k == 0:
            raise RuntimeError("upstream 502")
        return "ok"

    t0 = asyncio.get_running_loop().time()
    out = await upstream.race(
        flaky, upstream.Call("t"), relaunch=lambda _e: True
    )
    assert out == ("ok", 1) and asyncio.get_running_loop().time() - t0 < 1

    async def bad(_k: int) -> str:
        raise ValueError("400 bad request")

    with pytest.raises(ValueError):
        await upstream.race(
            bad, upstream.Call("t"), relaunch=lambda _e: False
        )

    tries: list[int] = []

    async def down(k: int) -> str:
        tries.append(k)
        raise RuntimeError(f"down {k}")

    with pytest.raises(RuntimeError, match="down 2"):
        await upstream.race(
            down, upstream.Call("t"), relaunch=lambda _e: True
        )
    assert tries == [0, 1, 2]  # CALL_BUDGET, however willing relaunch is


def test_run_spare_pool_is_shared_by_every_call_of_the_run() -> None:
    sent = 0
    for _ in range(5):
        call = upstream.Call("pi_step", run_id="run-1")
        while call.allow():
            sent += 1
    # 5 firsts + the run's 6 spares, not 5 × 3.
    assert sent == 5 + upstream.RUN_SPARE
    assert upstream.stats()["calls"]["pi_step"]["budget_spent"] >= 1


# --- direct path ----------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch, fallbacks: str = "gemini-3.8-flash") -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "gemini-3.8-pro")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://127.0.0.1:3000/v1")
    monkeypatch.setenv("PICO_MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", fallbacks)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    # sol stands in for any Responses-wire model here; the AIProxy rule (#1344) has its own tests.
    monkeypatch.setenv("PICO_LONG_SESSION_MODELS", "")


class _Chunks:
    def __init__(self, text: str, wait: float = 0.0) -> None:
        self._items = [text]
        self._wait = wait

    def __aiter__(self) -> _Chunks:
        return self

    async def __anext__(self):
        if self._wait:
            await asyncio.sleep(self._wait)
            self._wait = 0.0
        if self._items:
            choice = SimpleNamespace(
                delta=SimpleNamespace(content=self._items.pop(0)), finish_reason="stop"
            )
            return SimpleNamespace(usage=None, choices=[choice])
        raise StopAsyncIteration


class _Events(_Chunks):
    """Responses API stream: text arrives as output_text.delta events."""

    async def __anext__(self):
        if self._items:
            return SimpleNamespace(type="response.output_text.delta", delta=self._items.pop(0))
        raise StopAsyncIteration


class _Status(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(f"Error code: {status} - {text}")
        self.status_code = status


def _relay(monkeypatch: pytest.MonkeyPatch, answer) -> list[str]:
    """Fake New API: ``answer(model, n)`` returns a stream or raises. Returns the request log."""
    calls: list[str] = []

    class _Completions:
        async def create(self, **kwargs):
            calls.append(kwargs["model"])
            return answer(kwargs["model"], len(calls))

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_kw: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
    )
    return calls


async def _ask(text: str = "hi") -> list[str]:
    return [p async for p in stream_chat(text, model="pico-fast", thinking=False)]


@pytest.mark.asyncio
async def test_direct_in_order_one_request_per_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    calls = _relay(monkeypatch, lambda _m, _n: _Chunks("好"))
    for _ in range(5):
        assert await _ask() == ["好"]
    assert len(calls) == 5
    assert upstream.stats()["calls"]["direct"] == {"sent": 5}


@pytest.mark.asyncio
async def test_direct_concurrent_messages_wait_for_a_key_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("PICO_UPSTREAM_KEY_MAX", "2")
    calls = _relay(monkeypatch, lambda _m, _n: _Chunks("好", wait=0.05))
    outs = await asyncio.gather(*(_ask() for _ in range(6)))
    assert outs == [["好"]] * 6
    assert len(calls) == 6  # one request per message
    assert max(upstream.stats()["peak"].values()) == 2


@pytest.mark.asyncio
async def test_direct_503_costs_three_requests_then_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)

    def overloaded(_m, _n):
        raise _Status(503, "system cpu overloaded")

    calls = _relay(monkeypatch, overloaded)
    with pytest.raises(RuntimeError):
        await _ask()
    assert len(calls) == upstream.CALL_BUDGET == 3


@pytest.mark.asyncio
async def test_direct_dead_key_switches_model_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare relay 403 (no 'suspended' words, #1263) still means: next model, and skip this one."""
    _env(monkeypatch)

    def answer(model, _n):
        if model == "gemini-3.8-pro":
            raise _Status(403, "{}")
        return _Chunks("备用")

    calls = _relay(monkeypatch, answer)
    assert await _ask() == ["备用"]
    assert calls == ["gemini-3.8-pro", "gemini-3.8-flash"]
    assert brain_ha.is_down("gemini-3.8-pro")
    assert await _ask() == ["备用"]
    assert calls[2:] == ["gemini-3.8-flash"]  # the dead one is not tried again


# --- Pi run proxy ---------------------------------------------------------------


def _upstream(monkeypatch: pytest.MonkeyPatch, handler) -> list[bytes]:
    from app import ws_proxy_router as mod

    hits: list[bytes] = []

    async def wrapped(request: httpx.Request) -> httpx.Response:
        hits.append(request.content)
        return await handler(request, len(hits))

    real = httpx.AsyncClient
    monkeypatch.setattr(
        mod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(wrapped), **kw)
    )
    return hits


async def _proxy_step(run_id: str, body: bytes = b'{"model":"m"}'):
    from app import ws_proxy_router as mod

    resp = await mod._stream(
        "POST",
        "http://relay/v1/chat/completions",
        {},
        body,
        call=upstream.Call("pi_step", run_id=run_id),
        key="sk-box",
        run_id=run_id,
        bill_run=run_id,
    )
    if hasattr(resp, "body_iterator"):
        return resp.status_code, b"".join([c async for c in resp.body_iterator])
    return resp.status_code, resp.body


@pytest.mark.asyncio
async def test_proxy_in_order_and_slow_first_token(monkeypatch: pytest.MonkeyPatch) -> None:
    class EventStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: tok\n\n"
            assert upstream.run_state("run-a").llm_started_at is not None

    async def handler(_req, n):
        assert upstream.run_state("run-a").llm_started_at is not None
        if n == 2:
            await asyncio.sleep(0.05)
        return httpx.Response(
            200, stream=EventStream(), headers={"content-type": "text/event-stream"}
        )

    hits = _upstream(monkeypatch, handler)
    assert await _proxy_step("run-a") == (200, b"data: tok\n\n")
    assert len(hits) == 1
    stream = b'{"model":"m","stream":true}'
    assert await _proxy_step("run-a", stream) == (200, b"data: tok\n\n")
    assert len(hits) == 2  # the slow step still sends one request
    assert upstream.run_state("run-a").llm_started_at is None


@pytest.mark.asyncio
async def test_proxy_concurrent_steps_share_the_key_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICO_UPSTREAM_KEY_MAX", "3")

    async def handler(_req, _n):
        await asyncio.sleep(0.05)
        return httpx.Response(200, content=b"ok")

    hits = _upstream(monkeypatch, handler)
    outs = await asyncio.gather(*(_proxy_step(f"run-{i}") for i in range(8)))
    assert outs == [(200, b"ok")] * 8 and len(hits) == 8
    assert max(upstream.stats()["peak"].values()) == 3


@pytest.mark.asyncio
async def test_pi_waiting_for_a_key_slot_does_not_stall(monkeypatch: pytest.MonkeyPatch) -> None:
    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi import runtime
    from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent

    monkeypatch.setenv(upstream.KEY_MAX_ENV, "1")
    stall_s = 0.2
    first_sent = asyncio.Event()
    release_slot = asyncio.Event()

    async def relay(_request, n):
        if n == 1:
            first_sent.set()
            await release_slot.wait()
        return httpx.Response(200, text="ready")

    hits = _upstream(monkeypatch, relay)

    async def emit(_kind, _payload):
        pass

    async def not_cancelled():
        return False

    async def turn(group, run_id, prompted):
        class PiTransport(FakeTransport):
            async def send(self, command):
                if command["type"] == "prompt":
                    group.create_task(model_call())
                    prompted.set()
                await super().send(command)

        async def model_call():
            status, body = await _proxy_step(run_id)
            assert status == 200
            message = {"role": "assistant", "content": [{"type": "text", "text": body.decode()}]}
            for kind in ("message_end", "turn_end"):
                await transport._event_q.put(RpcEvent({"type": kind, "message": message}))
            await transport._event_q.put(RpcEvent({"type": "agent_end", "messages": [message]}))

        transport = PiTransport(scripted=[{"type": "agent_start"}, {"type": "turn_start"}])
        return await runtime._run_true_pi_once(
            prompt="hello",
            principal=SimpleNamespace(school_id="s", membership_id=run_id),
            emit=emit,
            is_cancelled=not_cancelled,
            caps=RunCaps(max_seconds=5),
            transport=transport,
            run_id=run_id,
            stall_switch_s=stall_s,
        )

    async with asyncio.TaskGroup() as group:
        group.create_task(_proxy_step("slot-holder"))
        await asyncio.wait_for(first_sent.wait(), timeout=2)
        prompted = [asyncio.Event() for _ in range(2)]
        tasks = [
            group.create_task(turn(group, f"queued-{i}", event))
            for i, event in enumerate(prompted)
        ]
        for event in prompted:
            await asyncio.wait_for(event.wait(), timeout=2)
        await asyncio.sleep(stall_s * 2)
        sent_while_queued = len(hits)
        release_slot.set()

    assert sent_while_queued == 1
    assert len(hits) == 3
    for task in tasks:
        result = task.result()
        assert result.status == "succeeded", result.error


@pytest.mark.parametrize("raw", [
    "502 status code (no body)",
    "OpenAI API error (502): 502 status code (no body)",
])
def test_proxy_unreachable_tells_the_teacher_ai_is_offline(raw: str) -> None:
    """Pi's SDK drops the proxy body on both Chat Completions and Responses."""
    from pico_orchestrator.user_errors import user_message_for_error

    assert user_message_for_error(raw, code="true_pi.assistant_error") == (
        "AI 暂时连不上，请过一会儿再发一次。不是你的问题写错。"
    )


def test_web_fetch_502_keeps_the_generic_retry_message() -> None:
    from pico_orchestrator.user_errors import user_message_for_error

    raw = "页面返回 HTTP 502，无法读取正文。"
    assert user_message_for_error(raw, code="web.fetch_failed") == (
        "这次没完成，请再发一次。不是你的问题写错。"
    )


@pytest.mark.asyncio
async def test_proxy_503_three_per_step_and_the_run_pool_runs_dry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(_req, _n):
        return httpx.Response(503, content=b'{"error":{"message":"overloaded"}}')

    hits = _upstream(monkeypatch, handler)
    assert (await _proxy_step("run-503"))[0] == 503
    assert len(hits) == 3
    for _ in range(4):  # Pi resumes / next steps of the same run
        assert (await _proxy_step("run-503"))[0] == 503
    assert len(hits) == 5 + upstream.RUN_SPARE  # 11, not 15 — and Pi itself no longer retries 8×


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "retry_after", "recovers_at", "resume_max", "expected_waits"),
    [
        (500, None, 120, 3, [20, 60, 120]),
        (None, None, 120, 3, [20, 60, 120]),
        (429, "0", 20, 3, [20]),
        (429, "240", 120, 3, [240]),
        (429, "900", 600, 10, [300]),
        (500, None, 260, 3, [20, 60, 120]),
        ("busy", None, 20, 3, [20]),
        ("cut", None, 20, 3, [20]),
    ],
)
async def test_pi_resumes_after_relay_outage_with_an_empty_spare_pool(
    monkeypatch, status, retry_after, recovers_at, resume_max, expected_waits
) -> None:
    import hashlib

    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi import runner, runtime
    from pico_orchestrator.true_pi.client import FakeTransport, RpcEvent

    run_id = "long-pi"
    files = {}
    delivered = {}
    events = []
    relay_times = []
    elapsed = 0.0
    # Leave the real run-start and cancellation waits alone. Advance the relay's
    # outage clock by whatever delay the run asks for between prompts.
    real_wait = asyncio.wait

    async def wait(tasks, *, timeout=None, **kwargs):
        nonlocal elapsed
        if timeout is not None and timeout > runtime._QUEUE_CANCEL_POLL:
            elapsed += timeout
            return await real_wait(tasks, timeout=0)
        return await real_wait(tasks, timeout=timeout, **kwargs)

    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"data: first chunk\n\n"
            raise httpx.RemoteProtocolError("stream interrupted")

    async def relay(request, n):
        if n <= 9:
            # Three earlier steps recovered on their final in-call retry.
            return httpx.Response(500 if n % 3 else 200)
        relay_times.append(elapsed)
        if elapsed >= recovers_at:
            return httpx.Response(200, text="报告已补齐。")
        if status is None:
            raise httpx.ReadTimeout("no response", request=request)
        if status == "cut":
            return httpx.Response(200, stream=InterruptedStream())
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        message = "Database error" if status == 500 else "rate limit"
        return httpx.Response(status, json={"error": {"message": message}}, headers=headers)

    class WorkspaceTransport(FakeTransport):
        runner = SimpleNamespace(key="ws-key")

        async def send(self, command):
            if command["type"] == "prompt":
                assert not self._closed
                for kind in ("agent_start", "turn_start"):
                    await self._event_q.put(RpcEvent({"type": kind}))
                if not self.sent:
                    for _ in range(3):
                        assert (await _proxy_step(run_id))[0] == 200
                    files["outputs/report.md"] = b"# Report\n"
                    await self._event_q.put(
                        RpcEvent({"type": "tool_execution_start", "toolName": "bash"})
                    )
                if status == "cut" and elapsed < recovers_at:
                    with pytest.raises(httpx.RemoteProtocolError, match="stream interrupted"):
                        await _proxy_step(run_id)
                    code, body = 502, b"stream interrupted"
                else:
                    code, body = await _proxy_step(run_id)
                if status in {"busy", "cut"} and code != 200:
                    reason = "proxy.busy" if status == "busy" else "RemoteProtocolError"
                    assert upstream.run_state(run_id).relay_failure == upstream.RelayFailure(
                        None, reason, None
                    )
                msg = {"role": "assistant", "content": []}
                if code == 200:
                    assert files["outputs/report.md"] == b"# Report\n"
                    files["outputs/appendix.md"] = b"# Appendix\n"
                    msg["content"] = [{"type": "text", "text": body.decode()}]
                else:
                    msg.update(stopReason="error", errorMessage=f"{code} {body.decode()}")
                await self._event_q.put(RpcEvent({"type": "message_end", "message": msg}))
                await self._event_q.put(RpcEvent({"type": "agent_end", "messages": [msg]}))
                # Pi 0.84.4 always closes a prompt with agent_settled (pico#1602).
                await self._event_q.put(RpcEvent({"type": "agent_settled"}))
            await super().send(command)

    async def list_outputs(_key):
        return {path: {"sha256": hashlib.sha256(body).hexdigest()} for path, body in files.items()}

    async def fetch_output(_key, path):
        assert transport._closed
        return files[path]

    async def write(_principal, *, title, content, kind):
        delivered[title] = content
        return {"artifact_id": title, "title": title, "kind": kind}

    async def list_run_titles(_principal, *, run_id, exclude_kinds: Collection[str] = ()):
        return {title: title for title in delivered}

    async def emit(kind, payload):
        events.append((kind, payload))

    async def not_cancelled():
        return False

    hits = _upstream(monkeypatch, relay)
    if status == "busy":
        acquire = upstream.acquire

        async def busy_acquire(key, purpose):
            if len(hits) >= 9 and elapsed < recovers_at:
                relay_times.append(elapsed)
                raise upstream.UpstreamBusy("all slots busy")
            return await acquire(key, purpose)

        monkeypatch.setattr(upstream, "acquire", busy_acquire)
    monkeypatch.setattr(asyncio, "wait", wait)
    monkeypatch.setattr(runner, "list_outputs", list_outputs)
    monkeypatch.setattr(runner, "fetch_output", fetch_output)
    monkeypatch.setenv("PICO_RUN_RESUME_MAX", str(resume_max))
    transport = WorkspaceTransport(bash_outputs=[
        '{"files": [], "names": ["report.md", "appendix.md"]}'
    ])
    result = await runtime.run_true_pi_agent(
        prompt="做一份长报告",
        principal=SimpleNamespace(school_id="s", membership_id="m", scopes=["ai:run"]),
        emit=emit,
        is_cancelled=not_cancelled,
        caps=RunCaps(min_artifacts=1, max_seconds=600),
        transport=transport,
        run_id=run_id,
        artifact_store=SimpleNamespace(write=write, list_run_titles=list_run_titles),
    )

    resumes = [p for k, p in events if k == "run.resume"]
    waits = [p["wait_seconds"] for p in resumes]
    assert waits == expected_waits
    assert relay_times == [0, *(sum(waits[:i]) for i in range(1, len(waits) + 1))]
    assert len(hits) == 9 + 1 + len(expected_waits) - (status == "busy")
    assert upstream.run_state(run_id).spare == 0
    assert sum(c["type"] == "prompt" for c in transport.sent) == 1 + len(expected_waits)
    assert delivered["report.md"] == b"# Report\n"
    if elapsed >= recovers_at:
        assert result.status == "succeeded", result.error
        assert delivered == {"report.md": b"# Report\n", "appendix.md": b"# Appendix\n"}
        assert not any(k == "run.error" for k, _ in events)
    else:
        assert result.status == "failed"
        assert delivered == {"report.md": b"# Report\n"}
    assert all(f"{int(p['wait_seconds'])} 秒后接着做" in p["text"] for p in resumes)


@pytest.mark.asyncio
async def test_proxy_relay_403_is_noted_and_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(_req, n):
        return httpx.Response(403 if n == 1 else 200, content=b"")  # no error text

    hits = _upstream(monkeypatch, handler)
    assert (await _proxy_step("run-403"))[0] == 403
    assert len(hits) == 1
    relay = upstream.upstream_error("run-403")
    assert relay.startswith("upstream 403")
    # Brain fail-over reads the note: next model. Our own proxy 403 has no note.
    failed = SimpleNamespace(
        status="failed", error="OpenAI API error (403): 403 status code (no body)", code=""
    )
    assert brain_ha.should_failover(failed, relay=relay)
    assert not brain_ha.should_failover(failed, relay=upstream.upstream_error("run-other"))
    assert not brain_ha.is_model_dead('{"ok": false, "code": "proxy.no_run"}')
    assert (await _proxy_step("run-403"))[0] == 200
    assert upstream.upstream_error("run-403") == ""


# --- review #1283: pauses and every road through the door ----------------------


@pytest.mark.asyncio
async def test_retry_pauses_two_then_six_seconds_and_honours_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(upstream, "RETRY_BACKOFF_S", (2.0, 6.0))
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(s: float, *a):
        slept.append(s)
        await real_sleep(0)

    monkeypatch.setattr(upstream.asyncio, "sleep", fake_sleep)

    async def busy(k: int) -> str:
        raise _Status(503, "busy")

    with pytest.raises(_Status):
        await upstream.race(busy, upstream.Call("t"), relaunch=lambda _e: True)
    assert slept == [2.0, 6.0]  # three requests, two pauses; none after the last

    slept.clear()
    told = httpx.Response(429, headers={"Retry-After": "3"})

    async def limited(k: int) -> str:
        if k == 0:
            err = _Status(429, "slow down")
            err.response = told
            raise err
        return "ok"

    assert await upstream.race(
        limited, upstream.Call("t"), relaunch=upstream.worth_retry
    ) == ("ok", 1)
    assert slept == [3.0]
    assert upstream.retry_after(_Status(503, "x")) is None
    assert not upstream.worth_retry(_Status(400, "bad request"))
    assert upstream.worth_retry(httpx.ConnectError("refused"))


@pytest.mark.asyncio
async def test_direct_busy_relay_tells_the_teacher_in_plain_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pico_orchestrator.upstream import BUSY_TEXT
    from pico_orchestrator.user_errors import user_message_for_error

    _env(monkeypatch)

    def overloaded(_m, _n):
        raise _Status(503, "system cpu overloaded")

    _relay(monkeypatch, overloaded)
    with pytest.raises(RuntimeError) as caught:
        await _ask()
    assert str(caught.value) == BUSY_TEXT == "Pico 这会儿忙，请稍后再试。"
    assert user_message_for_error("OpenAI API error (503): overloaded").startswith(BUSY_TEXT)


def _exam_relay(monkeypatch: pytest.MonkeyPatch, answer) -> list[str]:
    """Fake New API for non-streamed calls (exam pages, hosted Pi)."""
    from pico_orchestrator import provider

    provider._CLIENTS.clear()
    calls: list[str] = []

    class _Completions:
        async def create(self, **kwargs):
            calls.append(kwargs["model"])
            await asyncio.sleep(0.02)
            return answer(len(calls))

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_kw: SimpleNamespace(chat=SimpleNamespace(completions=_Completions())),
    )
    return calls


def _reply(text: str):
    return SimpleNamespace(
        usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


@pytest.mark.asyncio
async def test_exam_page_reads_go_through_the_door(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review #1283 ①: was 5 own tries × the door's 3 per page, 4 pages at once on top."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "exam-answer-extract"))
    import extract as ex

    _env(monkeypatch)
    monkeypatch.setenv("PICO_UPSTREAM_EXAM_KEY_MAX", "2")  # paper reads have their own slots (edu-core#4095)
    monkeypatch.delenv("PICO_EXAM_EXTRACT_ATTEMPTS", raising=False)
    calls = _exam_relay(monkeypatch, lambda _n: (_ for _ in ()).throw(_Status(503, "busy")))
    with pytest.raises(_Status):
        await ex.model_complete([{"role": "user", "content": "读题"}])
    assert len(calls) == upstream.CALL_BUDGET  # was 5 × 3 = 15

    one = '[{"number": 1, "type": "single_choice", "answer": "A", "score": 2}]'
    calls = _exam_relay(monkeypatch, lambda _n: _reply(one))
    pages = [{"page": i, "mime": "image/png", "data_b64": "iVBORw0KGgo="} for i in range(1, 7)]
    await ex.extract_pages(pages, concurrency=4, complete=ex.model_complete)
    assert len(calls) == 6
    assert upstream.stats()["peak"] == {upstream.key_id("sk-test"): 2}  # exam key cap, not 4


def _wire_relay(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Fake New API that 400s gpt/grok on chat/completions, as the live relay does."""
    from pico_orchestrator import provider

    provider._CLIENTS.clear()
    calls: list[tuple[str, str]] = []

    class _Completions:
        async def create(self, **kwargs):
            calls.append(("chat", kwargs["model"]))
            if provider.is_openai_responses_model(kwargs["model"]):
                raise _Status(400, "invalid_request")
            if kwargs.get("stream"):
                return _Chunks("好")
            return _reply("好")

    class _Responses:
        async def create(self, **kwargs):
            calls.append(("responses", kwargs["model"]))
            return _Events("好")

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_kw: SimpleNamespace(
            chat=SimpleNamespace(completions=_Completions()), responses=_Responses()
        ),
    )
    return calls


@pytest.mark.asyncio
async def test_every_road_picks_the_wire_by_the_model_it_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pico#1288: the exam road sent gpt-5.6-sol on chat/completions (Gemini brain) → 400.

    The chat backup was already right; pin both so a Gemini outage has a real backup.
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "exam-answer-extract"))
    import extract as ex
    from pico_orchestrator import provider

    _env(monkeypatch, fallbacks="gpt-5.6-sol")
    calls = _wire_relay(monkeypatch)
    real = provider.AsyncOpenAI

    def gemini_down(**kw):
        client = real(**kw)
        create = client.chat.completions.create

        async def chat(**kwargs):
            if kwargs["model"].startswith("gemini"):
                calls.append(("chat", kwargs["model"]))
                raise _Status(403, "channel suspended")
            return await create(**kwargs)

        client.chat.completions.create = chat
        return client

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", gemini_down)
    assert "".join([p async for p in provider.stream_chat("hi", model="pico-fast")]) == "好"
    assert calls == [("chat", "gemini-3.8-pro"), ("responses", "gpt-5.6-sol")]

    calls = _wire_relay(monkeypatch)
    monkeypatch.setattr(provider, "product_backend_model", lambda **_kw: "gpt-5.6-sol")
    assert await ex.model_complete([{"role": "user", "content": "读题"}]) == "好"
    assert calls == [("responses", "gpt-5.6-sol")]


def _gemini_fails(monkeypatch: pytest.MonkeyPatch, error) -> list[tuple[str, str]]:
    """Wire relay where every Gemini request raises ``error()``."""
    from pico_orchestrator import provider

    calls = _wire_relay(monkeypatch)
    real = provider.AsyncOpenAI

    def client(**kw):
        out = real(**kw)
        create = out.chat.completions.create

        async def chat(**kwargs):
            if kwargs["model"].startswith("gemini"):
                calls.append(("chat", kwargs["model"]))
                raise error()
            return await create(**kwargs)

        out.chat.completions.create = chat
        return out

    monkeypatch.setattr("pico_orchestrator.provider.AsyncOpenAI", client)
    return calls


def _extract():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "exam-answer-extract"))
    import extract

    return extract


@pytest.mark.asyncio
async def test_exam_falls_to_the_backup_brain_when_gemini_is_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead Gemini key / channel no longer stops every exam read until someone switches."""
    ex = _extract()
    _env(monkeypatch, fallbacks="gpt-5.6-sol")
    calls = _gemini_fails(monkeypatch, lambda: _Status(403, "channel suspended"))
    picked: dict = {}
    assert await ex.model_complete([{"role": "user", "content": "读题"}], model_out=picked) == "好"
    assert calls == [("chat", "gemini-3.8-pro"), ("responses", "gpt-5.6-sol")]
    assert picked == {"model": "gpt-5.6-sol"}  # billed as the model that answered

    # Marked down: the next page goes straight to the backup.
    calls.clear()
    assert await ex.model_complete([{"role": "user", "content": "读题"}]) == "好"
    assert calls == [("responses", "gpt-5.6-sol")]


@pytest.mark.asyncio
async def test_exam_busy_gemini_moves_to_deepseek(monkeypatch: pytest.MonkeyPatch) -> None:
    """edu-core#3509: a Vertex 429 that outlasts one retry goes to DeepSeek (own quota)
    instead of failing the page into a read without thinking. Not marked down: busy, not dead."""
    from pico_orchestrator import brain_ha

    ex = _extract()
    _env(monkeypatch, fallbacks="deepseek-flash,grok-4.6")
    calls = _gemini_fails(monkeypatch, lambda: _Status(429, "Resource exhausted. quota"))
    picked: dict = {}
    assert await ex.model_complete([{"role": "user", "content": "读题"}], thinking=True, model_out=picked) == "好"
    assert calls == [("chat", "gemini-3.8-pro")] * 2 + [("chat", "deepseek-flash")]
    assert picked == {"model": "deepseek-flash"}
    assert not brain_ha.is_down("gemini-3.8-pro")

    # No backup: the head keeps the whole budget, as before.
    _env(monkeypatch, fallbacks="")
    monkeypatch.setenv("PICO_BRAIN_FALLBACKS", "gemini-3.8-pro")
    calls = _gemini_fails(monkeypatch, lambda: _Status(429, "Resource exhausted. quota"))
    with pytest.raises(_Status):
        await ex.model_complete([{"role": "user", "content": "读题"}])
    assert calls == [("chat", "gemini-3.8-pro")] * upstream.CALL_BUDGET


@pytest.mark.asyncio
async def test_exam_deepseek_backup_gets_its_own_thinking_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hop re-builds the body for DeepSeek: thinking.type, never Gemini's extra_body.google."""
    from pico_orchestrator import provider

    ex = _extract()
    _env(monkeypatch, fallbacks="deepseek-flash")
    provider._CLIENTS.clear()
    bodies: list[dict] = []

    async def chat(**kwargs):
        bodies.append(kwargs)
        if kwargs["model"].startswith("gemini"):
            raise _Status(429, "Resource exhausted")
        return _reply("好")

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_kw: SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=chat))),
    )
    assert await ex.model_complete([{"role": "user", "content": "解题"}], thinking=True) == "好"
    ds = bodies[-1]
    assert ds["model"] == "deepseek-flash"
    assert ds["extra_body"] == {"thinking": {"type": "enabled"}}
    assert "google" in str(bodies[0]["extra_body"])


@pytest.mark.asyncio
async def test_exam_backup_shares_the_three_request_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from pico_orchestrator import provider

    ex = _extract()
    _env(monkeypatch, fallbacks="gpt-5.6-sol")
    provider._CLIENTS.clear()
    gemini = iter([_Status(503, "busy"), _Status(403, "suspended")])
    calls: list[str] = []

    async def chat(**kwargs):
        calls.append(kwargs["model"])
        raise next(gemini)

    async def responses(**kwargs):
        calls.append(kwargs["model"])
        raise _Status(503, "busy")

    monkeypatch.setattr(
        "pico_orchestrator.provider.AsyncOpenAI",
        lambda **_kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=chat)),
            responses=SimpleNamespace(create=responses),
        ),
    )
    with pytest.raises(_Status):
        await ex.model_complete([{"role": "user", "content": "读题"}])
    assert calls == ["gemini-3.8-pro", "gemini-3.8-pro", "gpt-5.6-sol"]  # 3, not 2 + 3


@pytest.mark.asyncio
async def test_hosted_rollback_steps_go_through_the_door(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review #1283 ⑤: PICO_HOSTED_LOOP=1 no longer builds its own retrying client."""
    from pico_orchestrator.provider import call_once, resolve_provider

    _env(monkeypatch)
    calls = _exam_relay(monkeypatch, lambda _n: (_ for _ in ()).throw(_Status(503, "busy")))
    cfg = resolve_provider()
    with pytest.raises(_Status):
        await call_once(cfg, "hosted", lambda: _client(cfg).chat.completions.create(model="m"))
    assert len(calls) == upstream.CALL_BUDGET
    assert upstream.stats()["calls"]["hosted"]["sent"] == 3


def _client(cfg):
    from pico_orchestrator.provider import _llm_client

    return _llm_client(cfg)


@pytest.mark.asyncio
async def test_llm_pass_races_unless_the_run_proxy_already_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review #1283 ④: Pi without a box comes here directly and gets the door's retry;
    the box's steps arrive already raced (``x-pico-door``) and are sent once."""
    from app import llm_pass_router as lp
    from starlette.requests import Request

    async def handler(_req, n):
        run_id = "run-np" if n <= upstream.CALL_BUDGET else "run-box"
        assert upstream.run_state(run_id).llm_started_at is not None
        return httpx.Response(503, content=b'{"error":{"message":"overloaded"}}')

    hits = _upstream(monkeypatch, handler)
    monkeypatch.setattr(lp, "_loopback", lambda _r: True)

    def request(extra: list[tuple[bytes, bytes]]) -> Request:
        body = b'{"model":"m","stream":true}'
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/internal/llm-pass/r/v1/chat/completions",
                "headers": [(b"authorization", b"Bearer sk-box"), *extra],
                "query_string": b"",
            },
            receive,
        )

    assert (await lp.llm_pass("run-np", "chat/completions", request([]))).status_code == 503
    assert len(hits) == 3
    assert upstream.upstream_error("run-np").startswith("upstream 503")
    assert upstream.run_state("run-np").llm_started_at is None
    raced = request([(b"x-pico-door", b"raced")])
    assert (await lp.llm_pass("run-box", "chat/completions", raced)).status_code == 503
    assert len(hits) == 4  # once: the run proxy in front holds the retry
    assert upstream.run_state("run-box").llm_started_at is None


@pytest.mark.asyncio
async def test_llm_request_ledger_keeps_wall_mono_and_outcomes() -> None:
    upstream.reset()
    try:
        first = upstream.start_llm_request("run-ledger")
        assert first is not None
        upstream.finish_llm_request(first, "http", status=429)
        second = upstream.start_llm_request("run-ledger")
        assert second is not None
        upstream.finish_llm_request(second, "ok", status=200, first_mono=1.5)
        third = upstream.start_llm_request("run-ledger")
        assert third is not None
        upstream.finish_llm_request(third, "cancelled")
        rows = upstream.llm_requests("run-ledger")
        assert [(r["outcome"], r["status"]) for r in rows] == [
            ("http", 429), ("ok", 200), ("cancelled", None),
        ]
        assert all(isinstance(r["at"], float) and isinstance(r["mono"], float) for r in rows)
        assert rows[1]["first_mono"] == 1.5
        assert all(r["done_mono"] is not None for r in rows)
        assert upstream.llm_requests("other-run") == []
        upstream.reset()
        assert upstream.llm_requests("run-ledger") == []
    finally:
        upstream.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 504])
@pytest.mark.parametrize("hop", ["pi_step", "pi_pass"])
async def test_stop_snapshot_closes_proxy_dispatch(monkeypatch, status, hop):
    from app import ws_proxy_router as proxy
    from pico_orchestrator.true_pi.runtime import _emit_stop_evidence

    run_id = "stop-retry"
    first = asyncio.Event()
    disconnect = asyncio.Event()
    evidence = {}

    async def handler(_req, n):
        if n == 1:
            first.set()
            if hop == "pi_pass":
                await disconnect.wait()
        return httpx.Response(status, headers={"retry-after": "0.05"})

    async def emit(_kind, payload):
        evidence.update(payload)

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def post():
        outer = run_id if hop == "pi_step" else None
        return await proxy._stream(
            "POST", "http://relay/v1/responses", {}, b"{}",
            request=SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False),
                                    receive=receive),
            call=upstream.Call(hop, run_id=outer, budget=2 if outer else 1),
            key="relay", run_id=outer, bill_run=run_id,
        )

    hits = _upstream(monkeypatch, handler)
    pending = asyncio.create_task(post())
    await asyncio.wait_for(first.wait(), timeout=2)
    try:
        await _emit_stop_evidence(emit, run_id=run_id, kind="spend", at=1.0, tag={})
        assert upstream.run_state(run_id).llm_started_at is None
        response = await asyncio.wait_for(pending, timeout=2)
        assert response.status_code == 499
        assert (await post()).status_code == 499
        assert evidence["requests"] == upstream.llm_requests(run_id)
        assert len(hits) == 1
        assert (await _proxy_step("other-run"))[0] == status
    finally:
        disconnect.set()
        await pending


@pytest.mark.parametrize("fallbacks", [None, "", "deepseek-flash"])
def test_deepseek_only(monkeypatch, fallbacks):
    from pico_orchestrator.vision import vision_model_for_images

    _env(monkeypatch, fallbacks=fallbacks or "")
    if fallbacks is None:
        monkeypatch.delenv("PICO_BRAIN_FALLBACKS")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("PICO_OCR_MODEL", "gemini-3.8-flash")
    assert brain_ha.brain_candidates("deepseek-flash") == ["deepseek-flash"]
    assert brain_ha.brain_candidates("deepseek-flash", long_session=True) == ["deepseek-flash"]
    assert vision_model_for_images("deepseek-v4-pro") == "deepseek-flash"


@pytest.mark.parametrize("fallbacks", [None, "", "deepseek-flash", "gemini-3.8-flash,gpt-5.6-sol"])
async def test_exam_images_only_use_deepseek(monkeypatch, fallbacks):
    _env(monkeypatch, fallbacks=fallbacks or "")
    if fallbacks is None:
        monkeypatch.delenv("PICO_BRAIN_FALLBACKS")
    monkeypatch.setenv("PICO_OCR_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("PICO_EXAM_READ_MODEL", "deepseek-v4-pro")
    ex = _extract()
    calls = []

    async def once(provider, cfg, mid, messages, sent, **kwargs):
        calls.append(mid)
        sent[0] += 1
        raise _Status(401, "invalid api key")

    monkeypatch.setattr(ex, "_complete_once", once)
    page = [{"role": "user", "content": [{"type": "image", "mime": "image/png", "data_b64": "YQ=="}]}]
    with pytest.raises(_Status):
        await ex.model_complete(page)
    assert calls == ["deepseek-flash"]
