"""scripts/pico-sidebar-tools-report.py --check: sidebar shares workbench tools, only ask_user is off."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pico-sidebar-tools-report.py"
SHARED = ["web_search", "generate_html_document", "sandbox_office_lib", "bash", "workspace_write_file"]


def _check(tmp_path: Path, *, entry: str, visible: list[str], called: list[str]):
    db = tmp_path / "pico.db"
    con = sqlite3.connect(db)
    con.execute("create table usage_events (run_id text, extra_json text, created_at text)")
    con.execute("create table events (run_id text, seq integer, type text, payload_json text)")
    con.execute(
        "insert into usage_events values ('r1', ?, datetime('now', '-1 hour'))",
        (json.dumps({"entry": entry}),),
    )
    events = [("run.model", {"visible_tools": visible})]
    events += [("tool.call", {"tool": name}) for name in called]
    con.executemany(
        "insert into events values ('r1', ?, ?, ?)",
        [(seq, kind, json.dumps(payload)) for seq, (kind, payload) in enumerate(events)],
    )
    con.commit()
    con.close()
    # Same way it runs in the container: stdlib only (-I -S), script on stdin.
    return subprocess.run(
        [sys.executable, "-I", "-S", "-", "--db", str(db), "--check"],
        input=SCRIPT.read_text(encoding="utf-8"),
        capture_output=True, text=True, encoding="utf-8", check=False,
    )


def test_shared_workbench_tools_pass(tmp_path):
    p = _check(tmp_path, entry="sidebar.chat", visible=SHARED, called=SHARED)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "✅ 侧栏只有允许工具，无禁挂的 ask_user" in p.stdout


@pytest.mark.parametrize(
    ("visible", "called"), [([*SHARED, "ask_user"], []), (SHARED, ["ask_user"])]
)
def test_ask_user_shown_or_called_fails(tmp_path, visible, called):
    p = _check(tmp_path, entry="sidebar.chat", visible=visible, called=called)
    assert p.returncode == 1, p.stdout + p.stderr
    assert "❌ 侧栏出现禁挂工具（ask_user）" in p.stdout


def test_no_sidebar_run_fails(tmp_path):
    p = _check(tmp_path, entry="workbench.web", visible=["ask_user"], called=["ask_user"])
    assert p.returncode == 1, p.stdout + p.stderr
    assert "没有侧栏运行" in p.stdout
