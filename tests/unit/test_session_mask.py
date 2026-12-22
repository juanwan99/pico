"""edu-core#11313: login values typed into a page are masked."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import pi_runner.app as runner_app
import pytest
from pi_runner.policy import WorkspaceKey
from pi_runner.session_mask import mask_sessions
from test_runner_queue import TOKEN, A, _start, wired  # noqa: F401

PASSWORD = 'k7"Pw9'
ASK = f"登录练习站，密码 {PASSWORD}"


def _entry(eid: str, **message: Any) -> dict[str, Any]:
    return {"type": "message", "id": eid, "parentId": None, "message": message}


def _lines(*entries: dict[str, Any]) -> bytes:
    # The way Pi writes them: compact, Chinese as is.
    return b"".join(
        json.dumps(e, ensure_ascii=False, separators=(",", ":")).encode() + b"\n" for e in entries
    )


def _history(secret: str) -> list[dict[str, Any]]:
    reasoning = {
        "type": "reasoning", "id": PASSWORD, "encrypted_content": f"x{PASSWORD}",
        "summary": [{"type": "summary_text", "text": f"密码是 {secret}"}],
    }
    return [
        _entry("u1", role="user", content=f"登录练习站，密码 {secret}"),
        _entry("u2", role="user", content=[
            {"type": "text", "text": f"密码 {secret}"},
            {"type": "image", "data": f"QUJD{PASSWORD}", "mimeType": "image/png"},
        ]),
        _entry(
            "a1", role="assistant", model=PASSWORD,
            content=[
                {"type": "thinking", "thinking": f"用 {secret}", "thinkingSignature": json.dumps(reasoning)},
                {"type": "thinking", "thinking": secret, "thinkingSignature": "reasoning_content"},
                {"type": "toolCall", "id": PASSWORD, "name": "sandbox_browser_fill_form",
                 "arguments": {"fields": [{"ref": "e2", "value": secret}]}},
            ],
        ),
        _entry(
            "t1", role="toolResult", toolCallId=PASSWORD, toolName="ask_user",
            content=[{"type": "text", "text": secret}], details={"answer": secret, "artifact_id": "a-1"},
        ),
        {"type": "compaction", "id": "c1", "firstKeptEntryId": PASSWORD, "summary": f"老师给了 {secret}"},
    ]


def test_masks_what_was_said_and_nothing_else(tmp_path: Path) -> None:
    other = _lines(_entry("u0", role="user", content="第 7 行填 90 分"))
    half = '{"type":"message","message":{"content":"密码 Pw9x'.encode()
    session = tmp_path / ".pico" / "session"
    seed = tmp_path / ".pico" / "agent" / "seed"
    outside = tmp_path / "outside.jsonl"
    for folder in (session, seed):
        folder.mkdir(parents=True)
        (folder / "pico.jsonl").write_bytes(other + _lines(*_history(PASSWORD)))
    (session / "half.jsonl").write_bytes(other + half)
    (session / "notes.txt").write_text(ASK)
    outside.write_text(ASK)
    (session / "link.jsonl").symlink_to(outside)
    os.chmod(session / "pico.jsonl", 0o640)

    assert mask_sessions(tmp_path, {PASSWORD, "Pw9x"}) == 3

    for folder in (session, seed):
        first, *rest = (folder / "pico.jsonl").read_bytes().splitlines(keepends=True)
        assert first == other
        assert [json.loads(line) for line in rest] == _history("***")
    assert (session / "half.jsonl").read_bytes() == other + half.replace(b"Pw9x", b"***")
    assert (session / "notes.txt").read_text() == outside.read_text() == ASK
    assert (session / "pico.jsonl").stat().st_mode & 0o777 == 0o640
    assert not list(tmp_path.rglob("*.tmp"))
    assert mask_sessions(tmp_path, {PASSWORD, "Pw9x"}) == 0
    assert mask_sessions(tmp_path / "gone", {PASSWORD}) == 0


# --- pi-runner: the workspace is masked before anyone else can open it ----------------


@pytest.mark.parametrize("how", ["typed-in-box", "typed-before-box", "file-too-big"])
def test_runner_masks_when_the_box_ends_on_its_own(wired, monkeypatch, caplog, how) -> None:  # noqa: F811
    runner, client = wired
    key = WorkspaceKey.parse(A, "e" * 32, "1" * 32)
    saved = key.workspace_dir(runner.settings.workspace_root) / ".pico" / "session" / "pico.jsonl"
    busy_while_masking = []

    def mask(ws: Path, values: set[str]) -> int:
        busy_while_masking.append(runner.busy(key))
        return mask_sessions(ws, values)

    monkeypatch.setattr(runner_app, "mask_sessions", mask)
    if how == "file-too-big":
        monkeypatch.setattr("pi_runner.session_mask.MAX_SESSION_FILE", 10)
    start = json.loads(_start("r1", A, "1"))
    if how == "typed-before-box":
        start["mask"] = [PASSWORD]
    with client.websocket_connect("/v1/session", headers={"x-pico-runner-token": TOKEN}) as box:
        box.send_text(json.dumps(start))
        assert json.loads(box.receive_text())["type"] == "ready"
        saved.write_bytes(_lines(_entry("u1", role="user", content=ASK)))
        if how != "typed-before-box":
            box.send_text(json.dumps({"type": "mask", "values": [PASSWORD]}))
        # No "close" frame: Pi answers one line and exits.
        box.send_text(json.dumps({"type": "in", "line": "go"}))
        while json.loads(box.receive_text())["type"] != "exit":
            pass
        deadline = time.monotonic() + 5
        while runner.sessions and time.monotonic() < deadline:
            time.sleep(0.02)
    assert not runner.sessions
    assert busy_while_masking == [True]
    failed = how == "file-too-big"
    assert (PASSWORD in json.loads(saved.read_text())["message"]["content"]) is failed
    assert ("ws session mask failed run=r1" in caplog.text) is failed
    assert PASSWORD not in caplog.text


@pytest.mark.asyncio
async def test_a_client_that_leaves_while_the_box_starts_is_masked_too(wired, monkeypatch) -> None:  # noqa: F811
    runner, _ = wired
    loop, seed_files = asyncio.get_running_loop(), runner.seed_files

    def seed_then_leave(ws: Path, files: dict[str, str]) -> None:
        seed_files(ws, files)
        loop.call_soon_threadsafe(started.cancel)

    monkeypatch.setattr(runner, "seed_files", seed_then_leave)
    seed = ".pico/agent/seed/pico.jsonl"
    spec = json.loads(_start("r1", A, "1")) | {
        "mask": [PASSWORD], "files": {seed: _lines(_entry("u1", role="user", content=ASK)).decode()},
    }
    started = asyncio.create_task(runner.start(spec))
    with pytest.raises(asyncio.CancelledError):
        await started
    assert not runner.sessions
    ws = WorkspaceKey.parse(A, "e" * 32, "1" * 32).workspace_dir(runner.settings.workspace_root)
    assert json.loads((ws / seed).read_text())["message"]["content"] == "登录练习站，密码 ***"
