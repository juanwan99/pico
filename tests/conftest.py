"""Repo-wide test defaults.

Office scripts run in-process during tests (``PICO_OFFICE_URL=embedded``) so the
same ``run_office_job`` code path is exercised without the pico-office container.
Production compose pins the unix socket instead; never ship "embedded".
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

# Ops scripts import their sibling helpers (scripts/probe_key.py) as when run directly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

os.environ.setdefault("PICO_OFFICE_URL", "embedded")


@pytest.fixture
def unlimited_school(monkeypatch):
    """Offline proxy chat tests have no school server."""
    async def allowance(principal, path):
        assert path == "/v1/pico/membership/allowance"
        return {"allowance_tokens_today": None}

    monkeypatch.setattr("app.edu_school._edu_get", allowance)


@pytest.fixture(autouse=True)
def _empty_json_only_replay():
    """#1204: a replayed answer from one test must not leak into the next."""
    try:
        from app import json_only_replay
    except ImportError:
        yield
        return
    json_only_replay.clear()
    yield
    json_only_replay.clear()


@pytest.fixture(autouse=True)
def _no_model_marked_down():
    """#1261: a model one test marked down must not reorder the next test's brain."""
    try:
        from pico_orchestrator import brain_ha
    except ImportError:
        yield
        return
    brain_ha._down_until.clear()
    yield
    brain_ha._down_until.clear()


@pytest.fixture(autouse=True)
def _fresh_upstream_door():
    """pico#1271: budgets, key slots and counters are per test (slots bind to a loop).

    The 2 s / 6 s retry pause is off here; ``test_upstream`` asserts it on its own.
    """
    try:
        from pico_orchestrator import provider, upstream
    except ImportError:
        yield
        return
    upstream.reset()
    provider._CLIENTS.clear()
    pause = upstream.RETRY_BACKOFF_S
    upstream.RETRY_BACKOFF_S = (0.0,)
    yield
    upstream.RETRY_BACKOFF_S = pause
    upstream.reset()
    provider._CLIENTS.clear()


@pytest.fixture(autouse=True)
def _not_shutting_down():
    """pico#1594: one test's app shutdown must not cancel the next test's runs."""
    try:
        from app import run_resume
    except ImportError:
        yield
        return
    run_resume._shutting_down = False
    yield
    run_resume._shutting_down = False


def _drain_loop_inflight(loop: asyncio.AbstractEventLoop) -> None:
    if loop.is_closed():
        return
    run_service = sys.modules.get("app.run_service")
    if run_service is None:
        return

    def _loop_tasks() -> set[asyncio.Task]:
        return {
            t
            for t in (run_service._inflight_run_tasks | run_service._cancel_on_shutdown_tasks)
            if not t.done() and t.get_loop() is loop
        }

    if not _loop_tasks():
        return

    async def _drain() -> None:
        deadline = loop.time() + 5.0
        while pending := _loop_tasks():
            remaining = deadline - loop.time()
            if remaining <= 0:
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                return
            shutdown = {t for t in pending if t in run_service._cancel_on_shutdown_tasks}
            if shutdown:
                for t in shutdown:
                    t.cancel()
                await asyncio.gather(*shutdown, return_exceptions=True)
                continue
            _, still = await asyncio.wait(pending, timeout=remaining)
            if still:
                for t in still:
                    t.cancel()
                await asyncio.gather(*still, return_exceptions=True)
                return

    loop.run_until_complete(_drain())


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef):
    """pico#1907: drain tracked background tasks before pytest-asyncio closes the loop."""
    outcome = yield
    if outcome.excinfo is not None or "event_loop" not in fixturedef.argname:
        return
    loop = outcome.get_result()
    if isinstance(loop, asyncio.AbstractEventLoop):
        fixturedef.addfinalizer(lambda: _drain_loop_inflight(loop))


@pytest.fixture(autouse=True)
def _no_leaked_inflight_tasks():
    """pico#1907: never let a closed-loop tracked task survive into the next test."""
    yield
    run_service = sys.modules.get("app.run_service")
    if run_service is None:
        return
    leaked = [
        t
        for t in (run_service._inflight_run_tasks | run_service._cancel_on_shutdown_tasks)
        if not t.done()
    ]
    if not leaked:
        return
    for t in leaked:
        run_service._inflight_run_tasks.discard(t)
        run_service._cancel_on_shutdown_tasks.discard(t)
        if not t.get_loop().is_closed():
            t.cancel()
    raise AssertionError(f"test leaked {len(leaked)} tracked inflight task(s): {leaked!r}")
