"""pico#1273 · scripts/pico_ops_watch.py: causes, .env trail, alert state machine."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest
from app import db
from sqlalchemy import create_engine

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pico_ops_watch.py"
RUNS_CUTOFF = dt.datetime(2026, 11, 27, 21, 0, tzinfo=dt.UTC)
RUNS_TIME_SEARCH = "SEARCH runs USING INDEX ix_runs_terminal_done_at (status=? AND <expr>>?)"
LEGACY_RUNS_SQL = """
import json, sqlite3, sys
c = sqlite3.connect("file:/app/data/pico.db?mode=ro", uri=True)
rows = c.execute(
    "select status, cancel_requested, coalesce(error,''), model from runs "
    "where coalesce(ended_at, created_at) >= datetime('now', ?) "
    "and status in ('succeeded','failed','cancelled')",
    (f"-{int(sys.argv[1])} minutes",)).fetchall()
print(json.dumps(rows))
"""


@pytest.fixture()
def watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("PICO_OPS_API_CONTAINER", raising=False)
    for name, value in {
        "PICO_OPS_STATE": tmp_path / "state.json",
        "PICO_OPS_LOG": tmp_path / "watch.log",
        "PICO_OPS_ENV": tmp_path / ".env",
        "PICO_OPS_ENV_TRAIL": tmp_path / "trail.log",
        "PICO_OPS_ENV_SNAPSHOT": tmp_path / "env.snapshot",
        "PICO_OPS_ALERT": tmp_path / "no-alert.py",
    }.items():
        monkeypatch.setenv(name, str(value))
    spec = importlib.util.spec_from_file_location("pico_ops_watch", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mails: list[tuple[str, str]] = []
    monkeypatch.setattr(mod, "mail", lambda subject, body: mails.append((subject, body)) or "sent")
    mod.sent = mails
    return mod


def test_causes_group_live_error_texts(watch) -> None:
    cases = {
        "模型调用失败：Error code: 403 - {'error': {'message': 'API密钥已被暂停，请联系管理员'": "钥被停 / 无权限",
        "OpenAI API error (429): too many requests": "上游限流 429",
        "模型调用失败：Error code: 502 - {'error': {'message': 'URLError'": "上游 5xx / 连不上",
        "模型不可用：gpt-5.6-sol。请检查 DEEPSEEK_MODEL": "模型不可用",
        "Stream ended without finish_reason": "流断 / 空输出",
        "本轮声称已交文件，但没有可下载的真文件。": "没交出文件",
        "runner refused: runner.workspace_busy": "对话占用中",
        "深度模式长时间无有效进展，已触发熔断": "无进展熔断",
        "Cannot read properties of undefined (reading 'startsWith')": "代码错误",
        "something new": "其他",
    }
    for text, want in cases.items():
        assert watch.cause_of(text) == want, text


def test_runs_rate_leaves_teacher_cancels_out(watch) -> None:
    rows = [["succeeded", 0, "", "m"]] * 6 + [
        ["failed", 0, "Error code: 502 URLError", "m"],
        ["failed", 0, "Error code: 502 URLError", "m"],
        ["cancelled", 0, "", "m"],  # system cancel counts
        ["cancelled", 1, "", "m"],  # the teacher pressed stop: not a failure
    ]
    ok, bad, user_cancel, causes = watch.summarize_runs(rows)
    assert (ok, bad, user_cancel) == (6, 3, 1)
    assert {k: len(v) for k, v in causes.items()} == {"上游 5xx / 连不上": 2, "系统取消": 1}


@pytest.fixture()
def watch_database(watch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "pico.db"
    plan = []

    class PlannedConnection(sqlite3.Connection):
        def execute(self, sql, params):
            if sql.startswith("EXPLAIN QUERY PLAN "):
                return super().execute(sql, params)
            plan[:] = [
                row[3]
                for row in super().execute(f"EXPLAIN QUERY PLAN {sql}", params)
                if row[3].startswith(("SEARCH", "SCAN"))
            ]
            return super().execute(sql, params)

    def fixed_datetime(value, modifier):
        assert (value, modifier) == ("now", "-60 minutes")
        return RUNS_CUTOFF.strftime("%Y-%m-%d %H:%M:%S")

    def run_in_container(cmd, stdin=None):
        if cmd[:2] == ["docker", "ps"]:
            return "pico-pico-api-26\n"
        # Replace the Docker boundary and keep the production script and query intact.
        assert cmd == ["docker", "exec", "-i", "pico-pico-api-26", "python3", "-", "60"]
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, factory=PlannedConnection)
        with closing(conn), monkeypatch.context() as patch, redirect_stdout(StringIO()) as stdout:
            conn.create_function("datetime", 2, fixed_datetime)
            patch.setattr(sqlite3, "connect", lambda *args, **kwargs: conn)
            patch.setattr(sys, "argv", cmd[-2:])
            exec(stdin, {})  # noqa: S102 - the repository's RUNS_SQL script
            return stdout.getvalue()

    monkeypatch.setattr(watch, "sh", run_in_container)
    return path, plan


@pytest.mark.parametrize(
    ("recent", "analyzed"),
    [(True, False), (True, True), (False, False)],
    ids=["legacy-status-index", "legacy-table-scan", "outside-window"],
)
def test_fetch_runs_terminal_time_index(
    watch, watch_database, recent: bool, analyzed: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, plan = watch_database
    engine = create_engine(f"sqlite:///{path}")
    old = RUNS_CUTOFF - dt.timedelta(hours=1)
    inside = RUNS_CUTOFF + dt.timedelta(minutes=45)
    runs = [
        ("task-a", "failed", None, old, 0, "old failure", "model-a"),
        ("task-b", "succeeded", old, old, 0, None, "model-b"),
    ]
    expected = []
    if recent:
        runs += [
            ("task-a", "succeeded", inside, old, 0, None, "model-a"),
            ("task-a", "failed", inside, old, 0, "Error code: 502", "model-b"),
            ("task-b", "failed", None, RUNS_CUTOFF, 0, "Error code: 429", "model-b"),
            ("task-b", "cancelled", inside, inside, 0, None, "model-b"),
            ("task-b", "failed", None, RUNS_CUTOFF, 0, "Error code: 503", "model-a"),
            ("task-a", "cancelled", inside, inside, 1, None, "model-a"),
        ]
        expected = [
            ["succeeded", 0, "", "model-a"],
            ["failed", 0, "Error code: 429", "model-b"],
            ["failed", 0, "Error code: 502", "model-b"],
            ["failed", 0, "Error code: 503", "model-a"],
            ["cancelled", 1, "", "model-a"],
            ["cancelled", 0, "", "model-b"],
        ]

    with engine.begin() as conn:
        db.Base.metadata.create_all(conn)
        conn.exec_driver_sql("DROP INDEX IF EXISTS ix_runs_terminal_done_at")
        conn.execute(
            db.TaskRow.__table__.insert(),
            [
                {"id": "task-a", "school_id": "school-a", "membership_id": "member-a"},
                {"id": "task-b", "school_id": "school-b", "membership_id": "member-b"},
            ],
        )
        run_columns = (
            "task_id", "status", "ended_at", "created_at", "cancel_requested", "error", "model",
        )
        conn.execute(
            db.RunRow.__table__.insert(),
            [
                dict(zip(run_columns, row, strict=True), id=f"run-{i}", prompt="x" * 65536)
                for i, row in enumerate(runs)
            ],
        )
        # Older terminal runs dominate the table in production.
        conn.execute(
            db.RunRow.__table__.insert(),
            [
                {"task_id": "task-a", "status": status, "created_at": old}
                for status in (["succeeded"] * 7 + ["failed", "cancelled"]) * 64
            ],
        )
        if analyzed:
            conn.exec_driver_sql("ANALYZE runs")
        conn.execute(
            db.RunRow.__table__.insert(),
            [
                {"task_id": "task-a", "status": "running", "created_at": inside},
                {"task_id": "task-b", "status": "queued", "created_at": inside},
            ],
        )

    # Run the original unordered query against the pre-migration schema.
    with monkeypatch.context() as patch:
        patch.setattr(watch, "RUNS_SQL", LEGACY_RUNS_SQL)
        before = watch.fetch_runs(60)
    legacy_plan = "SCAN runs" if analyzed else "SEARCH runs USING INDEX ix_runs_status (status=?)"
    assert plan == [legacy_plan]
    assert sorted(before) == sorted(expected)

    with engine.begin() as conn:
        db._migrate_sqlite_sync(conn)
        db._migrate_sqlite_sync(conn)
    engine.dispose()
    after = watch.fetch_runs(60)
    assert plan == [RUNS_TIME_SEARCH]
    assert after == before
    assert watch.format_causes(watch.summarize_runs(after)[3]) == watch.format_causes(
        watch.summarize_runs(before)[3]
    )


def test_terminal_time_index_on_metadata_create_all() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        db.Base.metadata.create_all(conn)
        indexes = {row[1] for row in conn.exec_driver_sql("PRAGMA index_list(runs)")}
    engine.dispose()
    assert "ix_runs_terminal_done_at" in indexes


async def test_fetch_runs_terminal_time_index_on_new_db(
    watch, watch_database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, plan = watch_database
    monkeypatch.setattr(db, "get_settings", lambda: SimpleNamespace(
        pico_database_url=f"sqlite+aiosqlite:///{path}",
    ))
    monkeypatch.setattr(db, "_engine", None)
    monkeypatch.setattr(db, "_Session", None)
    monkeypatch.setattr(db, "_engine_url", None)
    await db.init_db()
    await db._engine.dispose()

    assert watch.fetch_runs(60) == []
    assert plan == [RUNS_TIME_SEARCH]


def test_probe_uses_egress_for_public_and_direct_for_local(
    watch, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    proxy_down = True

    def build_opener(handler):
        def open_url(url, *, timeout):
            calls.append((handler.proxies, url))
            if proxy_down and handler.proxies:
                raise URLError("proxy unavailable")
            return nullcontext(SimpleNamespace(status=200))

        return SimpleNamespace(open=open_url)

    monkeypatch.setattr(watch.urllib.request, "build_opener", build_opener)
    state = {}
    assert not watch.check_probe(state)[0]
    public_proxy = {"http": "http://127.0.0.1:7893", "https": "http://127.0.0.1:7893"}
    assert calls == [
        (public_proxy, f"{watch.PUBLIC}/health"),
        (public_proxy, f"{watch.PUBLIC}/login"),
        ({}, f"{watch.LOCAL}/health"),
    ]
    bad, summary, _ = watch.check_probe(state)
    assert bad and summary == "公网入口连续 2 轮不通"
    proxy_down = False
    assert not watch.check_probe(state)[0]
    assert state["probe_streak"] == 0


def test_env_trail_masks_secrets_and_moves_snapshot(watch, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("PICO_UPSTREAM_MEMBER_MAX=1\nDEEPSEEK_API_KEY=sk-old\n", encoding="utf-8")
    assert watch.record_env("", "", "watch") == []  # first run = baseline only
    env.write_text("PICO_UPSTREAM_MEMBER_MAX=2\nDEEPSEEK_API_KEY=sk-new\nPICO_NEW=1\n", encoding="utf-8")
    changes = watch.record_env("pico#1344", "member concurrency cap", "env-record")
    assert "PICO_UPSTREAM_MEMBER_MAX: 1 -> 2" in changes
    assert "PICO_NEW: unset -> 1" in changes
    trail = (tmp_path / "trail.log").read_text(encoding="utf-8")
    assert "pico#1344" in trail and "member concurrency cap" in trail
    assert "sk-old" not in trail and "sk-new" not in trail and "DEEPSEEK_API_KEY: sha:" in trail
    assert watch.record_env("pico#1344", "again", "env-record") == []  # nothing new


def test_unlogged_env_change_alerts_once(watch, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\n", encoding="utf-8")
    assert watch.check_env({})[0] is False
    env.write_text("A=2\n", encoding="utf-8")
    bad, _summary, detail = watch.check_env({})
    assert bad and "A: 1 -> 2" in detail
    assert "UNLOGGED" in (tmp_path / "trail.log").read_text(encoding="utf-8")
    assert watch.check_env({})[0] is False  # recorded; next round is clean


def test_deploy_sha_bump_is_not_an_unlogged_change(watch, tmp_path: Path) -> None:
    """Every prod-update rewrites PICO_GIT_SHA; live 10-15 that mailed once per deploy."""
    env = tmp_path / ".env"
    env.write_text("A=1\nPICO_GIT_SHA=8ff19d98\n", encoding="utf-8")
    assert watch.check_env({})[0] is False
    env.write_text("A=1\nPICO_GIT_SHA=44747e73\n", encoding="utf-8")
    assert watch.check_env({})[0] is False
    assert not (tmp_path / "trail.log").exists()
    env.write_text("A=2\nPICO_GIT_SHA=9a9a9a9a\n", encoding="utf-8")
    bad, _summary, detail = watch.check_env({})
    assert bad and detail == "A: 1 -> 2"  # a real edit still alerts, without the SHA noise


def test_env_set_backs_up_edits_and_trails(watch, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# keep\nA=1\nB=2\n", encoding="utf-8")
    watch.record_env("", "", "watch")
    watch.cmd_env_set(["B=3", "C=4"], "pico#1273", "drill")
    assert env.read_text(encoding="utf-8") == "# keep\nA=1\nB=3\nC=4\n"
    assert list(tmp_path.glob(".env.bak.pico1273-*"))
    assert "B: 2 -> 3; C: unset -> 4" in (tmp_path / "trail.log").read_text(encoding="utf-8")


def _only(watch, monkeypatch: pytest.MonkeyPatch, result: list) -> None:
    monkeypatch.setattr(watch, "CHECKS", {"buildcache": lambda state: tuple(result)})


def test_alert_once_remind_after_6h_and_recover(watch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = [True, "构建缓存独占 40 GB", ""]
    _only(watch, monkeypatch, result)
    watch.cmd_check(None)
    watch.cmd_check(None)
    assert [s for s, _ in watch.sent] == ["[pico] 告警：buildcache"]  # second bad round: no repeat

    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    old = (dt.datetime.now().astimezone() - dt.timedelta(hours=7)).isoformat(timespec="seconds")
    state["checks"]["buildcache"]["last_mail"] = old
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    watch.cmd_check(None)
    assert len(watch.sent) == 2  # still bad after 6 h: reminder

    result[:] = [False, "构建缓存独占 20 GB", ""]
    watch.cmd_check(None)
    assert watch.sent[-1][0] == "[pico] 恢复：buildcache"
    watch.cmd_check(None)
    assert len(watch.sent) == 3


def test_drill_mails_without_touching_state(watch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _only(watch, monkeypatch, [False, "构建缓存独占 20 GB", ""])
    watch.cmd_check("buildcache")
    assert watch.sent[0][0] == "[pico] 演练：buildcache" and "【演练】" in watch.sent[0][1]
    assert not (tmp_path / "state.json").exists()


def test_broken_check_is_itself_an_alert(watch, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(state):
        raise RuntimeError("docker gone")

    monkeypatch.setattr(watch, "CHECKS", {"runs": boom})
    watch.cmd_check(None)
    assert watch.sent and "检查本身出错" in watch.sent[0][1]


def test_upstream_counts_codes_and_channel_reasons(watch, monkeypatch: pytest.MonkeyPatch) -> None:
    log = (
        "[GIN] 2026/10/15 - 09:29:25 | relay | id1 | 403 |   90ms |  127.0.0.1 |    POST /v1/chat/completions\n"
        "[GIN] 2026/10/15 - 09:29:26 | relay | id2 | 200 |   90ms |  127.0.0.1 |    POST /v1/chat/completions\n"
        "[GIN] 2026/10/15 - 09:29:27 | relay | id3 | 429 |   90ms |  127.0.0.1 |    POST /v1/chat/completions\n"
        "[ERR] 2026/10/15 - 09:29:26 | id1 | channel error (channel #3, status code: 403): API密钥已被暂停\n"
    )

    class Done:
        stdout, stderr = log, ""

    monkeypatch.setattr(watch.subprocess, "run", lambda *a, **k: Done())
    state: dict = {}
    bad, summary, detail = watch.check_upstream(state)
    assert bad  # a 403 means a person has to act
    assert "403×1" in summary and "429×1" in summary and "200" not in summary
    assert "渠道 #3 403 ×1" in detail
    assert state["upstream_since"]


def test_docker_logs_failure_alerts_and_keeps_cursor(watch, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A failed `docker logs` must never read as "no 403/429/5xx" (502 monitor died silently 44 days)."""

    def fail(cmd, **kwargs):
        raise watch.subprocess.CalledProcessError(1, cmd, "", "Error: No such container: new-api")

    monkeypatch.setattr(watch.subprocess, "run", fail)
    monkeypatch.setattr(watch, "CHECKS", {"upstream": watch.check_upstream})
    (tmp_path / "state.json").write_text(json.dumps({"upstream_since": "2026-10-15T13:00:00+08:00"}), encoding="utf-8")
    watch.cmd_check(None)
    assert watch.sent and watch.sent[0][0] == "[pico] 告警：upstream"
    assert "检查本身出错：CalledProcessError" in watch.sent[0][1]
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["upstream_since"] == "2026-10-15T13:00:00+08:00"  # this window is re-read next round


@pytest.mark.parametrize("names", ["pico-pico-api-26\n", "pico-pico-api-26\npico-pico-api-27\n"])
def test_runs_resolves_compose_labels(watch, monkeypatch, names):
    calls = []

    def sh(cmd, stdin=None):
        calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            assert cmd == [
                "docker", "ps", "--filter", "label=com.docker.compose.project=pico",
                "--filter", "label=com.docker.compose.service=pico-api",
                "--filter", "status=running", "--format", "{{.Names}}",
            ]
            return names
        assert cmd == ["docker", "exec", "-i", "pico-pico-api-26", "python3", "-", "60"]
        assert stdin == watch.RUNS_SQL
        return '[["succeeded", 0, "", "m"]]'

    monkeypatch.setattr(watch, "sh", sh)
    assert watch.fetch_runs(60) == [["succeeded", 0, "", "m"]]
    assert len(calls) == 2


def test_runs_env_override_skips_discovery(watch, monkeypatch):
    monkeypatch.setenv("PICO_OPS_API_CONTAINER", "custom-api")
    spec = importlib.util.spec_from_file_location("watch_override", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def sh(cmd, stdin=None):
        assert cmd == ["docker", "exec", "-i", "custom-api", "python3", "-", "60"]
        return "[]"

    monkeypatch.setattr(mod, "sh", sh)
    assert mod.fetch_runs(60) == []


@pytest.mark.parametrize("ps_fails", [False, True])
def test_runs_discovery_failure_is_an_alert(watch, monkeypatch, ps_fails):
    def sh(cmd, stdin=None):
        assert cmd[:2] == ["docker", "ps"]
        if ps_fails:
            raise watch.subprocess.CalledProcessError(1, cmd)
        return ""

    monkeypatch.setattr(watch, "sh", sh)
    expected = watch.subprocess.CalledProcessError if ps_fails else RuntimeError
    with pytest.raises(expected):
        watch.fetch_runs(60)
    monkeypatch.setattr(watch, "CHECKS", {"runs": watch.check_runs})
    watch.cmd_check(None)
    assert watch.sent[0][0] == "[pico] 告警：runs"
    assert f"检查本身出错：{expected.__name__}" in watch.sent[0][1]
