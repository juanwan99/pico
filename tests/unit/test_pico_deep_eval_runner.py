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
    assert result != 0 and "pending_b1_3" in capsys.readouterr().err


@pytest.mark.parametrize("args,reason", [
    (["--night", "7"], "invalid choice"), (["--night", "0"], "invalid choice"),
    (["--cases", "UNKNOWN"], "UNKNOWN"), (["--night", "3"], "empty"),
    (["--cases", ""], "empty"),
])
def test_cli_bad_selection(runner, capsys, args, reason):
    with pytest.raises(SystemExit) as exc:
        runner.main([*args, "--dry-run"])
    assert exc.value.code != 0 and reason in capsys.readouterr().err


@pytest.fixture
def driver():
    spec = importlib.util.spec_from_file_location(
        "deep_driver", ROOT / "scripts/pico_deep_eval_runner.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_injected_clock(runner, doc, monkeypatch):
    freeze(runner, monkeypatch, at("12:00"))
    assert runner.check_dispatch_gates(at("22:00"), 1, doc["meta"],
        mem_reader=lambda: 8192, clock=lambda: at("22:00"))[0]


def test_archive_and_attachment_boundary(driver, tmp_path, monkeypatch):
    from types import SimpleNamespace
    dirs = [driver.create_batch_dir(tmp_path, at("22:00")) for _ in range(3)]
    assert len(set(dirs)) == 3
    suffixes = iter([dirs[0].name[-6:], "abcdef"])
    monkeypatch.setattr(driver.uuid, "uuid4", lambda: SimpleNamespace(hex=next(suffixes)))
    assert driver.create_batch_dir(tmp_path, at("22:00")).name.endswith("abcdef")
    (dirs[0] / "history").write_text("keep")
    source = tmp_path / "input"
    source.mkdir()
    for name in ("scores.csv", "later.csv", "truth.json"):
        (source / name).write_text(name)
    assert driver.collect_turn_attachments(source, ["scores.csv"]) == [source / "scores.csv"]
    for name in ("truth.json", "TRUTH.JSON", "../truth.json", "../input/scores.csv"):
        with pytest.raises(ValueError):
            driver.collect_turn_attachments(source, [name])
    (source / "alias.csv").symlink_to(source / "truth.json")
    with pytest.raises(ValueError):
        driver.collect_turn_attachments(source, ["alias.csv"])
    assert (dirs[0] / "history").read_text() == "keep"


@pytest.mark.parametrize("night", [3, 4, 5])
def test_legacy_sources(driver, doc, night):
    plan = driver.load_legacy_plan(night, doc["meta"])
    assert plan and all(Path(c["source"]).is_file() for c in plan)
    assert all(c["turns"] == driver.legacy_case(c)["turns"] for c in plan)
    if night == 3:
        assert {c["group"] for c in plan} == {"R", "A", "B"}
        assert "R00" not in {c["id"] for c in plan}
    if night == 4:
        assert len(plan) == 5 and sum(c["rounds"] for c in plan) == 50
        assert all(driver.effective_concurrency(c, doc["meta"]) == 2 for c in plan)
    if night == 5:
        assert all(c["id"].startswith("LX") for c in plan)


@pytest.mark.parametrize("mutating,limit", [(False, 2), (True, 1)])
def test_bounded_dispatch(driver, runner, doc, tmp_path, mutating, limit):
    import threading
    barrier = threading.Barrier(limit)
    active = maximum = 0
    lock = threading.Lock()
    def execute(case, out, evidence):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        barrier.wait(timeout=2)
        with lock:
            active -= 1
        evidence.update(dict.fromkeys(driver.checkers.REDLINES, 0))
        evidence["status"] = "succeeded"
        return {"ok": True}
    case = dict(doc["cases"][0], group="N", rounds=6, state_mutating=mutating)
    result = driver.run_plan([case], tmp_path, doc["meta"], executor=execute,
        clock=lambda: at("22:00"), overlap=runner.is_window_overlap)
    assert maximum == limit and len(result) == 6 and all(r["ok"] for r in result)


@pytest.mark.parametrize("finish", ["03:50:01", "04:10"])
def test_overlap_stops_dispatch(driver, runner, doc, tmp_path, finish):
    now = [at("22:00")]
    def execute(case, out, evidence):
        now[0] = at(finish)
        return {"ok": True}
    case = dict(doc["cases"][0], rounds=3, concurrency=1)
    rows = driver.run_plan([case, case], tmp_path, doc["meta"], executor=execute,
        clock=lambda: now[0], overlap=runner.is_window_overlap)
    assert len(rows) == 1 and rows[0]["evidence"]["window_overlap"]
    assert json.loads(next(tmp_path.glob("runs/*/*/evidence.json")).read_text())["window_overlap"]


@pytest.mark.parametrize("cid,reason", [("CAP1", "pending_b1_3"), ("DF1_RECOVER", "pending_b1_3"),
    ("DR1", "pending_b1_3"), ("XL_TTL", "pending_b1_3"),
    ("FB_CONC", "pending_b1_3"), ("E1", "pending_b2"), ("FB1", "broken IO")])
def test_pending_and_errors(driver, runner, doc, tmp_path, cid, reason):
    def execute(*args):
        raise OSError("broken IO")
    case = next(c for c in doc["cases"] if c["id"] == cid)
    rows = driver.run_plan([case], tmp_path, doc["meta"], executor=execute,
        clock=lambda: at("22:00"), overlap=runner.is_window_overlap)
    assert not rows[0]["ok"] and reason in rows[0]["evidence"]["error_message"]
    assert rows[0]["evidence"]["crashes"] == (1 if cid == "FB1" else 0)
    assert all(next(tmp_path.glob(f"runs/*/*/{name}.json")).is_file()
               for name in ("meta", "evidence", "grade"))


@pytest.mark.parametrize("failure", [None, "upload", "download", "grade"])
def test_multiturn_generated_truth(driver, runner, doc, tmp_path, monkeypatch, failure):
    uploaded, graded = [], []
    class Client:
        def __init__(self):
            self.n = 0
        def upload(self, conv, name, raw):
            if failure == "upload":
                raise driver.lte.httpx.ReadTimeout("upload failed")
            uploaded.append(name)
        def chat(self, conv, prompt, **kwargs):
            self.n += 1
            return "draft", 9999
        def artifacts(self, conv):
            return [{"id": "same", "title": "draft.csv", "kind": "csv"}]
        def download(self, aid):
            if failure == "download":
                raise OSError("download failed")
            return str(self.n).encode()
        def tasks(self, conv):
            return [{"latest_run": {"id": str(i)}} for i in range(1, self.n + 1)]
        def run(self, rid):
            return {"status": "succeeded"}
        def events(self, rid):
            return [{"type": "run.timing", "payload": {
                "ms": {"agent_end": 2000}, "rounds_ms": [[1000, 1500]]}}]
    def grade(case, out, truth, evidence):
        if failure == "grade":
            raise ValueError("grade failed")
        graded.append(truth)
        assert (out / "turns/R01/draft.csv").read_text() == "1"
        assert (out / "turns/R02/draft.csv").read_text() == "2"
        assert (out / "draft.csv").read_text() == "2"
        assert evidence["active_work_seconds"] == 2
        return {"ok": True}
    monkeypatch.setattr(driver.checkers, "grade_case", grade)
    case = dict(doc["cases"][1], rounds=1)
    case["turns"] = case["turns"][:2]
    case["turns"][1] = {"prompt": "定稿后再改，交付修订版。"}
    rows = driver.run_plan([case], tmp_path, doc["meta"], client_factory=lambda c, uid: Client(),
        clock=lambda: at("22:00"), overlap=runner.is_window_overlap)
    if failure:
        assert not rows[0]["ok"] and rows[0]["evidence"]["crashes"] == 1
        assert f"{failure} failed" in rows[0]["evidence"]["error_message"]
        return
    assert graded[0]["seed"] == 20261203 and "truth.json" not in uploaded
    assert uploaded == ["teachers.csv", "budget.csv"] and not rows[0]["ok"]
    assert "lock_leaks" in rows[0]["grade"]["unobserved"]
    assert len(list(tmp_path.glob("runs/*/*/meta.json"))) == 1
    saved = json.loads(next(tmp_path.glob("runs/*/*/meta.json")).read_text())
    assert {"revision", "harness_revision", "case", "run_uid", "model", "seed"} <= saved.keys()
    assert saved["case"] == case and saved["seed"] == 20261203


@pytest.mark.parametrize("port,key", [(18765, "synthetic"), (18800, "")])
def test_default_stack_rejects_production_or_missing_key(driver, tmp_path, monkeypatch, port, key):
    env = tmp_path / "api.env"
    env.write_text(f"PICO_OPENAI_PROXY_KEY={key}\n")
    monkeypatch.setattr(driver.subprocess, "check_output", lambda *a, **kw: json.dumps({
        "base": f"http://127.0.0.1:{port}", "env": str(env)}))
    with pytest.raises(ValueError, match="18765|PICO_OPENAI_PROXY_KEY"):
        driver.stack_factory("offline", 0, "pico-deep")


def test_setup_failure_archived(driver, runner, doc, tmp_path, monkeypatch):
    def broken(*args):
        raise OSError("isolated stack info unavailable")
    monkeypatch.setattr(driver, "stack_factory", broken)
    rows = driver.run_plan([dict(doc["cases"][0], rounds=1)], tmp_path, doc["meta"],
        clock=lambda: at("22:00"), overlap=runner.is_window_overlap)
    assert not rows[0]["ok"] and rows[0]["evidence"]["crashes"] == 1
    assert "stack info unavailable" in rows[0]["evidence"]["error_message"]
    def legacy(c, out, evidence):
        capture = driver._Capture(type("Legacy", (), {"chat": staticmethod(broken)})(), out, evidence)
        with pytest.raises(OSError):
            capture.chat("offline", "prompt")
        return {"ok": True}
    rows = driver.run_plan([dict(doc["cases"][0], rounds=1)], tmp_path, doc["meta"], executor=legacy)
    assert not rows[0]["ok"] and rows[0]["evidence"]["crashes"] == 1


def test_each_dispatch_gate_and_empty_plan(driver, doc, tmp_path):
    calls = []
    case = dict(doc["cases"][0], rounds=3, concurrency=1)
    def gate(c):
        calls.append(c["id"])
        return len(calls) == 1, "cutoff reached"
    rows = driver.run_plan([case], tmp_path, doc["meta"], gate=gate,
        executor=lambda *a: {"ok": True}, clock=lambda: at("22:00"))
    assert len(rows) == 1 and len(calls) == 2
    assert "cutoff" in json.loads((tmp_path / "dispatch_rejected.json").read_text())["reason"]
    assert driver.run_plan([], tmp_path, doc["meta"]) == []


@pytest.mark.parametrize("ok", [False, True])
def test_real_cli_wires_stack_and_nonzero(runner, monkeypatch, tmp_path, ok):
    monkeypatch.setattr(runner, "read_mem_available_mb", lambda: 16384)
    def run(plan, batch, meta, **kwargs):
        assert batch.parent == tmp_path and kwargs["stack"] == "offline"
        assert (kwargs["idx"], kwargs["model"], kwargs["seed"]) == (1, "test-model", 7)
        assert kwargs["gate"](plan[0])[0]
        return [{"ok": ok}]
    monkeypatch.setattr(runner.driver, "run_plan", run)
    assert runner.main(["--cases", "XL60_MULTI", "--stack", "offline", "--idx", "1",
        "--model", "test-model", "--seed", "7", "--archive-dir", str(tmp_path)]) == int(not ok)


def test_observer_preserves_earlier_failure(driver, tmp_path):
    from types import SimpleNamespace
    client = SimpleNamespace(
        tasks=lambda c: [{"latest_run": {"id": i}} for i in (1, 2)],
        run=lambda i: {"status": "failed" if i == 1 else "succeeded",
                       "error": "upstream timeout" if i == 1 else ""},
        events=lambda i: [])
    evidence = {"run_ids": [], "status": "pending", "error_message": ""}
    driver._observe(client, "offline", evidence, tmp_path)
    assert evidence["status"] == "failed" and evidence["error_message"] == "upstream timeout"
    assert evidence["run_ids"] == [1, 2]
