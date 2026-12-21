"""init_db / _migrate_* 禁对大表做无界同步 UPDATE（#1929：#1927 全表回填拖垮蓝绿发版）。"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

DB_PY = Path(__file__).resolve().parents[2] / "services/api/app/db.py"
_UPDATE = re.compile(
    r"\bUPDATE\s+(?:OR\s+\w+\s+)?[\"`\[]?(runs|tasks|events|usage_events)[\"`\]]?\s+SET\b",
    re.IGNORECASE,
)
# 按主键单行：WHERE id = :参数 / ?，后面只许再 AND 收窄。
_BY_PK = re.compile(
    r"\bWHERE\s+[\"`]?id[\"`]?\s*=\s*(?::\w+|\?)\s*(?:$|AND\b|RETURNING\b)", re.IGNORECASE
)
_EXEMPT = re.compile(r"#\s*large-table-update-ok:\s*\S")


def _fold(node: ast.AST, consts: dict[str, tuple[str, ast.AST]]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):  # 插值位留 {}，让 id = {x} 判为非主键参数
        return "".join(_fold(v, consts) or "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left, consts), _fold(node.right, consts)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id][0]
    return None


def _batch_tables(sql: str) -> list[str]:
    hits = list(_UPDATE.finditer(sql))
    ends = [m.start() for m in hits[1:]] + [len(sql)]
    return [m[1].lower() for m, end in zip(hits, ends) if not _BY_PK.search(sql[m.end() : end])]


def scan(source: str) -> list[str]:
    tree, lines, errors = ast.parse(source), source.splitlines(), []
    consts: dict[str, tuple[str, ast.AST]] = {}
    for stmt in tree.body:
        target = stmt.targets[0] if isinstance(stmt, ast.Assign) else getattr(stmt, "target", None)
        if isinstance(target, ast.Name) and getattr(stmt, "value", None) is not None:
            value = _fold(stmt.value, consts)
            if value is not None:
                consts[target.id] = (value, stmt)

    def exempt(node: ast.AST) -> bool:
        return any(_EXEMPT.search(x) for x in lines[node.lineno - 1 : node.end_lineno])

    def visit(func: str, node: ast.AST) -> None:
        sql = _fold(node, consts)
        if sql is None:
            for child in ast.iter_child_nodes(node):
                visit(func, child)
            return
        owner = consts[node.id][1] if isinstance(node, ast.Name) else node
        if not (exempt(node) or exempt(owner)):
            errors.extend(f"{func}:{node.lineno} {t}" for t in _batch_tables(sql))

    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            fn.name == "init_db" or fn.name.startswith("_migrate_")
        ):
            for stmt in fn.body:
                visit(fn.name, stmt)
    return errors


PR_1927 = '''
_BACKFILL_SEEN_AT_SQL = (
    "UPDATE runs SET seen_at = COALESCE(done_at, created_at) "
    "WHERE seen_at IS NULL"
)

def _migrate_sqlite_sync(conn) -> None:
    conn.exec_driver_sql(_BACKFILL_SEEN_AT_SQL)
'''


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PR_1927, "_migrate_sqlite_sync:8 runs"),
        ('def _migrate_x(c):\n c.x(\n  "update Runs "\n  "set a = 1")\n', "_migrate_x:3 runs"),
        ('async def init_db():\n q = "UPDATE \\"tasks\\" SET a = 1 WHERE b = 2"\n', "init_db:2 tasks"),
        ('def _migrate_p(c):\n c.x(f"UPDATE events SET s = 1 WHERE id = {i}")\n', "_migrate_p:2 events"),
        ('def _migrate_y(c):\n c.x("UPDATE usage_events " + "SET a = 1")\n', "_migrate_y:2 usage_events"),
        ('def _migrate_z(c):\n c.x("UPDATE events SET a = 1 WHERE id IN (SELECT 1)")\n', "_migrate_z:2 events"),
    ],
)
def test_unbounded_large_table_update_blocked(source: str, expected: str) -> None:
    assert scan(source) == [expected]


@pytest.mark.parametrize(
    "source",
    [
        "",
        'def _migrate_a(c):\n    c.x("UPDATE events SET seq = :seq WHERE id = :event_id")\n',
        'def _migrate_b(c):\n    c.x("UPDATE runs SET a = 1 WHERE id = ? AND b = 2")\n',
        'def _migrate_c(c):\n    c.x("UPDATE runs SET a = 1")  # large-table-update-ok: 测试库\n',
        PR_1927.replace('IS NULL"', 'IS NULL"  # large-table-update-ok: 离线小批'),
        "def _migrate_d(c):\n    c.x(\"UPDATE personal_folders SET parent_id = ''\")\n",
        'def helper(c):\n    c.x("UPDATE runs SET a = 1")\n',
    ],
)
def test_allowed_updates_pass(source: str) -> None:
    assert scan(source) == []


def test_real_db_py_passes() -> None:
    assert scan(DB_PY.read_text(encoding="utf-8")) == []
