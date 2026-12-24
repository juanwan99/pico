"""Replay harness (pico#1597): pico-api on a loopback port, the real Pi, a scripted model.

The model is ``scripts/pico-fault-upstream.py --script``; nothing else is reachable.
Python and Node sockets to anything but loopback are refused and recorded, and the
test fails on any record. Without the pinned Pi (missing, or another version) the tests
skip, unless PICO_REPLAY_REQUIRE_PI=1 (CI), where either is a failure.
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import json
import logging
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
MEMBERSHIP = "replay-school:replay-member"
PROXY_KEY = "pico-dev"
ACTIVE = {"queued", "preparing", "running"}
RUN_TIMEOUT_S = 120.0

_spec = importlib.util.spec_from_file_location("pico_fault_upstream",
                                               ROOT / "scripts" / "pico-fault-upstream.py")
fault = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fault)

NODE_GUARD = r"""
// pico#1597 replay: refuse and record every socket that is not loopback.
const fs = require("node:fs");
const net = require("node:net");
const log = process.env.PICO_REPLAY_OUTBOUND_LOG;
const local = (h) => h === "localhost" || h === "::1" || /^127\./.test(h);
const connect = net.Socket.prototype.connect;
net.Socket.prototype.connect = function (...args) {
  let opts = Array.isArray(args[0]) ? args[0][0] : args[0];
  if (typeof opts !== "object" || opts === null) {
    opts = typeof opts === "number" || /^\d+$/.test(String(opts))
      ? { port: opts, host: typeof args[1] === "string" ? args[1] : "localhost" }
      : { path: opts };
  }
  if (opts.path === undefined && !local(String(opts.host || "localhost"))) {
    const what = `node connect ${opts.host}:${opts.port}`;
    fs.appendFileSync(log, what + "\n");
    process.nextTick(() => this.destroy(new Error(`replay offline guard: ${what}`)));
    return this;
  }
  return connect.apply(this, args);
};
"""


def pytest_addoption(parser):
    parser.addoption("--update", action="store_true", default=False,
                     help="replay: rewrite testdata/replay/*/events.expected.jsonl")


@pytest.fixture
def update(request) -> bool:
    return bool(request.config.getoption("--update", default=False))


def _loopback(host) -> bool:
    host = host.decode() if isinstance(host, bytes) else str(host)
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:  # swallow-ok: a host name, not an address; only localhost is local
        return False


class _Offline:
    """Python side of the guard: one audit hook for the session, armed per test."""

    def __init__(self) -> None:
        self.armed = False
        self.hits: list[str] = []
        sys.addaudithook(self._audit)

    def _audit(self, event: str, args: tuple) -> None:
        if not self.armed:
            return
        if event == "socket.connect":
            address = args[1]
            if isinstance(address, tuple) and not _loopback(address[0]):
                self.hits.append(f"python connect {address[0]}:{address[1]}")
                raise ConnectionRefusedError(f"replay offline guard: {address[0]}")
        elif event == "socket.getaddrinfo" and args[0] and not _loopback(args[0]):
            self.hits.append(f"python resolve {args[0]!r}")
            raise socket.gaierror(f"replay offline guard: {args[0]!r}")


@pytest.fixture(scope="session")
def offline(tmp_path_factory) -> tuple[_Offline, Path]:
    guard = tmp_path_factory.mktemp("guard") / "offline.cjs"
    guard.write_text(NODE_GUARD, encoding="utf-8")
    return _Offline(), guard


@pytest.fixture(scope="session")
def pi_bin() -> str:
    from pico_orchestrator.true_pi import config

    binary = config.pi_bin()
    if not Path(binary).is_file():
        if os.environ.get("PICO_REPLAY_REQUIRE_PI") == "1":
            pytest.fail(f"replay: Pi not found ({config.TRUE_PI_BIN_ENV}={binary!r})")
        pytest.skip(f"replay: Pi not installed; set {config.TRUE_PI_BIN_ENV}")
    want = config.pinned_package().rsplit("@", 1)[-1]
    got = subprocess.run([binary, "--version"], capture_output=True, text=True,
                         timeout=60, check=True).stdout.strip()
    if got != want:
        why = f"replay: Pi {got!r} at {binary!r} is not the pinned {config.pinned_package()}"
        if os.environ.get("PICO_REPLAY_REQUIRE_PI") == "1":
            pytest.fail(why)
        pytest.skip(f"{why}; set {config.TRUE_PI_BIN_ENV} to the pinned Pi")
    return binary


class Stack:
    def __init__(
        self, base: str, upstream, api_dir: Path, outbound_log: Path, actions: list[dict] | None = None
    ) -> None:
        self.base = base
        self.upstream = upstream
        self.api_dir = api_dir
        self.outbound_log = outbound_log
        self.upstream_log = api_dir / "upstream.jsonl"
        self.upstream_log.touch()
        self.actions = list(actions or [])
        self.action_results: dict[str, list[dict | bool]] = {}
        self.control = None
        self.headers = {"Authorization": f"Bearer {PROXY_KEY}",
                        "X-Pico-Membership-Id": MEMBERSHIP}
        self.client = self._new_client()

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base, headers=self.headers, trust_env=False,
                                 timeout=httpx.Timeout(RUN_TIMEOUT_S, connect=5.0))

    async def get(self, path: str, **params) -> dict:
        resp = await self.client.get(path, params=params)
        resp.raise_for_status()
        return resp.json()

    def upstream_calls(self) -> int:
        consumed = set()
        for raw in self.upstream_log.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            line = json.loads(raw).get("line")
            if isinstance(line, int) and line > 0:
                consumed.add(line)
        return len(consumed)

    async def _read_turn(
        self, client: httpx.AsyncClient, conversation: str, prompt: str, allow_interrupt: bool
    ) -> dict:
        body = {"model": "pico-deep", "stream": True,
                "messages": [{"role": "user", "content": prompt}]}
        headers = {"X-Conversation-Id": conversation, "Accept": "text/event-stream"}
        reply: list[str] = []
        stream_end: list[str] = []
        try:
            async with client.stream("POST", "/v1/chat/completions", json=body,
                                     headers=headers) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        stream_end.append("[DONE]")
                        continue
                    for choice in json.loads(data).get("choices") or []:
                        reply.append(str((choice.get("delta") or {}).get("content") or ""))
                        if choice.get("finish_reason"):
                            stream_end.append(f"finish:{choice['finish_reason']}")
        except httpx.HTTPError:
            if not allow_interrupt:
                raise
        return {"reply": "".join(reply), "stream_end": stream_end}

    async def _watch_actions(self, conversation: str) -> None:
        for action in self.actions:
            when = action.get("when") or {}
            need_calls = int(when.get("upstream_calls", 0))
            need_event = when.get("event")
            need_match = when.get("match") or {}
            while True:
                calls_ok = self.upstream_calls() >= need_calls
                event_ok = not need_event
                if need_event:
                    tasks = (await self.get("/v1/tasks", conversation_id=conversation))["tasks"]
                    run = tasks[0]["latest_run"] if tasks else None
                    if run is not None:
                        events = (await self.get(f"/v1/runs/{run['id']}/events"))["events"]
                        event_ok = any(
                            event["type"] == need_event
                            and all(event.get("payload", {}).get(k) == v for k, v in need_match.items())
                            for event in events
                        )
                if calls_ok and event_ok:
                    break
                await asyncio.sleep(0.05)
            kind = action.get("do")
            if kind == "cancel":
                tasks = (await self.get("/v1/tasks", conversation_id=conversation))["tasks"]
                run = tasks[0]["latest_run"] if tasks else None
                assert run is not None, "replay cancel: run not visible yet"
                resp = await self.client.post(f"/v1/runs/{run['id']}/cancel")
                resp.raise_for_status()
                self.action_results.setdefault("cancel", []).append(resp.json())
            elif kind == "restart":
                await self.control.restart()
                self.action_results.setdefault("restart", []).append(True)
            else:
                raise AssertionError(f"replay: unknown action {kind!r}")

    async def _wait_terminal(self, conversation: str) -> tuple[list[dict], dict]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RUN_TIMEOUT_S
        while True:
            tasks = (await self.get("/v1/tasks", conversation_id=conversation))["tasks"]
            run = tasks[0]["latest_run"] if tasks else None
            if run and run["status"] not in ACTIVE:
                break
            if loop.time() > deadline:
                raise AssertionError(f"replay: run still active after {RUN_TIMEOUT_S}s: {run}")
            await asyncio.sleep(0.2)
        return tasks, run

    async def run(self, conversation: str, prompt: str) -> dict:
        """One workbench turn through the real door; returns everything the test checks."""
        allow_interrupt = any(a.get("do") == "restart" for a in self.actions)
        stream_client = self.client
        if self.actions:
            watcher = asyncio.create_task(self._watch_actions(conversation))
            read = asyncio.create_task(
                self._read_turn(stream_client, conversation, prompt, allow_interrupt)
            )
            try:
                turn, _ = await asyncio.gather(read, watcher)
            except BaseException:
                for task in (read, watcher):
                    if not task.done():
                        task.cancel()
                raise
        else:
            turn = await self._read_turn(stream_client, conversation, prompt, False)
        if stream_client is not self.client:
            await stream_client.aclose()
        tasks, run = await self._wait_terminal(conversation)
        run_id = run["id"]
        return {
            "reply": turn["reply"],
            "stream_end": turn["stream_end"],
            "task": tasks[0],
            "run": (await self.get(f"/v1/runs/{run_id}"))["run"],
            "events": (await self.get(f"/v1/runs/{run_id}/events"))["events"],
            "tokens": await self.get("/v1/usage/tokens", run_id=run_id),
            "usage": (await self.get("/v1/usage/events", limit=200))["events"],
            "artifacts": (await self.get("/v1/artifacts",
                                         conversation_id=conversation))["artifacts"],
        }

    async def content(self, artifact_id: str) -> bytes | None:
        """Read a delivered file back from the store (None = not readable)."""
        resp = await self.client.get(f"/v1/artifacts/{artifact_id}/content",
                                     params={"download": "true"})
        return resp.content if resp.status_code == 200 else None


@pytest.fixture
async def stack_for(tmp_path, monkeypatch, pi_bin, offline, unlimited_school):
    """stack_for(scenario_dir) -> running Stack; everything is torn down after the test."""
    import uvicorn
    from app import db as dbmod
    from app import run_resume
    from app.settings import get_settings
    from pico_orchestrator import provider, upstream

    guard, guard_js = offline
    started: list = []

    async def start(scenario: Path) -> Stack:
        config_path = scenario / "scenario.json"
        config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
        actions = list(config.get("actions") or [])
        if "max_context" in config:
            policy_for_model = provider.runtime_policy_for_model

            def replay_policy(model):
                return {**policy_for_model(model), "max_context": config["max_context"]}

            # API builds RunCaps from this policy, then Pi writes its official models.json.
            # Keep the production window and official_compaction_settings untouched.
            monkeypatch.setattr(provider, "runtime_policy_for_model", replay_policy)
        if "tool_hang_seconds" in config:
            monkeypatch.setenv("PICO_TOOL_HANG_SECONDS", str(config["tool_hang_seconds"]))
        else:
            monkeypatch.delenv("PICO_TOOL_HANG_SECONDS", raising=False)
        guard.hits.clear()
        guard.armed = True
        for key in list(os.environ):
            if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
                monkeypatch.delenv(key)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        api_port = sock.getsockname()[1]
        fake = fault.make_server("127.0.0.1", 0, None, None, tmp_path / "upstream.jsonl",
                                 script=scenario)
        threading.Thread(target=fake.serve_forever, daemon=True).start()
        fake_port = fake.server_address[1]
        outbound_log = tmp_path / "node-outbound.log"
        outbound_log.touch()
        env = {
            "PICO_ENV": "development",
            "PICO_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'pico.db'}",
            "PICO_API_PORT": str(api_port),
            "PICO_API_BACKEND_PORT": str(api_port),
            "PICO_TRUE_PI_DEFAULT": "1",
            "PICO_HOSTED_LOOP": "0",
            "PICO_TRUE_PI_BIN": pi_bin,
            "PICO_TRUE_PI_SESSION_ROOT": str(tmp_path / "pi-sessions"),
            "PICO_TRUE_PI_MEMORY_ROOT": str(tmp_path / "pi-memory"),
            "DEEPSEEK_BASE_URL": f"http://127.0.0.1:{fake_port}{fault.PREFIX}/v1",
            "DEEPSEEK_API_KEY": "sk-replay-offline",
            "DEEPSEEK_MODEL": "gemini-3.8-flash",
            "PICO_BRAIN_FALLBACKS": "deepseek-flash",
            "KIMI_API_KEY": "",
            # Pi's own background model-catalog refresh (rpc mode) is not under test;
            # PI_OFFLINE is Pi's switch for it. Anything still dialling out fails the test.
            "PI_OFFLINE": "1",
            "NODE_OPTIONS": f"--require {guard_js}",
            "PICO_REPLAY_OUTBOUND_LOG": str(outbound_log),
        }
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        for key in ("PICO_RUNNER_URL", "PICO_RUNNER_MEMBERSHIPS", "PICO_RUN_RESUME_MAX"):
            monkeypatch.delenv(key, raising=False)
        if any(action.get("do") == "restart" for action in actions):
            # Replay keeps the local SubprocessTransport (no pi-runner process), but restart
            # resume only arms runs for runner-enabled members. Turn the gate on and keep
            # box_mode off so the same local Pi session is persisted and resumed.
            monkeypatch.setenv("PICO_RUNNER_URL", "http://127.0.0.1:9")
            from pico_orchestrator.true_pi import runtime as rt_mod

            monkeypatch.setattr(rt_mod, "box_mode_for", lambda *a, **kw: False)

            async def _no_wait_runner() -> None:
                return None

            monkeypatch.setattr(run_resume, "_wait_runner", _no_wait_runner)
        monkeypatch.setattr(upstream, "RESUME_BACKOFF_S", (0.0,))
        monkeypatch.setattr(run_resume, "_shutting_down", False)
        get_settings.cache_clear()
        dbmod._engine = None
        dbmod._Session = None
        from app.main import app

        # uvicorn's default LOGGING_CONFIG (here, or left by an earlier in-process uvicorn) stops
        # "uvicorn" propagating: "Exception in ASGI application" would never reach caplog.
        monkeypatch.setattr(logging.getLogger("uvicorn"), "propagate", True)
        async def launch_http(bound_sock) -> tuple[uvicorn.Server, asyncio.Task]:
            node = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on",
                                                 log_config=None))
            task = asyncio.create_task(node.serve(sockets=[bound_sock]))
            while not node.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.02)
            return node, task

        server, serving = await launch_http(sock)
        stack = Stack(f"http://127.0.0.1:{api_port}", fake, tmp_path, outbound_log, actions=actions)
        state = {"stack": stack, "server": server, "serving": serving, "fake": fake, "sock": sock}

        async def restart_http() -> None:
            from app import run_service

            # Same two steps as the SIGTERM handler in main._shutdown_on_sigterm:
            # mark shutdown, cancel runs that allow shutdown cancellation, then stop uvicorn.
            run_resume.mark_shutting_down()
            run_service.cancel_shutdown_runs()
            state["server"].should_exit = True
            await state["serving"]
            state["sock"].close()
            run_resume._shutting_down = False
            from app import main as main_mod
            from pico_orchestrator import upstream

            # A new process starts with no per-run relay counters (#1825).
            upstream._RUNS.clear()

            new_owner = dbmod.new_id()
            monkeypatch.setattr(main_mod, "RUN_OWNER_ID", new_owner)
            monkeypatch.setattr(run_resume, "RUN_OWNER_ID", new_owner)
            get_settings.cache_clear()
            new_sock = socket.socket()
            new_sock.bind(("127.0.0.1", 0))
            new_port = new_sock.getsockname()[1]
            stack.base = f"http://127.0.0.1:{new_port}"
            os.environ["PICO_API_PORT"] = str(new_port)
            os.environ["PICO_API_BACKEND_PORT"] = str(new_port)
            stack.client = stack._new_client()
            new_server, new_serving = await launch_http(new_sock)
            state.update(server=new_server, serving=new_serving, sock=new_sock)

        stack.control = SimpleNamespace(restart=restart_http)
        started.append(state)
        return stack

    saved = dict(os.environ)
    try:
        yield start
    finally:
        guard.armed = False
        errors = []
        for state in started:
            stack = state["stack"]
            await stack.client.aclose()
            from app import run_service

            pending = [task for task in run_service._inflight_run_tasks if not task.done()]
            for task in pending:
                task.cancel()
            for result in await asyncio.gather(*pending, return_exceptions=True):
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    errors.append(result)
            state["server"].should_exit = True
            await state["serving"]
            state["fake"].shutdown()
            state["fake"].server_close()
            state["sock"].close()
        get_settings.cache_clear()
        dbmod._engine = None
        dbmod._Session = None
        os.environ.clear()
        os.environ.update(saved)
        if errors:
            raise BaseExceptionGroup("replay: run failed during cancellation", errors)
