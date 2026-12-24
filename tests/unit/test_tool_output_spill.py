"""pico#1603: a big gateway tool result goes to the box, the model gets a
pointer back instead of the whole thing (the 50KB cutoff Pi's own tools
already use for bash/read; the model sees one-line JSON, so the 2000-line
cutoff never applies).

Delivery tools, control tools and the tools the host reads back by name
(the search tools' `sources`, the browser tools' session fields and
screenshot pixels) are exempt. A run
with no box (sidebar, legacy in-process spawn) passes everything through
unchanged. A box write failure never fails the tool call — the model just
gets told the full result could not be staged.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "api"))
sys.path.insert(0, str(ROOT / "services" / "orchestrator"))
sys.path.insert(0, str(ROOT / "services"))

from pi_runner.app import Runner as BoxRunner
from pi_runner.app import build_control_app
from pi_runner.policy import RunnerSettings
from pi_runner.policy import WorkspaceKey as BoxKey
from pico_orchestrator.gateway import AllowlistGateway, ToolSpec
from pico_orchestrator.true_pi import runner
from pico_orchestrator.true_pi.runner import ProxyEntry, WorkspaceKey
from pico_orchestrator.true_pi.tool_server import (
    SPILL_MAX_BYTES,
    ToolServer,
    _spill_large_result,
)


@dataclass
class Principal:
    school_id: str = "school-a"
    membership_id: str = "member-a"
    scopes: list[str] | None = None


class _FakeOk:
    def raise_for_status(self) -> None:
        return None


def _register(run_id: str, *, key: WorkspaceKey | None) -> None:
    runner.register_proxy(
        ProxyEntry(
            run_id=run_id,
            llm_token="t",
            llm_upstream="https://upstream.example",
            llm_key="k",
            tool_url="http://127.0.0.1:1",
            tool_token="tt",
            workspace_key=key,
        )
    )


def _unregister(run_id: str) -> None:
    runner.unregister_proxy(run_id)


# --- unit level: _spill_large_result ----------------------------------------


@pytest.mark.asyncio
async def test_small_result_is_never_spilled() -> None:
    run_id = "spill-small"
    _register(run_id, key=WorkspaceKey(school="s", member="m", conv="c"))
    try:
        result = {"content": [{"type": "text", "text": "ok"}]}
        out = await _spill_large_result(run_id, "workspace_read_file", result)
        assert out is result
    finally:
        _unregister(run_id)


@pytest.mark.asyncio
async def test_big_result_spills_and_the_box_file_matches_the_full_text_byte_for_byte() -> None:
    run_id = "spill-big"
    _register(run_id, key=WorkspaceKey(school="s", member="m", conv="c"))
    written: list[tuple[str, str, bytes, str | None]] = []

    async def fake_put(client: Any, key: WorkspaceKey, path: str, data: bytes, *, run_id: str | None = None):
        written.append((key.path(), path, data, run_id))
        return _FakeOk()

    orig = runner._put_workspace_file
    runner._put_workspace_file = fake_put  # type: ignore[assignment]
    try:
        result = {"artifact": {"title": "big.txt", "content": "字" * 200_000}}
        full_text = json.dumps(result, ensure_ascii=False)
        assert len(full_text.encode("utf-8")) > SPILL_MAX_BYTES
        out = await _spill_large_result(run_id, "workspace_read_file", result)
        assert out["truncated"] is True
        assert out["content"].startswith(full_text[:4096])
        assert full_text[-2048:] in out["content"]
        assert "完整结果在" in out["content"]
        # The box file is one-line JSON: Pi's read cannot page a 50KB+ line,
        # so the pointer must not send the model there.
        assert "read 分不了段" in out["content"]
        assert "jq 或 python3" in out["content"]
        assert len(written) == 1
        key_path, rel_path, data, sent_run_id = written[0]
        assert key_path == "s/m/c"
        assert sent_run_id == run_id
        assert rel_path.startswith("work/generated/tool-output/workspace_read_file-")
        assert rel_path.endswith(".json")
        assert data.decode("utf-8") == full_text
        assert f"{runner.WS_ROOT}/{rel_path}" in out["content"]
    finally:
        runner._put_workspace_file = orig  # type: ignore[assignment]
        _unregister(run_id)


@pytest.mark.asyncio
async def test_same_content_same_path_different_content_different_path() -> None:
    run_id = "spill-hash"
    _register(run_id, key=WorkspaceKey(school="s", member="m", conv="c"))
    written: list[str] = []

    async def fake_put(client: Any, key: WorkspaceKey, path: str, data: bytes, *, run_id: str | None = None):
        written.append(path)
        return _FakeOk()

    orig = runner._put_workspace_file
    runner._put_workspace_file = fake_put  # type: ignore[assignment]
    try:
        a = {"artifact": {"content": "a" * 100_000}}
        b = {"artifact": {"content": "b" * 100_000}}
        await _spill_large_result(run_id, "workspace_read_file", a)
        await _spill_large_result(run_id, "workspace_read_file", dict(a))
        await _spill_large_result(run_id, "workspace_read_file", b)
        assert written[0] == written[1]
        assert written[0] != written[2]
    finally:
        runner._put_workspace_file = orig  # type: ignore[assignment]
        _unregister(run_id)


@pytest.mark.asyncio
async def test_delivery_and_control_and_source_tools_are_exempt_even_when_huge() -> None:
    run_id = "spill-exempt"
    _register(run_id, key=WorkspaceKey(school="s", member="m", conv="c"))
    try:
        huge = {"content": "x" * 200_000}
        for name in (
            "workspace_write_file",
            "generate_diagram",
            "propose_page_mutation",
            "web_search",
            "web_fetch",
            "kb_search",
            "sandbox_browser_screenshot",
            "sandbox_browser_snapshot",
            "sandbox_browser_page_file",
        ):
            out = await _spill_large_result(run_id, name, huge)
            assert out is huge, name
    finally:
        _unregister(run_id)


@pytest.mark.asyncio
async def test_a_run_with_no_box_passes_through_unspilled() -> None:
    huge = {"content": "x" * 200_000}
    out = await _spill_large_result("spill-no-such-run", "workspace_read_file", huge)
    assert out is huge


@pytest.mark.asyncio
async def test_write_failure_falls_back_to_head_tail_with_a_reason_and_still_counts_as_success() -> None:
    run_id = "spill-write-fail"
    _register(run_id, key=WorkspaceKey(school="s", member="m", conv="c"))

    async def boom(client: Any, key: WorkspaceKey, path: str, data: bytes, *, run_id: str | None = None):
        raise httpx.ConnectError("box unreachable")

    orig = runner._put_workspace_file
    runner._put_workspace_file = boom  # type: ignore[assignment]
    try:
        result = {"artifact": {"content": "y" * 200_000}}
        out = await _spill_large_result(run_id, "workspace_read_file", result)
        assert out["truncated"] is True
        assert "完整结果在" not in out["content"]
        assert "没能放进工作区" in out["content"]
        assert out["content"].startswith(json.dumps(result, ensure_ascii=False)[:4096])
    finally:
        runner._put_workspace_file = orig  # type: ignore[assignment]
        _unregister(run_id)


@pytest.mark.asyncio
async def test_two_runs_spill_into_their_own_box_not_each_others() -> None:
    run_a, run_b = "spill-run-a", "spill-run-b"
    _register(run_a, key=WorkspaceKey(school="a", member="a", conv="a"))
    _register(run_b, key=WorkspaceKey(school="b", member="b", conv="b"))
    written: list[tuple[str, str, str | None]] = []

    async def fake_put(client: Any, key: WorkspaceKey, path: str, data: bytes, *, run_id: str | None = None):
        written.append((key.path(), path, run_id))
        return _FakeOk()

    orig = runner._put_workspace_file
    runner._put_workspace_file = fake_put  # type: ignore[assignment]
    try:
        same_content = {"artifact": {"content": "z" * 200_000}}
        await _spill_large_result(run_a, "workspace_read_file", dict(same_content))
        await _spill_large_result(run_b, "workspace_read_file", dict(same_content))
        assert len(written) == 2
        (key_a, path_a, rid_a), (key_b, path_b, rid_b) = written
        assert key_a == "a/a/a" and rid_a == run_a
        assert key_b == "b/b/b" and rid_b == run_b
        # Same content hashes to the same relative path, but under each run's
        # own box key — never the other run's.
        assert path_a == path_b
        assert key_a != key_b
    finally:
        runner._put_workspace_file = orig  # type: ignore[assignment]
        _unregister(run_a)
        _unregister(run_b)


@pytest.mark.asyncio
async def test_spill_lands_in_a_real_box_under_a_path_the_runner_takes_for_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real runner control app takes the write: a run may only write
    under the prefix the runner allows for run writes (pico#1614 round 6)."""
    token = "r" * 32
    school, member, conv = "a" * 32, "b" * 32, "c" * 32
    box = BoxRunner(RunnerSettings(token=token, workspace_root=tmp_path / "ws", min_free_mb=0))
    box_key = BoxKey.parse(school, member, conv)
    box.prepare_workspace(box_key, with_memory=False)
    run_id = "spill-real-box"
    box.sessions[run_id] = SimpleNamespace(key=box_key)
    app = build_control_app(box)
    real_put = runner._put_workspace_file

    async def via_box(client: Any, key: WorkspaceKey, path: str, data: bytes, *, run_id: str | None = None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as box_client:
            return await real_put(box_client, key, path, data, run_id=run_id)

    monkeypatch.setenv(runner.RUNNER_URL_ENV, "http://box")
    monkeypatch.setenv(runner.RUNNER_TOKEN_ENV, token)
    monkeypatch.setattr(runner, "_put_workspace_file", via_box)
    _register(run_id, key=WorkspaceKey(school=school, member=member, conv=conv))
    try:
        result = {"artifact": {"title": "big.txt", "content": "字" * 200_000}}
        out = await _spill_large_result(run_id, "workspace_read_file", result)
        assert "没能放进工作区" not in out["content"], out["content"][-200:]
        rel_path = out["content"].split(f"{runner.WS_ROOT}/", 1)[1].split("，", 1)[0]
        on_disk = box_key.workspace_dir(tmp_path / "ws") / rel_path
        assert on_disk.read_bytes() == json.dumps(result, ensure_ascii=False).encode("utf-8")
    finally:
        _unregister(run_id)


# --- integration level: the real ToolServer HTTP handler --------------------


async def _post(server: ToolServer, tool: str, arguments: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    body = json.dumps({"tool": tool, "arguments": arguments}).encode()
    req = (
        f"POST /v1/tool HTTP/1.1\r\n"
        f"Host: 127.0.0.1\r\n"
        f"Authorization: Bearer {server.token}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + body
    writer.write(req)
    await writer.drain()
    chunks: list[bytes] = []
    while True:
        chunk = await reader.read(1 << 16)
        if not chunk:
            break
        chunks.append(chunk)
    data = b"".join(chunks)
    writer.close()
    await writer.wait_closed()
    header, _, rest = data.partition(b"\r\n\r\n")
    status = int(header.split()[1])
    return status, json.loads(rest.decode() or "{}")


@pytest.mark.asyncio
async def test_reading_a_200k_char_file_through_the_real_server_returns_a_pointer() -> None:
    run_id = "spill-server-read"
    _register(run_id, key=WorkspaceKey(school="s1", member="m1", conv="c1"))
    written: list[tuple[str, bytes]] = []

    async def fake_put(client: Any, key: WorkspaceKey, path: str, data: bytes, *, run_id: str | None = None):
        written.append((path, data))
        return _FakeOk()

    orig = runner._put_workspace_file
    runner._put_workspace_file = fake_put  # type: ignore[assignment]

    async def read_file(_principal: Any, _args: dict[str, Any]) -> dict[str, Any]:
        return {"artifact": {"title": "big.txt", "kind": "file", "content": "字" * 200_000}}

    gw = AllowlistGateway()
    gw.register(ToolSpec(name="workspace_read_file", description="", handler=read_file))
    server = ToolServer(principal=Principal(), gateway=gw, run_id=run_id)
    await server.start()
    try:
        status, payload = await _post(server, "workspace_read_file", {"title": "big.txt"})
        assert status == 200
        result = payload["result"]
        assert result["truncated"] is True
        assert "完整结果在" in result["content"]
        assert len(written) == 1
        box_path, box_data = written[0]
        assert box_path.startswith("work/generated/tool-output/workspace_read_file-")
        # Byte-for-byte: what's on disk is the full result, not the trimmed pointer.
        full_text = json.dumps({"artifact": {"title": "big.txt", "kind": "file", "content": "字" * 200_000}}, ensure_ascii=False)
        assert box_data.decode("utf-8") == full_text
        # The ledger (trusted_results) kept the full, unspilled result.
        assert server.trusted_results[-1][1]["artifact"]["content"] == "字" * 200_000
    finally:
        runner._put_workspace_file = orig  # type: ignore[assignment]
        await server.stop()
        _unregister(run_id)


@pytest.mark.asyncio
async def test_a_huge_write_file_result_through_the_real_server_is_never_spilled() -> None:
    run_id = "spill-server-write"
    _register(run_id, key=WorkspaceKey(school="s2", member="m2", conv="c2"))
    calls: list[str] = []

    async def fake_put(*_a: Any, **_kw: Any):
        calls.append("called")
        return _FakeOk()

    orig = runner._put_workspace_file
    runner._put_workspace_file = fake_put  # type: ignore[assignment]

    async def write_file(_principal: Any, _args: dict[str, Any]) -> dict[str, Any]:
        return {"title": "a.md", "content": "f" * 200_000}

    gw = AllowlistGateway()
    gw.register(ToolSpec(name="workspace_write_file", description="", handler=write_file))
    server = ToolServer(principal=Principal(), gateway=gw, run_id=run_id)
    await server.start()
    try:
        status, payload = await _post(server, "workspace_write_file", {"title": "a.md", "content": "..."})
        assert status == 200
        result = payload["result"]
        assert "truncated" not in result
        assert result["content"] == "f" * 200_000
        assert calls == []
    finally:
        runner._put_workspace_file = orig  # type: ignore[assignment]
        await server.stop()
        _unregister(run_id)
