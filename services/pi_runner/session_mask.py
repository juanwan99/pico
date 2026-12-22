"""Login values typed into a page are masked as *** (edu-core#11313).

Call it only when no Pi has the files open.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Collection, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from pi_runner import fsafe

MASK = "***"
# Where Pi keeps a workspace's sessions: the live one, and the sidebar history it forked from.
WS_SESSION_DIRS = (".pico/session", ".pico/agent/seed")
MAX_SESSION_FILE = 64 * 1024 * 1024
# What was said or done. Everything else in an entry (roles, ids, links) must stay byte-exact.
_ENTRY_KEYS = ("summary", "content", "details", "data")
_MESSAGE_KEYS = ("details", "errorMessage")
_BLOCK_KEYS = ("text", "thinking", "arguments")
# Inside a stored reasoning item: the provider checks these when it gets them back.
_SEALED = frozenset({"id", "type", "data", "format", "signature", "encrypted_content"})


def mask_values(text: str, values: Collection[str]) -> str:
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, MASK)
    return text


def _deep(value: Any, values: Collection[str], skip: frozenset[str] = frozenset()) -> Any:
    if isinstance(value, str):
        return mask_values(value, values)
    if isinstance(value, list):
        return [_deep(v, values, skip) for v in value]
    if isinstance(value, dict):
        return {k: v if k in skip else _deep(v, values, skip) for k, v in value.items()}
    return value


def _content(content: Any, values: Collection[str]) -> Any:
    if not isinstance(content, list):
        return _deep(content, values)
    blocks = []
    for block in content:
        clean = {k: _deep(v, values) if k in _BLOCK_KEYS else v for k, v in block.items()}
        sealed = block.get("thinkingSignature") or ""
        if sealed.startswith(("{", "[")):
            item = json.loads(sealed)
            shown = _deep(item, values, _SEALED)
            if shown != item:
                clean["thinkingSignature"] = json.dumps(shown)
        blocks.append(clean)
    return blocks


def _mask_line(line: bytes, values: Collection[str]) -> bytes:
    try:
        entry = json.loads(line)
    except ValueError:
        # Pi was killed while writing it: no reader ever parses this half line.
        return mask_values(line.decode("utf-8", errors="surrogateescape"), values).encode(
            "utf-8", errors="surrogateescape"
        )
    clean = {
        k: _content(v, values) if k == "content" else _deep(v, values) if k in _ENTRY_KEYS else v
        for k, v in entry.items()
    }
    if message := entry.get("message"):
        clean["message"] = {
            k: _content(v, values) if k == "content" else _deep(v, values) if k in _MESSAGE_KEYS else v
            for k, v in message.items()
        }
    return line if clean == entry else json.dumps(clean).encode() + b"\n"


def _session_files(ws: Path, top: str) -> Iterator[PurePosixPath]:
    try:
        top_fd = fsafe.open_chain(ws, PurePosixPath(top).parts, create=False)
    except FileNotFoundError:  # swallow-ok: this workspace never had such sessions
        return
    try:
        for dirpath, _dirs, files, dfd in os.fwalk(".", dir_fd=top_fd, follow_symlinks=False):
            for name in files:
                mode = os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode
                if name.endswith(".jsonl") and stat.S_ISREG(mode):
                    yield PurePosixPath(top, dirpath, name)
    finally:
        os.close(top_fd)


def mask_sessions(ws: Path, values: Collection[str], *, tops: Iterable[str] = WS_SESSION_DIRS) -> int:
    """Mask ``values`` in every session file under ``ws/tops``. Returns how many files changed."""
    changed = 0
    for top in tops:
        for rel in list(_session_files(ws, top)):
            old = fsafe.read_file(ws, rel, max_bytes=MAX_SESSION_FILE)
            new = b"".join(_mask_line(line, values) for line in old.splitlines(keepends=True))
            if new != old:
                fsafe.replace_file(ws, rel, new)
                changed += 1
    return changed
