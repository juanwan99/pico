"""Snapshot normalisation for replay tests (pico#1597).

Only what differs between two identical runs is rewritten; free text stays as it is:

- ids (UUIDs) become typed tokens by first appearance: ``{{run:1}}``, ``{{artifact:2}}``.
  The type comes from the key the id sits under (``artifact_id`` -> artifact, ``id`` ->
  the row's kind); an id only ever seen inside a longer string is ``{{id:N}}``. Ids
  inside strings (a JSON tool result, a download path) get the same token.
- times become 0: keys ending in ``_at`` (``None`` stays ``None``, an unset end time
  means something) and every number under ``ms`` / ``*_ms`` (durations).
- the test's sandbox directory becomes ``{{cwd}}``.
- ``split_unordered``: events whose position races (``UNORDERED``) move after the others
  with ``"seq": "unordered"``, sorted by content; the rest are renumbered 1..N.
"""

from __future__ import annotations

import json
import re
from typing import Any

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# artifact.created is written by the artifact store as Pi's write lands, while the runtime
# still holds the round's run.model ... tool.call until the model answers: its seq races.
UNORDERED = frozenset({"artifact.created"})


def split_unordered(events: list[dict]) -> list[dict]:
    """Events in seq order -> the others renumbered 1..N, then UNORDERED ones by content."""
    ordered = [{**e, "seq": n} for n, e in
               enumerate((e for e in events if e["type"] not in UNORDERED), 1)]
    unordered = [{**e, "seq": "unordered"} for e in events if e["type"] in UNORDERED]
    unordered.sort(key=lambda e: UUID.sub("", json.dumps(e["payload"], sort_keys=True)))
    return ordered + unordered


class Normalizer:
    def __init__(self, cwd: str) -> None:
        self.cwd = cwd
        self.tokens: dict[str, str] = {}
        self.counts: dict[str, int] = {}

    def _token(self, value: str, kind: str) -> str:
        if value not in self.tokens:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.tokens[value] = f"{{{{{kind}:{self.counts[kind]}}}}}"
        return self.tokens[value]

    def _register(self, obj: Any, kind: str, typed: bool, key: str = "") -> None:
        """A pass in document order: typed (under ``id`` / ``*_id``), then the rest."""
        if isinstance(obj, dict):
            for k, v in obj.items():
                self._register(v, kind, typed, k)
        elif isinstance(obj, list):
            for item in obj:
                self._register(item, kind, typed, key)
        elif isinstance(obj, str) and typed and UUID.fullmatch(obj):
            if key == "id" or key.endswith("_id"):
                self._token(obj, kind if key == "id" else key[:-3])
        elif isinstance(obj, str) and not typed:
            for found in UUID.findall(obj):
                self._token(found, "id")

    def _rewrite(self, obj: Any, key: str = "") -> Any:
        if key == "ms" or key.endswith("_ms"):
            return _zero(obj)
        if key in {"at", "mono"} or key.endswith(("_at", "_mono")):
            return 0 if obj is not None else obj
        if isinstance(obj, dict):
            return {k: self._rewrite(v, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._rewrite(v, key) for v in obj]
        if isinstance(obj, str):
            text = UUID.sub(lambda m: self.tokens[m.group(0)], obj)
            return text.replace(self.cwd, "{{cwd}}")
        return obj

    def rows(self, rows: list[tuple[str, dict]]) -> list[dict]:
        """[(kind, row)] -> normalised rows, each led by ``src`` (its kind)."""
        for typed in (True, False):
            for kind, row in rows:
                self._register(row, kind, typed)
        return [{"src": kind, **self._rewrite(row)} for kind, row in rows]


def _zero(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _zero(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_zero(v) for v in obj]
    if isinstance(obj, bool) or not isinstance(obj, int | float):
        return obj
    return 0
