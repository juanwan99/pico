"""#1506 B1-1: offline dispatch contracts; no model or network calls."""

import importlib.util
import json
import shlex
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/pico-deep-eval.py"
BJ = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def runner(monkeypatch):
    spec = importlib.util.spec_from_file_location("deep_runner", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    freeze(module, monkeypatch, at("22:00"))
    return module


@pytest.fixture
def doc():
    return json.loads((ROOT / "testdata/deep-eval/cases.json").read_text())


def at(value):
    return datetime.fromisoformat(f"2026-12-04T{value}").replace(tzinfo=BJ)


def freeze(runner, monkeypatch, value):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return value.astimezone(tz)
    monkeypatch.setattr(runner, "datetime", Frozen)


@pytest.mark.parametrize("clock,allowed", [
    ("21:59", False), ("22:00", True), ("23:30", True), ("00:15", True),
    ("03:29", True), ("03:30", True), ("03:45", True), ("03:45:01", False),
])
def test_night_window(runner, doc, clock, allowed):
    assert runner.in_night_window(at(clock), doc["meta"]) is allowed
    assert runner.in_night_window(at(clock).astimezone(UTC), doc["meta"]) is allowed


@pytest.mark.parametrize("clock,minutes,allowed,reason", [
    ("21:59", 1, False, "window"), ("22:00", 80, True, ""),
    ("23:30", 80, True, ""), ("00:15", 80, True, ""),
    ("03:29", 1, True, ""), ("03:30", 1, False, "cutoff"),
    ("03:15", 45, False, "hard_stop"), ("03:15", 30, True, ""),
    ("03:29", 21, True, ""), ("03:29:01", 21, False, "hard_stop"),
])
def test_dispatch_time(runner, doc, clock, minutes, allowed, reason):
    ok, detail = runner.can_dispatch(at(clock), minutes, doc["meta"])
    assert ok is allowed and reason in detail


@pytest.mark.parametrize("clock,overlap", [
    ("03:50", False), ("03:50:01", True), ("03:51", True), ("04:10", True),
    ("05:55", True), ("06:00", True), ("12:00", True),
    ("22:30", False), ("03:40", False),
])
def test_overlap(runner, doc, clock, overlap):
    assert runner.is_window_overlap(at(clock), doc["meta"]) is overlap


@pytest.mark.parametrize("content,expected", [
    ("MemFree: 1 kB\nMemAvailable: 8388608 kB\n", 8192),
    ("MemAvailable: 9437184 kB\n", 9216), ("MemAvailable: 8388607 kB\n", 8191),
])
def test_memory_file_and_gate(runner, doc, tmp_path, content, expected):
    path = tmp_path / "meminfo"
    path.write_text(content)
    read = lambda: runner.read_mem_available_mb(path)
    assert read() == expected
    ok, reason = runner.check_dispatch_gates(at("22:00"), 1, doc["meta"], mem_reader=read)
    assert ok is (expected >= 8192)
    assert "MemAvailable" in reason


@pytest.mark.parametrize("content,error", [(None, OSError), ("MemFree: 1 kB\n", ValueError)])
def test_unreadable_memory_rejects(runner, doc, tmp_path, content, error):
    path = tmp_path / "meminfo"
    if content is not None:
        path.write_text(content)
    read = lambda: runner.read_mem_available_mb(path)
    with pytest.raises(error):
        read()
    ok, reason = runner.check_dispatch_gates(at("22:00"), 1, doc["meta"], mem_reader=read)
    assert not ok and "MemAvailable" in reason
    assert ("MemAvailable" if content else "meminfo") in reason


@pytest.mark.parametrize("cmd,allowed,reason", [
    (None, True, ""),
    (shlex.join([sys.executable, "-c", "print('ready')"]), True, ""),
    (shlex.join([sys.executable, "-c", "import sys; sys.exit('marking active')"]),
     False, "marking active"),
    ("/nonexistent-pico-deep-precheck", False, "precheck"),
])
def test_external_precheck(runner, cmd, allowed, reason):
    ok, detail = runner.run_precheck(cmd)
    assert ok is allowed and reason in detail


def test_precheck_timeout_and_no_shell(runner, monkeypatch):
    def timed_out(args, **kwargs):
        assert args == ["check", "two words", ";", "echo"]
        assert not kwargs.get("shell") and 0 < kwargs["timeout"] <= 60
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    monkeypatch.setattr(runner.subprocess, "run", timed_out)
    ok, reason = runner.run_precheck("check 'two words' ';' echo")
    assert not ok and "precheck" in reason and "timed out" in reason


@pytest.mark.parametrize("clock,mem,ready,expected", [
    ("21:59", 8192, True, []), ("03:30", 8192, True, []),
    ("22:00", 8191, True, ["mem"]), ("22:00", 8192, False, ["mem", "precheck"]),
    ("22:00", 8192, True, ["mem", "precheck"]),
])
def test_gates_order_and_callback(runner, doc, clock, mem, ready, expected):
    calls = []
    def read():
        calls.append("mem")
        return mem
    def precheck():
        calls.append("precheck")
        return ready, "queue ready" if ready else "marking active"
    ok, reason = runner.check_dispatch_gates(
        at(clock), 1, doc["meta"], mem_reader=read, precheck=precheck)
    assert calls == expected
    assert ok is (clock == "22:00" and mem >= 8192 and ready)
    if expected == ["mem", "precheck"]:
        assert ("queue ready" if ready else "marking active") in reason
    if clock == "22:00":
        assert runner.check_dispatch_gates(
            at(clock), 1, doc["meta"], min_mem_mb=8191, mem_reader=lambda: 8191)[0]


@pytest.mark.parametrize("started,finished,minutes,allowed,reason", [
    ("03:29:50", "03:30:10", 1, False, "cutoff"),
    ("03:28:40", "03:29:00", 21, True, "ready"),
    ("03:28:40", "03:29:01", 21, False, "hard_stop"),
])
def test_precheck_elapsed_time(runner, doc, monkeypatch, started, finished,
                              minutes, allowed, reason):
    freeze(runner, monkeypatch, at(started))
    def precheck():
        freeze(runner, monkeypatch, at(finished))
        return True, "ready"
    ok, detail = runner.check_dispatch_gates(
        at(started), minutes, doc["meta"], mem_reader=lambda: 8192, precheck=precheck)
    assert ok is allowed and reason in detail


@pytest.mark.parametrize("dry", [False, True])
def test_cli_precheck_crosses_cutoff(runner, monkeypatch, capsys, dry):
    freeze(runner, monkeypatch, at("03:29:50"))
    monkeypatch.setattr(runner, "read_mem_available_mb", lambda: 8192)
    def precheck(cmd):
        assert cmd == "offline-check"
        freeze(runner, monkeypatch, at("03:30:10"))
        return True, "ready"
    monkeypatch.setattr(runner, "run_precheck", precheck)
    result = runner.main(["--cases", "CAP1", "--precheck-cmd", "offline-check",
                          *(["--dry-run"] if dry else [])])
    captured = capsys.readouterr()
    assert (result == 0) is dry
    assert "gate=reject: cutoff" in captured.out and "B1-2" not in captured.err


def test_plan_filters_preserve_order(runner, doc):
    assert runner.build_night_plan(doc) == doc["cases"]
    sixth = runner.build_night_plan(doc, night=6)
    assert [c["id"] for c in sixth] == ["XL60_SINGLE", "XL_TTL"]
    assert runner.build_night_plan(doc, case_ids=["XL_TTL", "XL60_SINGLE"]) == sixth
    assert runner.build_night_plan(doc, night=6, case_ids=["XL_TTL"]) == sixth[1:]


@pytest.mark.parametrize("filters,reason", [
    ({"case_ids": ["UNKNOWN"]}, "UNKNOWN"),
    ({"night": 6, "case_ids": ["E1"]}, "empty"), ({"night": 3}, "empty"),
])
def test_plan_errors(runner, doc, filters, reason):
    with pytest.raises(ValueError, match=reason):
        runner.build_night_plan(doc, **filters)


def test_dry_run_cli_process(tmp_path):
    archive = tmp_path / "archive"
    proc = subprocess.run([sys.executable, str(SCRIPT), "--night", "6", "--dry-run",
                           "--archive-dir", str(archive)], capture_output=True, text=True,
                          timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "night/id/rounds/concurrency/state_mutating/estimated_minutes" in lines
    assert "6/XL60_SINGLE/1/1/false/80" in lines and "6/XL_TTL/2/2/false/55" in lines
    assert "gate=" in proc.stdout and not archive.exists()


@pytest.mark.parametrize("dry", [False, True])
def test_cli_outside_window(runner, monkeypatch, capsys, dry):
    freeze(runner, monkeypatch, at("21:59"))
    result = runner.main(["--night", "6", *(["--dry-run"] if dry else [])])
    assert (result == 0) is dry
    captured = capsys.readouterr()
    assert "window" in captured.out + captured.err


def test_cli_passes_gates_but_cannot_run(runner, monkeypatch, capsys):
    freeze(runner, monkeypatch, at("22:00"))
    monkeypatch.setattr(runner, "read_mem_available_mb", lambda: 16384)
    result = runner.main(["--cases", "CAP1", "--min-mem-mb", "8192",
                          "--precheck-cmd", shlex.join([sys.executable, "-c", "pass"])])
    assert result != 0 and "B1-2" in capsys.readouterr().err


@pytest.mark.parametrize("args,reason", [
    (["--night", "7"], "invalid choice"), (["--night", "0"], "invalid choice"),
    (["--cases", "UNKNOWN"], "UNKNOWN"), (["--night", "3"], "empty"),
    (["--cases", ""], "empty"),
])
def test_cli_bad_selection(runner, capsys, args, reason):
    with pytest.raises(SystemExit) as exc:
        runner.main([*args, "--dry-run"])
    assert exc.value.code != 0 and reason in capsys.readouterr().err
