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

    async def _start_runner_server(self, requests_seen: list[tuple[str, int]]) -> asyncio.Server:
        outputs_json = json.dumps({
            "files": [
                {"path": "outputs/first.txt", "sha256": "s1", "mtime": 100.0, "size": 1},
                {"path": "outputs/second.txt", "sha256": "s2", "mtime": 100.0, "size": 1},
            ]
        }).encode()

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            peer = writer.get_extra_info("peername")[1]
            try:
                while True:
                    head = await reader.readuntil(b"\r\n\r\n")
                    lines = head.decode().split("\r\n")
                    target = lines[0].split(" ")[1]
                    length = next(
                        (int(x.split(":", 1)[1]) for x in lines[1:] if x.lower().startswith("content-length:")),
                        0,
                    )
                    if length:
                        await reader.readexactly(length)
                    requests_seen.append((target, peer))
                    body = outputs_json if target.endswith("/outputs?idle_only=true") else b"ok"
                    resp = (
                        f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
                        "Connection: keep-alive\r\n\r\n"
                    ).encode() + body
                    writer.write(resp)
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionResetError):  # swallow-ok: test peer closed keep-alive socket
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        return await asyncio.start_server(handle, "127.0.0.1", 0)

    async def test_default_scope_isolates_single_workspace_requests(self) -> None:
        requests_seen: list[tuple[str, int]] = []
        clients: list[httpx.AsyncClient] = []
        send = httpx.AsyncClient.send

        async def spy_send(client, request, **kwargs):
            clients.append(client)
            return await send(client, request, **kwargs)

        keys = [tp_runner.WorkspaceKey("s1", m, f"conv-{m}") for m in ("b", "a")]
        entries = {
            f"run-{key.member}": SimpleNamespace(run_id=f"run-{key.member}", workspace_key=key)
            for key in keys
        }
        async with await self._start_runner_server(requests_seen) as server:
            base_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with (
                mock.patch.dict(os.environ, {tp_runner.RUNNER_URL_ENV: base_url}),
                mock.patch.object(tp_runner, "proxy_entry", side_effect=entries.get),
                mock.patch.object(httpx.AsyncClient, "send", spy_send),
            ):
                async with tp_runner.runner_http_client_scope() as outer:
                    closed = []
                    for run_id in entries:
                        result = {"artifact_id": run_id}
                        await tp_runner.attach_generated_image_path(run_id, result, "png", b"img")
                        self.assertIn("workspace_path", result)
                        closed.append(clients[-1].is_closed)
                    for key in keys:
                        await tp_runner.fetch_output(key, "outputs/first.txt")
                        closed.append(clients[-1].is_closed)
                    for key in keys:
                        await tp_runner.list_outputs(key)
                        closed.append(clients[-1].is_closed)
                    self.assertFalse(outer.is_closed)
                    self.assertEqual(len({peer for _, peer in requests_seen}), 6)
                    self.assertEqual(len(set(clients)), 6)
                    self.assertNotIn(outer, clients)
                    self.assertEqual(closed, [True] * 6)
                self.assertTrue(outer.is_closed)

    async def test_nested_and_child_batches_do_not_share_outer_scope(self) -> None:
        """Concurrent uploads inside land_outputs keep separate clients & TCP connections."""
        requests_seen: list[tuple[str, int]] = []
        server = await self._start_runner_server(requests_seen)
        port = server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        key_c = tp_runner.WorkspaceKey("s1", "c", "conv-c")
        t_a = tp_runner.RunnerTransport(
            runner=tp_runner.RunnerSpec(
                key=tp_runner.WorkspaceKey("s1", "a", "conv-a"),
                llm_upstream=base_url,
                llm_key="k",
                attachments=[("a1.txt", b"1"), ("a2.txt", b"2")],
            ),
            session_dir=Path("/tmp/pico-p0-unused"),
            tool_url=base_url,
            tool_token="tok",
            run_id="run-a",
        )
        t_b = tp_runner.RunnerTransport(
            runner=tp_runner.RunnerSpec(
                key=tp_runner.WorkspaceKey("s1", "b", "conv-b"),
                llm_upstream=base_url,
                llm_key="k",
                attachments=[("b1.txt", b"1"), ("b2.txt", b"2")],
            ),
            session_dir=Path("/tmp/pico-p0-unused"),
            tool_url=base_url,
            tool_token="tok",
            run_id="run-b",
        )
        seen_clients: dict[str, list[httpx.AsyncClient]] = {"a": [], "b": [], "c": []}
        closed_on_return: dict[str, bool] = {}
        outer_open_after_ab: list[bool] = []
        turn_b1, turn_a2, turn_b2 = asyncio.Event(), asyncio.Event(), asyncio.Event()
        orig_put = tp_runner._put_workspace_file

        async def spy_put(client: httpx.AsyncClient, key: tp_runner.WorkspaceKey, path: str, *args: object, **kwargs: object):
            if path.endswith("b1.txt"):
                await turn_b1.wait()
            elif path.endswith("a2.txt"):
                await turn_a2.wait()
            elif path.endswith("b2.txt"):
                await turn_b2.wait()
            seen_clients[key.member].append(client)
            resp = await orig_put(client, key, path, *args, **kwargs)  # type: ignore[arg-type]
            if path.endswith("a1.txt"):
                turn_b1.set()
            elif path.endswith("b1.txt"):
                turn_a2.set()
            elif path.endswith("a2.txt"):
                turn_b2.set()
            return resp

        class Store:
            def __init__(self) -> None:
                self.calls = 0

            async def write(self, _principal: object, *, title: str, content: bytes, kind: str) -> dict[str, str]:
                self.calls += 1
                if self.calls == 1:
                    outer = tp_runner._SCOPED_HTTP_CLIENT.get()
                    assert outer is not None
                    seen_clients["c"].append(outer.client)

                    async def run_batch(label: str, transport: tp_runner.RunnerTransport) -> None:
                        await transport.upload_attachments()
                        closed_on_return[label] = seen_clients[label][-1].is_closed

                    await asyncio.gather(run_batch("a", t_a), run_batch("b", t_b))
                    outer_open_after_ab.append(not outer.client.is_closed)
                return {"artifact_id": f"art-{self.calls}"}

        env = {tp_runner.RUNNER_URL_ENV: base_url, tp_runner.RUNNER_TOKEN_ENV: "tok"}
        try:
            with mock.patch.dict(os.environ, env), mock.patch.object(tp_runner, "_put_workspace_file", side_effect=spy_put):
                results = await tp_runner.land_outputs(
                    key=key_c, before={}, since=0.0, artifact_store=Store(), principal=None,
                )
        finally:
            server.close()
            await server.wait_closed()

        self.assertEqual(len(results), 2)
        self.assertEqual(len(seen_clients["a"]), 2)
        self.assertEqual(len(seen_clients["b"]), 2)
        self.assertIs(seen_clients["a"][0], seen_clients["a"][1])
        self.assertIs(seen_clients["b"][0], seen_clients["b"][1])
        c_client, a_client, b_client = seen_clients["c"][0], seen_clients["a"][0], seen_clients["b"][0]
        self.assertEqual(len({id(c_client), id(a_client), id(b_client)}), 3)
        self.assertEqual(closed_on_return, {"a": True, "b": True})
        self.assertEqual(outer_open_after_ab, [True])
        self.assertTrue(c_client.is_closed and tp_runner._SCOPED_HTTP_CLIENT.get() is None)
        ports = {
            tag: {peer for path, peer in requests_seen if f"/{tag}/" in path}
            for tag in ("a", "b", "c")
        }
        self.assertEqual([len(ports[t]) for t in ("a", "b", "c")], [1, 1, 1])
        self.assertEqual(len(ports["a"] | ports["b"] | ports["c"]), 3)

    async def test_child_task_unscoped_and_same_task_other_batch_isolated(self) -> None:
        key_c = tp_runner.WorkspaceKey("s1", "c", "conv-c")
        key_a = tp_runner.WorkspaceKey("s1", "a", "conv-a")
        async with tp_runner.runner_http_client_scope(owner_key=f"outputs:{key_c.path()}") as outer:
            async def child_unscoped() -> httpx.AsyncClient:
                async with tp_runner._runner_http_client() as c:
                    self.assertIsNot(c, outer)
                    return c

            async def child_scoped() -> httpx.AsyncClient:
                async with tp_runner.runner_http_client_scope(owner_key=f"outputs:{key_c.path()}") as c:
                    self.assertIsNot(c, outer)
                    return c

            c_unscoped, c_scoped = await asyncio.gather(child_unscoped(), child_scoped())
            self.assertTrue(c_unscoped.is_closed and c_scoped.is_closed and not outer.is_closed)

            async with tp_runner._runner_http_client() as unowned_single:
                self.assertIsNot(unowned_single, outer)
            self.assertTrue(unowned_single.is_closed and not outer.is_closed)

            async with tp_runner._runner_http_client(owner_key=f"outputs:{key_a.path()}") as other_single:
                self.assertIsNot(other_single, outer)
            self.assertTrue(other_single.is_closed and not outer.is_closed)

            async with tp_runner._runner_http_client(owner_key=f"stage:{key_c.path()}") as stage_single:
                self.assertIsNot(stage_single, outer)
            self.assertTrue(stage_single.is_closed and not outer.is_closed)

            async with tp_runner.runner_http_client_scope(owner_key=f"upload:{key_a.path()}") as other_batch:
                self.assertIsNot(other_batch, outer)
            self.assertTrue(other_batch.is_closed and not outer.is_closed)

            async with tp_runner._runner_http_client(owner_key=f"outputs:{key_c.path()}") as same_batch:
                self.assertIs(same_batch, outer)
        self.assertTrue(outer.is_closed and tp_runner._SCOPED_HTTP_CLIENT.get() is None)

    async def test_land_outputs_accepts_str_key_with_isolated_scope(self) -> None:
        seen_outer: list[tp_runner._ScopedHttpClient] = []

        async def fake_list(key: object) -> dict[str, dict[str, object]]:
            self.assertEqual(key, "ws-a")
            scoped = tp_runner._SCOPED_HTTP_CLIENT.get()
            assert scoped is not None
            seen_outer.append(scoped)
            self.assertEqual(scoped.owner_key, "outputs:ws-a")
            async with tp_runner._runner_http_client(owner_key="outputs:ws-b") as other:
                self.assertIsNot(other, scoped.client)
            self.assertTrue(other.is_closed and not scoped.client.is_closed)
            return {"outputs/report.md": {"sha256": "h1", "mtime": 100.0, "size": 2}}

        async def fake_fetch(key: object, path: str) -> bytes:
            self.assertEqual((key, path), ("ws-a", "outputs/report.md"))
            return b"ok"

        class Store:
            async def write(self, _principal: object, *, title: str, content: bytes, kind: str) -> dict[str, str]:
                return {"artifact_id": "a1", "title": title, "kind": kind}

        with (
            mock.patch.object(tp_runner, "list_outputs", side_effect=fake_list),
            mock.patch.object(tp_runner, "fetch_output", side_effect=fake_fetch),
        ):
            results = await tp_runner.land_outputs(
                key="ws-a", before={}, since=0.0, artifact_store=Store(), principal=None,  # type: ignore[arg-type]
            )
        self.assertEqual(len(results), 1)
        self.assertTrue(seen_outer[0].client.is_closed and tp_runner._SCOPED_HTTP_CLIENT.get() is None)


if __name__ == "__main__":
    unittest.main()
