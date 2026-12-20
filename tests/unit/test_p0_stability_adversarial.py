"""Adversarial tests for PICO-P0-STABILITY r4 (client lifecycle & queue tail-frame reserve)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services" / "orchestrator"))
from pico_orchestrator.true_pi import runner as tp_runner


def _make_transport() -> tp_runner.RunnerTransport:
    key = tp_runner.WorkspaceKey.for_run(school_id="s1", membership_id="m1", conversation_id="c1", run_id="r1")
    spec = tp_runner.RunnerSpec(key=key, llm_upstream="http://127.0.0.1:9999/v1", llm_key="k", attachments=[("a.txt", b"1"), ("b.txt", b"2")])
    return tp_runner.RunnerTransport(runner=spec, session_dir=Path("/tmp/pico-p0-unused"), tool_url="http://127.0.0.1:9999/t", tool_token="tok", run_id="r1")


def _patch_clock(period: int, time_fn: object, wait_for_fn: object):
    return mock.patch.dict(os.environ, {tp_runner.RUNNER_QUEUE_WAIT_ENV: str(period)}), mock.patch.object(
        tp_runner, "asyncio", SimpleNamespace(get_running_loop=lambda: SimpleNamespace(time=time_fn), wait_for=wait_for_fn)
    )


class P0StabilityAdversarialTest(unittest.IsolatedAsyncioTestCase):
    def test_runner_timeout_constants(self) -> None:
        self.assertEqual((tp_runner.RUNNER_FRAME_TIMEOUT_S, tp_runner.RUNNER_HTTP_TIMEOUT.connect, tp_runner.RUNNER_OUTPUTS_TIMEOUT.read), (60.0, 10.0, 60.0))

    async def test_scoped_client_reuse_and_nested_scope(self) -> None:
        async with tp_runner.runner_http_client_scope() as outer:
            async with tp_runner._runner_http_client() as inner:
                self.assertIs(outer, inner)
            async with tp_runner.runner_http_client_scope() as nested:
                self.assertIs(outer, nested)
            self.assertFalse(outer.is_closed)
        self.assertTrue(outer.is_closed and tp_runner._SCOPED_HTTP_CLIENT.get() is None)

    async def test_scoped_client_isolated_across_concurrent_tasks(self) -> None:
        seen, g, r1, r2 = [], asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def worker(ready: asyncio.Event) -> None:
            async with tp_runner.runner_http_client_scope() as c:
                seen.append(c)
                ready.set()
                await g.wait()
        t1, t2 = asyncio.create_task(worker(r1)), asyncio.create_task(worker(r2))
        await asyncio.gather(r1.wait(), r2.wait())
        self.assertEqual((len(seen), seen[0] is not seen[1]), (2, True))
        g.set()
        await asyncio.gather(t1, t2)
        self.assertTrue(all(c.is_closed for c in seen) and tp_runner._SCOPED_HTTP_CLIENT.get() is None)

    def test_four_loops_close_all_clients_no_residue(self) -> None:
        loops, clients = [asyncio.new_event_loop() for _ in range(4)], []
        async def use_scope() -> httpx.AsyncClient:
            async with tp_runner.runner_http_client_scope() as c1:
                async with tp_runner._runner_http_client() as c2:
                    self.assertIs(c1, c2)
                return c1
        for loop in loops:
            clients.append(loop.run_until_complete(use_scope()))
            self.assertIsNone(tp_runner._SCOPED_HTTP_CLIENT.get())
            loop.close()
        self.assertEqual(sum(x.is_closed() for x in loops), 4)
        self.assertTrue(all(c.is_closed for c in clients) and not hasattr(tp_runner, "_HTTP_CLIENTS"))

    async def test_scoped_client_closed_on_exception_and_cancellation(self) -> None:
        captured: list[httpx.AsyncClient] = []
        with self.assertRaisesRegex(RuntimeError, "boom"):
            async with tp_runner.runner_http_client_scope() as c:
                captured.append(c)
                raise RuntimeError("boom")
        entered = asyncio.Event()
        async def cancellable() -> None:
            async with tp_runner.runner_http_client_scope() as c:
                captured.append(c)
                entered.set()
                await asyncio.sleep(60.0)
        task = asyncio.create_task(cancellable())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(all(c.is_closed for c in captured) and tp_runner._SCOPED_HTTP_CLIENT.get() is None)

    async def test_unscoped_client_closes_and_rejects_stale_loop(self) -> None:
        async with tp_runner._runner_http_client() as transient:
            self.assertFalse(transient.is_closed)
        self.assertTrue(transient.is_closed)
        other = asyncio.new_event_loop()
        other.close()
        stale = httpx.AsyncClient(timeout=tp_runner.RUNNER_HTTP_TIMEOUT, trust_env=False)
        token = tp_runner._SCOPED_HTTP_CLIENT.set(tp_runner._ScopedHttpClient(stale, weakref.ref(other)))
        try:
            async with tp_runner._runner_http_client() as fresh:
                self.assertIsNot(fresh, stale)
            self.assertTrue(fresh.is_closed)
        finally:
            tp_runner._SCOPED_HTTP_CLIENT.reset(token)
            await stale.aclose()

    async def test_upload_attachments_and_await_ready_paths(self) -> None:
        transport, used, timeouts = _make_transport(), [], []
        async def fake_put(client: httpx.AsyncClient, *_a: object, **_kw: object) -> httpx.Response:
            used.append(client)
            return httpx.Response(200)
        with mock.patch.object(tp_runner, "_put_workspace_file", side_effect=fake_put):
            await transport.upload_attachments()
        self.assertEqual((len(used), used[0] is used[1], used[0].is_closed), (2, True, True))
        async def fake_wait_for(coro: object, timeout: float) -> object:
            timeouts.append(timeout)
            return await coro  # type: ignore[misc]
        async def fake_recv() -> str:
            return json.dumps({"type": "ready"})
        transport._ws = SimpleNamespace(recv=fake_recv)
        with mock.patch.dict(os.environ, {tp_runner.RUNNER_QUEUE_WAIT_ENV: "10"}), mock.patch.object(tp_runner.asyncio, "wait_for", side_effect=fake_wait_for):
            self.assertEqual((await transport._await_ready())["type"], "ready")
        self.assertEqual(timeouts, [tp_runner.RUNNER_FRAME_TIMEOUT_S])

    async def test_await_ready_preserves_server_runner_busy_and_bounds(self) -> None:
        receiver = SimpleNamespace(_ws=SimpleNamespace(recv=lambda: None), on_queued=None)
        for period in (1200, 10):
            clock, last = [0.0], []
            incoming = [(t + 0.2, {"type": "queued", "ahead": 1}) for t in range(0, period, 16)] + [(period + 0.2, {"type": "error", "code": "runner.busy", "message": "busy"})]
            async def wf(_c: object, timeout: float, _clk=clock, _inc=incoming, _last=last) -> str:
                at, frame = _inc.pop(0)
                _last[:] = [round(_clk[0], 3), round(timeout, 3), at]
                if at - _clk[0] > timeout:
                    raise TimeoutError
                _clk[0] = at
                return json.dumps(frame)
            p_env, p_aio = _patch_clock(period, lambda _clk=clock: _clk[0], wf)
            with p_env, p_aio:
                frame = await tp_runner.RunnerTransport._await_ready(receiver)  # type: ignore[arg-type]
            self.assertEqual((frame["code"], last[1]), ("runner.busy", tp_runner.RUNNER_FRAME_TIMEOUT_S))
        seen: list[float] = []
        async def silent(_c: object, timeout: float) -> str:
            seen.append(timeout)
            raise TimeoutError
        p_env, p_aio = _patch_clock(1200, lambda: 0.0, silent)
        with p_env, p_aio, self.assertRaises(TimeoutError):
            await tp_runner.RunnerTransport._await_ready(receiver)  # type: ignore[arg-type]
        self.assertEqual(seen, [tp_runner.RUNNER_FRAME_TIMEOUT_S])
        hb = [0.0]
        async def beat(_c: object, timeout: float) -> str:
            self.assertLessEqual(timeout, tp_runner.RUNNER_FRAME_TIMEOUT_S)
            hb[0] += 16.0
            return json.dumps({"type": "queued", "ahead": 1})
        p_env, p_aio = _patch_clock(30, lambda: hb[0], beat)
        with p_env, p_aio, self.assertRaisesRegex(tp_runner.TruePiClientError, "runner queue timed out"):
            await tp_runner.RunnerTransport._await_ready(receiver)  # type: ignore[arg-type]
        self.assertGreaterEqual(hb[0], 90.0)


if __name__ == "__main__":
    unittest.main()
