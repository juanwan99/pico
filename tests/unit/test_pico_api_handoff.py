"""Exercise the production lifespan in two API processes sharing one SQLite ledger."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def _fresh_shutdown_state(monkeypatch):
    """Non-lifespan tests model a fresh process after earlier TestClient shutdowns."""
    from app import run_resume

    monkeypatch.setattr(run_resume, "_shutting_down", False)


def _serve(port: int, events_file: Path) -> None:
    import uvicorn
    from app import automation_service, main, run_resume
    from app.auth import Principal
    from app.db import EventRow, RunRow, session_factory
    from app.run_service import create_task
    from pico_orchestrator.run_types import RunCaps
    from sqlalchemy import select

    sha = os.environ["PICO_GIT_SHA"]

    def record(event: str) -> None:
        with events_file.open("a") as stream:
            print(f"{sha} {event}", file=stream)

    async def tick() -> int:
        record("scheduler")
        return 0

    async def resume(run_id: str) -> None:
        async with session_factory()() as session:
            row = await session.get(RunRow, run_id)
            row.status = "succeeded"
            await session.commit()
        record(f"resume {run_id}")

    async def rebuild(*_args, **_kwargs) -> dict:
        record("reindex")
        await asyncio.sleep(60)
        return {"ok": True}

    automation_service._fire_due = tick
    run_resume.resume_run = resume
    main.rebuild_materials = rebuild
    if os.environ.get("SSE_SHUTDOWN_TEST"):
        from app import openai_compat
        from pico_orchestrator import runtime
        from pico_orchestrator.run_types import RunResult
        from sqlalchemy.ext.asyncio import AsyncSession

        stage = os.environ.get("SSE_SHUTDOWN_STAGE", "runtime")
        original_mark = run_resume.mark_shutting_down

        def mark_shutdown():
            original_mark()
            record("shutdown marked")

        run_resume.mark_shutting_down = mark_shutdown

        async def wait_for_shutdown_release():
            record(f"{stage} waiting")
            while not events_file.with_name("allow-prepare").exists():
                await asyncio.sleep(0.05)

        if stage == "ledger":
            original_commit = AsyncSession.commit

            async def commit(session):
                if any(isinstance(row, RunRow) for row in session.new):
                    await wait_for_shutdown_release()
                await original_commit(session)

            AsyncSession.commit = commit
        elif stage == "resume-spec":
            original_save = run_resume.save_spec

            async def save_spec(*args):
                await wait_for_shutdown_release()
                await original_save(*args)

            run_resume.save_spec = save_spec
        elif stage == "turn":
            original_caps = openai_compat._caps_with_turn

            async def caps_with_turn(*args):
                await wait_for_shutdown_release()
                return await original_caps(*args)

            openai_compat._caps_with_turn = caps_with_turn

        async def workspace_runtime(**kw):
            await kw["emit"]("message.stream", {"text": "ready"})
            record("runtime started")
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                record(f"runtime cancelled shutdown={run_resume.shutting_down()}")
                if os.environ["SSE_SHUTDOWN_TEST"] == "failed":
                    return RunResult(status="failed", final_text="", error="502 proxy closed")
                raise

        runtime.run_agent_runtime = workspace_runtime
    if os.environ.get("FAIL_TAKEOVER"):
        original = main.run_service.reconcile_orphaned_runs

        async def fail_once(*args):
            if f"{sha} reconcile failed" not in events_file.read_text():
                record("reconcile failed")
                raise RuntimeError("fixture: transient SQLite writer error")
            return await original(*args)

        main.run_service.reconcile_orphaned_runs = fail_once
    if os.environ.get("DEFER_TAKEOVER"):
        original_wait = main.wait_lock

        async def defer(path):
            while path.name.endswith(".background.lock") and not events_file.with_name(
                "allow-takeover"
            ).exists():
                await asyncio.sleep(0.05)
            return await original_wait(path)

        main.wait_lock = defer

    principal = Principal(
        school_id="school-a", membership_id="member-a", iss="edu", aud="pico",
        scopes=["ai:run"], exp=0, raw={},
    )

    @main.app.post("/test/run")
    async def add_run(resumable: bool) -> str:
        async with session_factory()() as session:
            task, run = await create_task(session, principal, "handoff", "handoff")
            if resumable:
                spec = run_resume.build_spec(
                    caps=RunCaps(), principal=principal, conversation_id="test", task_id=task.id
                )
                assert spec is not None
                run.token_usage_json = json.dumps({run_resume.SPEC_KEY: spec})
            run.status = "running"
            await session.commit()
            return run.id

    @main.app.get("/test/run/{run_id}")
    async def get_run(run_id: str) -> dict:
        async with session_factory()() as session:
            run = await session.get(RunRow, run_id)
            events = (
                await session.scalars(select(EventRow.type).where(EventRow.run_id == run_id))
            ).all()
            return {"status": run.status, "events": list(events)}

    @main.app.get("/test/slow")
    async def slow() -> str:
        record("slow started")
        release = events_file.with_name(f"release-{sha}")
        while not release.exists():
            await asyncio.sleep(0.05)
        return sha

    uvicorn.run(main.app, host="127.0.0.1", port=port)


def _eventually(check, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.05)
    assert check()


@pytest.mark.parametrize("scenario", ["normal", "retry", "old-restarts"])
def test_two_processes_recover_only_the_retired_owners_runs(tmp_path: Path, scenario: str) -> None:
    events_file = tmp_path / "events"
    events_file.touch()
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("services/api", "services/orchestrator")),
        "PICO_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'handoff.db'}",
        "PICO_RUNNER_URL": "http://runner.invalid:18790",
        "PICO_OFFICE_URL": "embedded",
        "PICO_OPENAI_PROXY_KEY": "handoff-fixture-proxy-key-at-least-32-bytes",
    }

    with ExitStack() as stack:
        def start(sha: str, **overrides: str) -> tuple[subprocess.Popen, httpx.Client]:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            log = stack.enter_context((tmp_path / f"{sha}.log").open("w"))
            proc = subprocess.Popen(
                [sys.executable, __file__, str(port), str(events_file)],
                env={**env, "PICO_GIT_SHA": sha, **overrides},
                stdout=log, stderr=subprocess.STDOUT,
            )

            def stop() -> None:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)

            stack.callback(stop)
            client = stack.enter_context(httpx.Client(
                base_url=f"http://127.0.0.1:{port}",
                headers={"Authorization": f"Bearer {env['PICO_OPENAI_PROXY_KEY']}"},
            ))

            def healthy() -> bool:
                assert proc.poll() is None, (tmp_path / f"{sha}.log").read_text()
                try:
                    response = client.get("/health")
                except httpx.ConnectError as exc:
                    logger.debug("API %s is not accepting connections yet: %s", sha, exc)
                    return False
                return response.raise_for_status().json()["git_sha"] == sha

            _eventually(healthy)
            return proc, client

        old, old_api = start("old")
        _eventually(lambda: "old scheduler" in events_file.read_text())
        assert events_file.read_text().splitlines() == ["old scheduler"]
        new, new_api = start(
            "new",
            **{"retry": {"FAIL_TAKEOVER": "1"}, "old-restarts": {"DEFER_TAKEOVER": "1"}}.get(
                scenario, {}
            ),
        )
        old_run = old_api.post("/test/run?resumable=true").raise_for_status().json()
        new_run = new_api.post("/test/run?resumable=true").raise_for_status().json()
        assert new_api.get(f"/test/run/{old_run}").json() == {"status": "running", "events": []}
        assert old_api.post("/v1/kb/reindex-all").status_code == 202
        assert new_api.post("/v1/kb/reindex-all").json()["already_running"] is True
        assert new_api.post("/v1/kb/reindex-all?force=1").status_code == 409
        _eventually(lambda: "old reindex" in events_file.read_text())
        assert events_file.read_text().splitlines() == ["old scheduler", "old reindex"]

        if scenario == "old-restarts":
            old.kill()
        else:
            old.terminate()
        old.wait(timeout=10)
        if scenario == "old-restarts":
            _, restarted = start("restarted")
            _eventually(lambda: f"restarted resume {old_run}" in events_file.read_text())
            _eventually(lambda: "restarted scheduler" in events_file.read_text())
            assert restarted.get(f"/test/run/{old_run}").json()["status"] == "succeeded"
            assert new_api.get(f"/test/run/{new_run}").json() == {"status": "running", "events": []}
            return
        _eventually(lambda: f"new resume {old_run}" in events_file.read_text())
        _eventually(lambda: "new scheduler" in events_file.read_text())
        assert new.poll() is None
        assert new_api.get(f"/test/run/{old_run}").json() == {
            "status": "succeeded", "events": ["run.resume"],
        }
        assert new_api.get(f"/test/run/{new_run}").json() == {"status": "running", "events": []}
        assert new_api.post("/v1/kb/reindex-all").json().get("already_running") is None
        _eventually(lambda: "new reindex" in events_file.read_text())

        events = events_file.read_text().splitlines()
        assert events.count("old scheduler") == events.count("new scheduler") == 1
        assert [item for item in events if "resume" in item] == [f"new resume {old_run}"]
        assert events.count("old reindex") == events.count("new reindex") == 1
        if scenario == "retry":
            assert events.count("new reconcile failed") == 1


@pytest.mark.parametrize("shutdown", [False, True])
async def test_drain_logs_a_failed_cancellation_checkpoint(caplog, shutdown) -> None:
    from app.run_service import _track_inflight, drain_inflight_runs

    entered = asyncio.Event()

    async def run():
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError as exc:
            raise RuntimeError("checkpoint write failed") from exc

    task = asyncio.create_task(run())
    try:
        if shutdown:
            _track_inflight(task, cancel_on_shutdown=True)
        else:
            _track_inflight(task)
        await entered.wait()
        result = await drain_inflight_runs(timeout_s=0, cancel_shutdown_tasks=shutdown)
        assert result["timed_out"] == (0 if shutdown else 1)
        assert "checkpoint write failed" in caplog.text
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("shutdown", [False, True])
async def test_empty_drain(shutdown):
    from app.run_service import drain_inflight_runs

    result = await drain_inflight_runs(cancel_shutdown_tasks=True) if shutdown else (
        await drain_inflight_runs()
    )
    assert result == {
        "waited": 0, "remaining": 0, "timed_out": 0,
    }


@pytest.mark.parametrize("shutdown", [False, True])
async def test_shutdown_cancels_workspace_before_waiting_for_short_finishers(shutdown):
    from app.run_service import _track_inflight, drain_inflight_runs

    entered = [asyncio.Event(), asyncio.Event()]
    cancelled = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    finished = asyncio.Event()

    async def workspace(index):
        entered[index].set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled[index].set()
            raise

    async def projection():
        if shutdown:
            await asyncio.gather(*(event.wait() for event in cancelled))
        else:
            await release.wait()
        finished.set()

    owners = [asyncio.create_task(workspace(index)) for index in range(2)]
    short = asyncio.create_task(projection())
    try:
        for owner in owners:
            _track_inflight(owner, cancel_on_shutdown=True)
        _track_inflight(short)
        await asyncio.gather(*(event.wait() for event in entered))
        if shutdown:
            result = await asyncio.wait_for(
                drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True), timeout=2
            )
        else:
            # Without shutdown mode, the marker does not change soft drain.
            release.set()
            result = await drain_inflight_runs(timeout_s=45)
        assert all(owner.cancelled() == shutdown for owner in owners)
        assert finished.is_set() and not short.cancelled()
        assert result == {"waited": 3, "remaining": 0, "timed_out": 0}
    finally:
        for owner in owners:
            owner.cancel()
        short.cancel()
        await asyncio.gather(*owners, short, return_exceptions=True)


async def test_stop_background_marks_shutdown_before_cancelling_owners(monkeypatch):
    from app import main, run_resume

    monkeypatch.setattr(run_resume, "_shutting_down", False)
    calls = []

    async def drain(*, timeout_s, cancel_shutdown_tasks):
        assert run_resume.shutting_down()
        calls.append((timeout_s, cancel_shutdown_tasks))
        return {"waited": 0, "remaining": 0, "timed_out": 0}

    monkeypatch.setattr(main.run_service, "drain_inflight_runs", drain)
    await main._stop_background(main.app, owns_background=False)
    assert calls == [(45.0, True)]


@pytest.mark.parametrize("outcome", ["cancel", "failed"])
@pytest.mark.parametrize("detach", [False, True])
@pytest.mark.parametrize("stage", ["runtime", "ledger", "turn", "resume-spec"])
def test_sigterm_with_connected_workspace_sse(tmp_path, outcome, detach, stage):
    import sqlite3

    events = tmp_path / "events"
    events.touch()
    database = tmp_path / "sse.db"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("services/api", "services/orchestrator")),
        "PICO_DATABASE_URL": f"sqlite+aiosqlite:///{database}",
        "PICO_RUNNER_URL": "http://runner.invalid:18790",
        "PICO_OFFICE_URL": "embedded",
        "PICO_GIT_SHA": "sse-test",
        "SSE_SHUTDOWN_TEST": outcome,
        "SSE_SHUTDOWN_STAGE": stage,
        "PICO_RUN_DETACH_ON_DISCONNECT": str(detach).lower(),
    }
    with (tmp_path / "api.log").open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, __file__, str(port), str(events)], env=env,
            stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5) as client:
                def ready():
                    assert proc.poll() is None, (tmp_path / "api.log").read_text()
                    try:
                        return client.get("/health").status_code == 200
                    except httpx.ConnectError as exc:
                        logger.debug("SSE fixture is starting: %s", exc)
                        return False

                _eventually(ready)
                token = client.post("/v1/dev/token", json={
                    "school_id": "school-a", "membership_id": "member-a",
                }).raise_for_status().json()["access_token"]
                with client.stream("POST", "/v1/chat/completions", headers={
                    "Authorization": f"Bearer {token}", "X-Conversation-Id": "sigterm-test",
                }, json={"model": "pico-deep", "stream": True, "messages": [
                    {"role": "user", "content": "继续整理材料"},
                ]}) as response:
                    response.raise_for_status()
                    waiting = "runtime started" if stage == "runtime" else f"{stage} waiting"
                    _eventually(lambda: waiting in events.read_text())
                    proc.terminate()  # SSE is still connected when SIGTERM arrives.
                    _eventually(lambda: "shutdown marked" in events.read_text())
                    events.with_name("allow-prepare").touch()
                    try:
                        list(response.iter_lines())
                    except httpx.RemoteProtocolError as exc:
                        logger.debug("SSE connection closed during restart: %s", exc)
                proc.wait(timeout=5)
                assert proc.returncode in (0, -15)
            if stage == "runtime":
                assert "runtime cancelled shutdown=True" in events.read_text()
            else:
                assert "runtime started" not in events.read_text()
            with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
                assert connection.execute("SELECT status, cancel_requested FROM runs").fetchall() == [
                    ("running", 0),
                ]
                assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (0,)
                spec = json.loads(connection.execute("SELECT token_usage_json FROM runs").fetchone()[0])
                assert spec["resume_spec"]["conversation_id"] == "sigterm-test"
                assert connection.execute(
                    "SELECT count(*) FROM events WHERE type='run.interrupted'"
                ).fetchone() == (1,)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)


async def test_sigterm_marks_and_cancels_before_uvicorn_exit_handler(monkeypatch):
    import signal

    import uvicorn
    from app import main, run_resume
    from app.run_service import _track_inflight

    monkeypatch.setattr(run_resume, "_shutting_down", False)
    server = uvicorn.Server(uvicorn.Config(main.app))
    entered = asyncio.Event()

    async def workspace():
        entered.set()
        await asyncio.Future()

    task = asyncio.create_task(workspace())
    _track_inflight(task, cancel_on_shutdown=True)

    def upstream_exit(sig, frame):
        assert run_resume.shutting_down() and task.cancelling() == 1
        server.handle_exit(sig, frame)

    previous = signal.signal(signal.SIGTERM, upstream_exit)
    try:
        await entered.wait()
        with main._shutdown_on_sigterm():
            signal.raise_signal(signal.SIGTERM)
            assert run_resume.shutting_down() and task.cancelling() == 1
            assert server.should_exit
            signal.raise_signal(signal.SIGTERM)
            assert task.cancelling() == 1  # Do not interrupt the cancellation checkpoint again.
        assert signal.getsignal(signal.SIGTERM) == upstream_exit
    finally:
        signal.signal(signal.SIGTERM, previous)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_lifespan_drain_does_not_cancel_the_sigterm_checkpoint_again():
    from app.run_service import _track_inflight, cancel_shutdown_runs, drain_inflight_runs

    entered = asyncio.Event()
    checkpoint = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def workspace():
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            checkpoint.set()
            await release.wait()
            finished.set()
            raise

    task = asyncio.create_task(workspace())
    _track_inflight(task, cancel_on_shutdown=True)
    try:
        await entered.wait()
        assert cancel_shutdown_runs() == {task}
        await checkpoint.wait()
        asyncio.get_running_loop().call_soon(release.set)
        await drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True)
        assert finished.is_set() and task.cancelled() and task.cancelling() == 1
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_shutdown_cancels_late_registrations_and_waits_for_short_finishers(monkeypatch):
    from app import run_resume
    from app.run_service import _track_inflight, drain_inflight_runs

    monkeypatch.setattr(run_resume, "_shutting_down", False)
    run_resume.mark_shutting_down()
    started = []

    async def workspace():
        started.append("workspace")
        await asyncio.Future()

    async def projection():
        started.append("projection")

    owners = [asyncio.create_task(workspace()) for _ in range(2)]
    short = asyncio.create_task(projection())
    try:
        for owner in owners:
            _track_inflight(owner, cancel_on_shutdown=True)
        _track_inflight(short)
        assert all(owner.cancelling() == 1 for owner in owners)
        result = await drain_inflight_runs(timeout_s=45, cancel_shutdown_tasks=True)
        assert all(owner.cancelled() for owner in owners)
        assert started == ["projection"] and not short.cancelled()
        assert result == {"waited": 3, "remaining": 0, "timed_out": 0}
    finally:
        for task in [*owners, short]:
            task.cancel()
        await asyncio.gather(*owners, short, return_exceptions=True)


if __name__ == "__main__":
    _serve(int(sys.argv[1]), Path(sys.argv[2]))
