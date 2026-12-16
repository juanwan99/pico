"""pi-runner → pico-api hop for workspace containers (card #1093).

A workspace box can only reach the runner proxy; the runner forwards here
with ``X-Pico-Runner-Token``. Each call must also carry the per-run token
of a run that is alive in this process:

* ``/internal/ws-proxy/l/<run>/v1/...`` — model. Box token in, real New API
  key out (added here, never seen by the box). Ledger files are spliced by
  the existing llm-pass route when the run has paperclips.
* ``/internal/ws-proxy/t/<run>/v1/tool`` — Pico gateway tools; forwarded to
  the run's localhost ToolServer, which checks its own bearer token.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pico_orchestrator import upstream
from pico_orchestrator.provider import gemini_thinking_wire, is_gemini_model
from pico_orchestrator.true_pi.runner import proxy_entry, runner_token

from app.loopback import request_on_loopback_socket

logger = logging.getLogger(__name__)
router = APIRouter()

_HOP = {"host", "content-length", "connection", "transfer-encoding", "content-encoding"}
_KEEP = {"content-type", "accept", "user-agent", "openai-beta"}
_TIMEOUT = httpx.Timeout(900.0, connect=10.0)


def _deny(code: str, status: int = 403) -> JSONResponse:
    return JSONResponse({"ok": False, "code": code}, status_code=status)


def _runner_ok(request: Request) -> bool:
    expected = runner_token()
    got = request.headers.get("x-pico-runner-token") or ""
    return (
        bool(expected)
        and hmac.compare_digest(got, expected)
        and request_on_loopback_socket(request)
    )


def _bearer(request: Request) -> str:
    raw = request.headers.get("authorization") or ""
    return raw[7:].strip() if raw.lower().startswith("bearer ") else ""


class _Status(Exception):
    """Attempt answered an error status before any token."""

    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        super().__init__(f"upstream {status}")
        self.status = status  # upstream.status_of / retry_after read these

        self.body = body
        self.headers = headers


async def _wait_disconnect(request: Request) -> None:
    while True:
        msg = await request.receive()
        if msg.get("type") == "http.disconnect":
            return


async def _await_or_disconnect(
    request: Request | None,
    coro: Coroutine[Any, Any, Any],
    on_discard: Callable[[Any], Awaitable[None]],
    run: upstream.RunState | None = None,
) -> tuple[bool, Any]:
    try:
        disconnected = request is not None and await request.is_disconnected()
    except BaseException:
        coro.close()
        raise
    if disconnected or (run is not None and run.proxy_tasks is None):
        coro.close()
        return False, None
    disc = asyncio.create_task(_wait_disconnect(request)) if request is not None else None
    work = asyncio.create_task(coro)
    tasks = {work, disc} if disc is not None else {work}
    pending = run.proxy_tasks if run is not None else None
    if pending is not None:
        pending.add(work)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if work in done and disc not in done:
            if disc is not None:
                disc.cancel()
                await asyncio.gather(disc, return_exceptions=True)
            if work.cancelled() and run is not None and run.proxy_tasks is None:
                return False, None
            return True, work.result()
        if not work.done() and not work.cancelling():
            work.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not work.cancelled() and work.exception() is None:
            await on_discard(work.result())
        return False, None
    except BaseException:
        if disc is not None:
            disc.cancel()
        if not work.done() and not work.cancelling():
            work.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if work.done() and not work.cancelled() and work.exception() is None:
            await on_discard(work.result())
        raise
    finally:
        if pending is not None:
            pending.discard(work)


async def _close_upstream(
    client: httpx.AsyncClient, resp: httpx.Response | None, release: Callable[[], None]
) -> None:
    try:
        try:
            if resp is not None:
                with contextlib.suppress(Exception):
                    await resp.aclose()
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()
    finally:
        release()


async def _close_opened(opened: tuple[tuple[Any, ...], int]) -> None:
    client, resp, _first, _chunks, release = opened[0]
    await _close_upstream(client, resp, release)


async def _open(
    method: str,
    target: str,
    headers: dict[str, str],
    body: bytes,
    *,
    key: str,
    purpose: str,
    bill_run: str | None = None,
):
    """One upstream call up to its first body chunk: (client, upstream, first, chunks, release).

    The relay's key slot (pico#1271) is held until the body is done; a call to
    our own llm-pass hop is counted there, not here. A 2xx head counts one call
    on ``bill_run``: New API logs every answered request (edu-core#4350).
    """
    release = (lambda: None) if not key else await upstream.acquire(key, purpose)
    client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False)
    resp = None
    record = None
    try:
        req = client.build_request(method, target, headers=headers, content=body or None)
        # Only the hop holding the relay slot starts the clock, including llm-pass.
        run = upstream.run_state(bill_run) if key and method == "POST" else None
        if run is not None:
            release = run.track_llm_request(release)
        if key and method == "POST":
            record = upstream.start_llm_request(bill_run)
        resp = await client.send(req, stream=True)
        if resp.status_code >= 400:
            raw = await resp.aread()
            upstream.finish_llm_request(record, "http", status=resp.status_code)
            raise _Status(resp.status_code, raw, dict(resp.headers))
        if bill_run and key:
            upstream.note_answered(bill_run)
        chunks = resp.aiter_bytes()
        first = b""
        async for chunk in chunks:
            if chunk:
                first = chunk
                break
        upstream.finish_llm_request(
            record,
            "ok",
            status=resp.status_code,
            first_mono=asyncio.get_running_loop().time() if first else None,
        )
        return client, resp, first, chunks, release
    except BaseException as exc:
        if record is not None and record.outcome == "open":
            status = getattr(exc, "status", None) if isinstance(exc, _Status) else None
            upstream.finish_llm_request(
                record,
                "cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                status=status if isinstance(status, int) else None,
            )
        await _close_upstream(client, resp, release)
        raise


async def _stream(
    method: str,
    target: str,
    headers: dict[str, str],
    body: bytes,
    *,
    on_done=None,
    call: upstream.Call | None = None,
    key: str = "",
    run_id: str | None = None,
    bill_run: str | None = None,
    request: Request | None = None,
) -> Response:
    """Stream upstream back. ``on_done`` runs once the body is fully sent (or failed).

    Model calls (pico#1271) retry 429 / 5xx / connection failures within the
    ``call`` budget. Other error statuses go straight back to Pi and are noted
    for the run so brain fail-over can tell a relay 403 from our own.
    """

    def _done() -> None:
        if on_done is not None:
            on_done()

    call = call or upstream.Call("tool", budget=1)
    run = upstream.run_state(run_id) if call.purpose != "tool" else None

    def start(k: int):
        return _open(
            method, target, headers, body, key=key, purpose=call.purpose, bill_run=bill_run
        )

    def relaunch(exc: BaseException) -> bool:
        if isinstance(exc, _Status):
            return upstream.verdict(exc.status) == "retry"
        return isinstance(exc, httpx.HTTPError)

    try:
        if request is not None and await request.is_disconnected():
            _done()
            return Response(status_code=499)
        if run is not None:
            run.relay_failure = None
        race_coro = upstream.race(start, call, relaunch=relaunch)
        # The llm-pass hop also belongs to bill_run when the outer proxy owns the retry.
        owner = upstream.run_state(bill_run) if method == "POST" else None
        ok, raced = await _await_or_disconnect(request, race_coro, _close_opened, owner)
    except _Status as exc:
        _done()
        logger.warning("ws-proxy upstream %s after %s attempts", exc.status, call.sent)
        upstream.count(call.purpose, f"http_{exc.status}")
        if run is not None:
            upstream.note_upstream_error(
                run_id,
                exc.status,
                exc.body.decode("utf-8", "replace"),
                retry_after_s=upstream.retry_after(exc, cap=upstream.RESUME_WAIT_MAX_S),
            )
        out = {k: v for k, v in exc.headers.items() if k.lower() not in _HOP}
        return Response(exc.body, status_code=exc.status, headers=out)
    except upstream.UpstreamBusy:
        if run is not None:
            upstream.note_upstream_error(run_id, None, "proxy.busy")
        _done()
        return _deny("proxy.busy", 429)
    except Exception as exc:  # noqa: BLE001 — any upstream failure is a 502 to the box
        _done()
        logger.warning("ws-proxy upstream error %s", type(exc).__name__)
        upstream.count(call.purpose, "unreachable")
        if run is not None and isinstance(exc, httpx.HTTPError):
            upstream.note_upstream_error(run_id, None, type(exc).__name__)
        return _deny("proxy.upstream_unreachable", 502)
    except BaseException:
        _done()
        raise
    if not ok:
        _done()
        return Response(status_code=499)
    (client, resp, first, chunks, release), attempt = raced
    if attempt:
        logger.info(
            "ws-proxy retry succeeded attempt=%s target=%s", attempt, target.rsplit("/", 1)[-1]
        )

    async def _iter():
        try:
            if first:
                yield first
            async for chunk in chunks:
                yield chunk
        except httpx.HTTPError as exc:
            if run is not None:
                upstream.note_upstream_error(run_id, None, type(exc).__name__)
            raise
        finally:
            try:
                await _close_upstream(client, resp, release)
            finally:
                _done()

    out = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}
    return StreamingResponse(
        _iter(),
        status_code=resp.status_code,
        headers=out,
        media_type=resp.headers.get("content-type"),
    )


MODEL_PATHS = frozenset({"chat/completions", "responses", "models"})
# Chaos switch for #1104 T1 (ops only, no restart): write ``N [cut] [K]`` into
# this file and model calls N..N+K-1 of the next run fail (K default 1); the
# file is removed after the K-th hit. ``502`` and a ``cut`` stream (200 SSE,
# one chunk, no finish_reason) are both retried by Pi itself (prod runs
# d130322d / 93a3e9e6: agent.end will_retry=true, then done). K above Pi's
# retry.maxRetries makes Pi give up — that is where Pico's same-session
# resume takes over, which is what T1 has to show.
FAULT_FILE_ENV = "PICO_WS_PROXY_FAULT_FILE"
_FAULT_FILE_DEFAULT = "/app/data/ws-proxy-fault"
_model_calls: Counter[str] = Counter()
_fault_hits = 0
_CUT_CHUNK = (
    'data: {"id":"pico-fault","object":"chat.completion.chunk","choices":'
    '[{"index":0,"delta":{"role":"assistant","content":"（"},"finish_reason":null}]}\n\n'
)


def fault_injected(run_id: str) -> str:
    """'' (no fault), '502', or 'cut' for this model call."""
    global _fault_hits
    path = os.environ.get(FAULT_FILE_ENV, _FAULT_FILE_DEFAULT).strip()
    if not path or not os.path.exists(path):
        return ""
    _model_calls[run_id] += 1
    mode, nth, count = "502", 2, 1
    try:
        with open(path, encoding="utf-8") as fh:
            words = fh.read().split()
        if words:
            nth = max(1, int(words[0]))
        if "cut" in words[1:]:
            mode = "cut"
        nums = [w for w in words[1:] if w.isdigit()]
        if nums:
            count = max(1, int(nums[0]))
    except (OSError, ValueError):
        pass
    if _model_calls[run_id] < nth:
        return ""
    _fault_hits += 1
    hit = _fault_hits
    if hit >= count:
        with contextlib.suppress(OSError):
            os.remove(path)
        _model_calls.clear()
        _fault_hits = 0
    logger.warning(
        "ws-proxy fault injected run_id=%s call=%s mode=%s hit=%s/%s",
        run_id,
        _model_calls[run_id] or nth,
        mode,
        hit,
        count,
    )
    return mode


def _cut_stream() -> Response:
    async def _iter():
        yield _CUT_CHUNK.encode("utf-8")

    return StreamingResponse(_iter(), status_code=200, media_type="text/event-stream")


TOOL_PATHS = frozenset({"v1/tool", "health"})
MAX_BODY = 16 * 1024 * 1024


def _raw_path_ok(request: Request) -> bool:
    raw = (request.scope.get("raw_path") or b"").lower()
    return not (b"%" in raw or b".." in raw or b"\\" in raw or b"//" in raw)


@router.api_route("/internal/ws-proxy/l/{run_id}/v1/{path:path}", methods=["GET", "POST"])
async def ws_llm(run_id: str, path: str, request: Request) -> Response:
    arrived = asyncio.get_running_loop().time()
    if not _runner_ok(request):
        return _deny("auth.denied", 401)
    if path not in MODEL_PATHS or not _raw_path_ok(request):
        return _deny("proxy.denied", 404)
    entry = proxy_entry(run_id)
    if entry is None:
        return _deny("proxy.no_run")
    if not hmac.compare_digest(_bearer(request), entry.llm_token):
        return _deny("auth.denied", 401)
    body = await request.body()
    if len(body) > MAX_BODY:
        return _deny("proxy.too_large", 413)
    session = entry.session
    if request.method == "POST":
        # The box may only spend on this run's model (curl in the box can call
        # the proxy directly; it must not pick another model or endpoint).
        payload = pinned_model_body(body, entry.model)
        if payload is None:
            return _deny("proxy.model_denied")
        body = gemini_thinking_body(path, payload)
        session = session_of(body) or session
    headers = {k: v for k, v in request.headers.items() if k.lower() in _KEEP}
    # One conversation = one session upstream (pico#1344). Pi keys its prompt
    # cache by its session file, pinned per conversation; New API passes
    # ``session_id`` on to the relay. Without it every step looked like a new chat.
    if session:
        headers["session_id"] = session
    headers["authorization"] = f"Bearer {entry.llm_key}"
    headers["content-type"] = (
        "application/json"
        if request.method == "POST"
        else headers.get("content-type", "application/json")
    )
    target = f"{entry.llm_upstream.rstrip('/')}/{path}"
    fault = fault_injected(run_id) if request.method == "POST" else ""
    if fault == "cut":
        return _cut_stream()
    if fault:
        return _deny("proxy.fault_injected", 502)
    try:
        await asyncio.wait_for(entry.slots.acquire(), timeout=120)
    except TimeoutError:
        return _deny("proxy.busy", 429)
    # Slot is held until the streamed body is done, not just the headers.
    if is_llm_pass(target):
        headers[DOOR_HEADER] = "raced"
    token = upstream.CALLER.set(upstream.Caller(session=session, member=entry.member))
    try:
        resp = await _stream(
            request.method,
            target,
            headers,
            body,
            on_done=entry.slots.release,
            call=upstream.Call("pi_step", run_id=run_id),
            key="" if is_llm_pass(target) else entry.llm_key,
            run_id=run_id,
            bill_run=run_id,
            request=request,
        )
        if request.method == "POST" and resp.status_code < 400:
            # _stream returns at the relay's first body chunk (run.timing, edu-core#5227).
            upstream.note_llm_call(run_id, arrived, asyncio.get_running_loop().time())
        return resp
    finally:
        upstream.CALLER.reset(token)


def session_of(body: bytes) -> str:
    """Pi's ``prompt_cache_key`` (its session id), so header and cache key agree."""
    try:
        key = json.loads(body.decode("utf-8") or "{}").get("prompt_cache_key")
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        return ""
    return key if isinstance(key, str) and 0 < len(key) <= 64 else ""


# Set on a step the run proxy already raced when it goes on to our llm-pass hop:
# that hop then sends once (one retry layer, pico#1283).
DOOR_HEADER = "x-pico-door"


def is_llm_pass(target: str) -> bool:
    """Our own loopback hop (paperclip splice): it goes through the door itself."""
    return "/internal/llm-pass/" in target


def _gemini_supports_minimal(model: str) -> bool:
    normalized = model.strip().lower()
    return normalized.startswith(("gemini-3.5-flash", "gemini-3-flash"))


def gemini_thinking_body(path: str, body: bytes) -> bytes:
    """Pi's ``reasoning_effort`` on a Gemini chat call, also as the level New API forwards.

    New API drops ``reasoning_effort`` for gemini-3 ids, so Gemini 3 thought at its
    default (high) on every Pi step (edu-core#3508). A call that already names a
    thinking_config, any other model or path, or a body we cannot read goes as is.
    """
    if path.strip("/") != "chat/completions":
        return body
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body
    if not isinstance(payload, dict) or not is_gemini_model(str(payload.get("model") or "")):
        return body
    extra = payload.get("extra_body") or {}
    google = (extra.get("google") or {}) if isinstance(extra, dict) else None
    if not isinstance(google, dict) or "thinking_config" in google:
        return body
    wire = gemini_thinking_wire(payload.get("reasoning_effort"))
    if not wire:
        return body
    config = wire["extra_body"]["google"]["thinking_config"]
    if config["thinking_level"] == "minimal" and not _gemini_supports_minimal(
        str(payload.get("model") or "")
    ):
        config = {"thinking_level": "low"}
    payload["extra_body"] = {**extra, "google": {**google, "thinking_config": config}}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def pinned_model_body(body: bytes, model: str) -> bytes | None:
    """Re-serialised JSON with ``model`` forced; None if the box tried another.

    Go JSON decoders (New API) match keys case-insensitively, so any key that
    folds to "model" other than the exact one is refused.
    """
    try:
        payload = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not model:
        return None
    if any(k != "model" and k.casefold() == "model" for k in payload):
        return None
    if str(payload.get("model") or "") != model:
        return None
    payload["model"] = model
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@router.api_route("/internal/ws-proxy/t/{run_id}/{path:path}", methods=["GET", "POST"])
async def ws_tool(run_id: str, path: str, request: Request) -> Response:
    if not _runner_ok(request):
        return _deny("auth.denied", 401)
    if path not in TOOL_PATHS or not _raw_path_ok(request):
        return _deny("proxy.denied", 404)
    entry = proxy_entry(run_id)
    if entry is None or not entry.tool_url:
        return _deny("proxy.no_run")
    headers = {k: v for k, v in request.headers.items() if k.lower() in _KEEP}
    auth = request.headers.get("authorization")
    if auth:
        headers["authorization"] = auth
    body = await request.body()
    if len(body) > MAX_BODY:
        return _deny("proxy.too_large", 413)
    return await _stream(
        request.method, f"{entry.tool_url.rstrip('/')}/{path}", headers, body, request=request
    )
