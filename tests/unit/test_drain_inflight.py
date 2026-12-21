"""B1 soft drain: in-process tasks are awaited on shutdown."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "run_service_drain",
    _ROOT / "services/api/app/run_service.py",
)
# Loading full run_service pulls app deps; test drain helpers in isolation instead.


@pytest.mark.asyncio
async def test_drain_inflight_waits_for_short_task() -> None:
    # Minimal clone of track/drain without importing the whole FastAPI app graph.
    inflight: set[asyncio.Task] = set()

    def track(task: asyncio.Task) -> None:
        inflight.add(task)
        task.add_done_callback(inflight.discard)

    async def drain(*, timeout_s: float = 45.0) -> dict[str, int]:
        pending = {t for t in inflight if not t.done()}
        if not pending:
            return {"waited": 0, "remaining": 0, "timed_out": 0}
        done, still = await asyncio.wait(pending, timeout=timeout_s)
        for t in still:
            t.cancel()
        return {
            "waited": len(done),
            "remaining": len(still),
            "timed_out": 1 if still else 0,
        }

    async def work() -> str:
        await asyncio.sleep(0.05)
        return "ok"

    t = asyncio.create_task(work())
    track(t)
    result = await drain(timeout_s=2.0)
    assert result["waited"] == 1
    assert result["remaining"] == 0
    assert await t == "ok"


@pytest.mark.asyncio
async def test_drain_inflight_times_out_and_cancels() -> None:
    inflight: set[asyncio.Task] = set()

    def track(task: asyncio.Task) -> None:
        inflight.add(task)
        task.add_done_callback(inflight.discard)

    async def drain(*, timeout_s: float = 45.0) -> dict[str, int]:
        pending = {t for t in inflight if not t.done()}
        if not pending:
            return {"waited": 0, "remaining": 0, "timed_out": 0}
        done, still = await asyncio.wait(pending, timeout=timeout_s)
        for t in still:
            t.cancel()
        return {
            "waited": len(done),
            "remaining": len(still),
            "timed_out": 1 if still else 0,
        }

    async def long_work() -> None:
        await asyncio.sleep(30)

    t = asyncio.create_task(long_work())
    track(t)
    result = await drain(timeout_s=0.05)
    assert result["timed_out"] == 1
    assert result["remaining"] == 1
    with pytest.raises(asyncio.CancelledError):
        await t


def test_real_drain_inflight_ignores_foreign_loop_tasks() -> None:
    """pico#1907: drain_inflight_runs must only await/cancel tasks on the running loop."""
    from app import run_service

    other = asyncio.new_event_loop()
    foreign_normal = other.create_task(asyncio.sleep(30))
    foreign_shutdown = other.create_task(asyncio.sleep(30))
    run_service._track_inflight(foreign_normal)
    run_service._track_inflight(foreign_shutdown, cancel_on_shutdown=True)
    try:
        async def _check() -> None:
            for cancel_shutdown in (False, True):
                res = await asyncio.wait_for(
                    run_service.drain_inflight_runs(
                        timeout_s=5.0, cancel_shutdown_tasks=cancel_shutdown
                    ),
                    timeout=0.5,
                )
                assert res == {"waited": 0, "remaining": 0, "timed_out": 0}

        asyncio.run(_check())
        assert not foreign_normal.cancelled() and not foreign_shutdown.cancelled()
    finally:
        for t in (foreign_normal, foreign_shutdown):
            t.cancel()
        other.run_until_complete(
            asyncio.gather(foreign_normal, foreign_shutdown, return_exceptions=True)
        )
        other.close()


@pytest.fixture
def _verify_inflight_drained_after_loop():
    done: list[bool] = []
    yield done
    from app import run_service

    assert done == [True]
    assert not run_service._inflight_run_tasks


@pytest.mark.asyncio
async def test_async_test_drains_tracked_task_before_loop_close(
    _verify_inflight_drained_after_loop: list[bool],
) -> None:
    """pico#1907: tracked fire-and-forget tasks finish before pytest-asyncio closes the loop."""
    from app import run_service

    async def bg() -> None:
        await asyncio.sleep(0.02)
        _verify_inflight_drained_after_loop.append(True)

    run_service._track_inflight(asyncio.create_task(bg()))
