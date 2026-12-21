"""init_db / _migrate_* 禁对大表做无界同步 UPDATE（#1929：#1927 全表回填拖垮蓝绿发版）。"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path

import pytest

DB_PY = Path(__file__).resolve().parents[2] / "services/api/app/db.py"
_BIG = {"RunRow": "runs", "TaskRow": "tasks", "EventRow": "events", "UsageEventRow": "usage_events"}
_ROW = re.compile(rf"({'|'.join(_BIG)})(?:\.__table__)?")
_UPDATE = re.compile(
    r"(?i)\bUPDATE\s+(?:OR\s+\w+\s+)?(?:ONLY\s+)?(?:[\"`\[]?\w+[\"`\]]?\s*\.\s*)?"
    r"[\"`\[]?\b(runs|tasks|events|usage_events)\b[\"`\]]?"
    r"(?:\s+(?:AS\s+)?[\"`\[]?(\w+)[\"`\]]?)?\s+SET\b"
)
# 按主键单行：外层 WHERE id = :参数 / ?，后面只许再 AND 收窄，且不许有顶层 OR。
_BY_PK = re.compile(
    r"(?is)\bWHERE\s+(?:[\"`]?(\w+)[\"`]?\.)?[\"`]?id[\"`]?\s*=\s*(?::\w+|\?)\s*"
    r"(?:$|RETURNING\b|AND\b(?!.*\bOR\b))"
)
_NOISE = re.compile(r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/", re.DOTALL)
_EXEMPT = re.compile(r"#\s*large-table-update-ok:\s*\S")
Folded = tuple[str, tuple[ast.AST, ...]]  # 折叠出的文本 + 参与拼接的模块常量定义


def _fold(node: ast.AST, consts: dict[str, Folded]) -> Folded | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, ()
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    if isinstance(node, ast.FormattedValue):  # 折不了的插值留 {}，让 id = {x} 判为非主键参数
        plain = node.conversion in (-1, ord("s")) and node.format_spec is None
        return (_fold(node.value, consts) if plain else None) or ("{}", ())
    if isinstance(node, ast.JoinedStr):
        parts = [_fold(v, consts) for v in node.values]
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [_fold(node.left, consts), _fold(node.right, consts)]
    else:
        return None
    if None in parts:
        return None
    return "".join(p[0] for p in parts), tuple(owner for p in parts for owner in p[1])


def _outer(sql: str) -> str:
    """剥掉括号内容；包住本语句的右括号（CTE）或没闭合的左括号之后都不算外层。"""
    while (flat := re.sub(r"\([^()]*\)", " ", sql)) != sql:
        sql = flat
    return re.split(r"[()]", sql)[0]


def _batch_tables(sql: str) -> list[str]:
    tables = []
    for stmt in _NOISE.sub(lambda m: "''" if m[0][0] == "'" else " ", sql).split(";"):
        for hit in _UPDATE.finditer(stmt):
            table, by_pk = hit[1].lower(), _BY_PK.search(_outer(stmt[hit.end() :]))
            own = (None, (hit[2] or table).lower())
            if not by_pk or (by_pk[1] and by_pk[1].lower()) not in own:
                tables.append(table)
    return tables


def _callee(call: ast.Call) -> str | None:
    return getattr(call.func, "attr", getattr(call.func, "id", None))


def _is_pk_eq(cond: ast.AST, row: str) -> bool:
    if isinstance(cond, ast.BinOp) and isinstance(cond.op, ast.BitAnd):
        return _is_pk_eq(cond.left, row) or _is_pk_eq(cond.right, row)
    if isinstance(cond, ast.Call):  # or_ 等其它调用一律不算收窄
        return _callee(cond) == "and_" and any(_is_pk_eq(a, row) for a in cond.args)
    if not (isinstance(cond, ast.Compare) and [type(op) for op in cond.ops] == [ast.Eq]):
        return False
    if ast.unparse(cond.left) not in (f"{row}.id", f"{row}.__table__.c.id"):
        return False  # 右边再出现表列就不是单行
    return not re.search(r"Row\b|\.c\b", ast.unparse(cond.comparators[0]))


def _core_update(node: ast.AST, names: set[str]) -> tuple[list[str], list[ast.expr]] | None:
    """update(X).where(...).values(...) 整条链 → (没按主键单行收窄的表, 各层实参)。"""
    calls = [node]
    while isinstance(getattr(getattr(calls[-1], "func", None), "value", None), ast.Call):
        calls.append(calls[-1].func.value)
    if not isinstance(node, ast.Call) or _callee(calls[-1]) not in names:
        return None
    args = [[*c.args, *(k.value for k in c.keywords)] for c in calls]
    bases = [*map(ast.unparse, args[-1]), ast.unparse(calls[-1].func).removesuffix(".update")]
    rows = [m[1] for text in bases if (m := _ROW.fullmatch(text))]
    wheres = [a for c in calls[:-1] if _callee(c) in ("where", "filter") for a in c.args]
    tables = [_BIG[r] for r in rows[:1] if not any(_is_pk_eq(w, r) for w in wheres)]
    return (tables, [a for group in args for a in group]) if rows else None


def scan(source: str) -> list[str]:
    tree, errors = ast.parse(source), []
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    comments = [t for t in tokens if t.type == tokenize.COMMENT]
    ok_lines = {t.start[0] for t in comments if _EXEMPT.search(t.string)}
    imported = [a for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names]
    updaters = {"update"} | {a.asname for a in imported if a.name == "update" and a.asname}
    consts: dict[str, Folded] = {}
    units: dict[str, list[ast.stmt]] = {}  # 可被引用的函数，以及折不成文本的模块级赋值
    fns = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    nested = {id(n) for fn in fns for n in ast.walk(fn) if n is not fn}  # 随外层函数一起扫
    for fn in fns:
        if id(fn) not in nested:
            units.setdefault(fn.name, []).append(fn)
    for stmt in tree.body:
        value = getattr(stmt, "value", None)
        if isinstance(stmt, ast.AugAssign):
            value = ast.BinOp(stmt.target, stmt.op, stmt.value)
        for target in getattr(stmt, "targets", None) or [getattr(stmt, "target", None)]:
            if isinstance(target, ast.Name) and value is not None:
                if folded := _fold(value, consts):
                    consts[target.id] = (folded[0], (*folded[1], stmt))
                else:
                    units.setdefault(target.id, []).append(stmt)

    def report(func: str, tables: list[str], node: ast.AST, *owners: ast.AST | None) -> None:
        spans = [range(n.lineno, n.end_lineno + 1) for n in (node, *owners) if n is not None]
        if not any(ok_lines.intersection(span) for span in spans):
            errors.extend(f"{func}:{node.lineno} {table}" for table in tables)

    def visit(func: str, node: ast.AST, simple: ast.stmt | None = None) -> None:
        if isinstance(node, ast.stmt):  # 复合语句不算，免得块内一条注释豁免整块
            simple = None if hasattr(node, "body") or hasattr(node, "cases") else node
        if folded := _fold(node, consts):
            report(func, _batch_tables(folded[0]), node, simple, *folded[1])
            return
        children = ast.iter_child_nodes(node)
        if core := _core_update(node, updaters):
            tables, children = core
            report(func, tables, node, simple)
        for child in children:
            visit(func, child, simple)

    queue = [name for name in units if name == "init_db" or name.startswith("_migrate_")]
    for name in queue:  # 边扫边追加被引用的同文件名字，直到没有新的
        for unit in units[name]:
            for stmt in getattr(unit, "body", [unit]):
                visit(name, stmt)
            names = [n.id for n in ast.walk(unit) if isinstance(n, ast.Name)]
            queue.extend(n for n in dict.fromkeys(names) if n in units and n not in queue)
    return errors


PR_1927 = '''
_BACKFILL_SEEN_AT_SQL = (
    "UPDATE runs SET seen_at = COALESCE(done_at, created_at) "
    "WHERE seen_at IS NULL"
)

def _migrate_sqlite_sync(conn) -> None:
    conn.exec_driver_sql(_BACKFILL_SEEN_AT_SQL)
'''


def _mig(*body: str, head: str = "") -> str:
    return f"{head}def _migrate_m(c):\n" + "".join(f"    {line}\n" for line in body)


SQL_CONST = '_SQL = "UPDATE runs SET a = 1"\n'
OK = "  # large-table-update-ok: 离线小批"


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
        _mig("c.execute(update(RunRow).where(RunRow.id == run_id).values(a=1))"),
        _mig("c.execute(update(RunRow).where(and_(RunRow.a == 1, RunRow.id == row.id)))"),
        _mig("c.execute(update(RunRow).where(RunRow.id == i, or_(RunRow.a == 1, RunRow.b == 2)))"),
        _mig("c.execute(EventRow.__table__.update().where(EventRow.__table__.c.id == i))"),
        _mig(f"c.execute(update(RunRow).values(a=1)){OK}"),
        _mig("c.execute(update(ArtifactRow).values(a=1))", "d.update(a=1)"),
        _mig('c.x(f"{_SQL} WHERE id = :id")', head=SQL_CONST),
        _mig("c.x(", '    "UPDATE runs SET a = 1"', f"){OK}"),
        _mig('c.x(_SQL + " WHERE b = 2")', head=SQL_CONST.replace("\n", f"{OK}\n")),
        _mig("c.x(_B)", head=SQL_CONST.replace("\n", f"{OK}\n") + '_B = f"{_SQL} WHERE b = 2"\n'),
        _mig('c.x("UPDATE runs AS r SET a = 1 WHERE r.id = :id")'),
        _mig('c.x("UPDATE events SET seq = :seq WHERE id = :event_id;")'),
        _mig('c.x("UPDATE events SET a = \'x;y\' WHERE id = :id AND (b = 1 OR c = 2)")'),
    ],
)
def test_allowed_updates_pass(source: str) -> None:
    assert scan(source) == []


@pytest.mark.parametrize(
    ("source", "tables"),
    [
        # 1. SQLAlchemy Core
        (_mig("c.execute(update(RunRow).values(a=1))"), ["runs"]),
        (_mig("c.execute(sa.update(TaskRow).where(TaskRow.a == 1).values(a=1))"), ["tasks"]),
        (_mig("c.execute(EventRow.__table__.update().values(a=1))"), ["events"]),
        (_mig("c.x(up(UsageEventRow))", head="from sqlalchemy import update as up\n"), ["usage_events"]),
        (_mig("c.execute(update(RunRow).where(or_(RunRow.id == i, RunRow.a == 1)))"), ["runs"]),
        (_mig("c.execute(update(RunRow).where((RunRow.id == i) | (RunRow.a == 1)))"), ["runs"]),
        (_mig("c.execute(update(RunRow).where(RunRow.id == EventRow.run_id))"), ["runs"]),
        (_mig("c.execute(update(RunRow).where(RunRow.id == t.c.run_id))"), ["runs"]),
        (_mig("c.execute(update(RunRow).where(TaskRow.id == i))"), ["runs"]),
        (_mig("c.execute(_STMT)", head="_STMT = update(RunRow).values(a=1)\n"), ["runs"]),
        # 2. 可达的同文件辅助函数
        ('def _b(c):\n c.x("UPDATE runs SET a = 1")\n'
         + "def _a(c):\n _b(c)\nasync def init_db():\n await c.run_sync(_a)\n", ["runs"]),
        # 3. f-string 常量插值
        (_mig('c.x(f"{_SQL} WHERE b = 2")', head=SQL_CONST), ["runs"]),
        (_mig('c.x(f"UPDATE {_T} SET a = 1")', head='_T = "events"\n'), ["events"]),
        # 4. 豁免要写原因，字符串里的同名文字不算
        (_mig("c.x(", '    "UPDATE runs SET a = 1"', ")  # large-table-update-ok:"), ["runs"]),
        (_mig('c.x("UPDATE runs SET a = \'# large-table-update-ok: x\'")'), ["runs"]),
        (_mig('if c.x("UPDATE runs SET a = 1"):', f"    pass{OK}"), ["runs"]),
        # 5. 别名 / schema / ONLY
        (_mig('c.x("UPDATE runs r SET a = 1")'), ["runs"]),
        (_mig('c.x("UPDATE runs AS r SET a = 1")'), ["runs"]),
        (_mig('c.x("UPDATE main.tasks SET a = 1")'), ["tasks"]),
        (_mig("c.x('UPDATE ONLY \"public\".\"events\" SET a = 1')"), ["events"]),
        (_mig('c.x("UPDATE runs r SET a = 1 FROM tasks t WHERE t.id = :id")'), ["runs"]),
        # 6. 分号多语句 / 子查询 / 顶层 OR
        (_mig('c.x("UPDATE runs SET a = 1; DELETE FROM x WHERE id = :id")'), ["runs"]),
        (_mig('c.x("UPDATE runs SET a = 1; UPDATE tasks SET a = 1;")'), ["runs", "tasks"]),
        (_mig('c.x("UPDATE runs SET a = (SELECT b FROM t WHERE id = :id AND 1)")'), ["runs"]),
        (_mig('c.x("UPDATE runs SET a = 1 WHERE id = :id OR status = 2")'), ["runs"]),
        (_mig('c.x("UPDATE runs SET a = 1 WHERE id = :id AND b = 1 OR c = 2")'), ["runs"]),
        (_mig('c.x("UPDATE runs SET a = \' WHERE id = :id AND \'")'), ["runs"]),
    ],
)  # fmt: skip
def test_review_bypass_blocked(source: str, tables: list[str]) -> None:
    assert [e.split()[-1] for e in scan(source)] == tables


def test_real_db_py_passes() -> None:
    assert scan(DB_PY.read_text(encoding="utf-8")) == []
