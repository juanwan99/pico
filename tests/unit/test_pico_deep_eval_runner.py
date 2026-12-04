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
def driver(runner): return runner.driver
@pytest.fixture
def client(driver):
    import threading
    from types import SimpleNamespace
    class Client:
        def __init__(self):
            self.n, self.fail, self.uploaded, self.running = 0, None, [], False
            self.monitor, self.base, self.headers = self, "http://127.0.0.1:18800", {}
            self.done = threading.Event()
            self.client = SimpleNamespace(close=lambda: None, post=self.cancel)
        def cancel(self, *a, **kw):
            self.running = False; self.done.set()
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None)
        def upload(self, conv, name, raw):
            if self.fail == "upload" or (self.n and self.fail == "upload_later"):
                raise OSError("upload failed")
            self.uploaded.append(name)
        def chat(self, *a, **kw): self.n += 1; return "draft", 9999
        def artifacts(self, c): return [{"id": "same", "title": "draft.csv", "kind": "csv"}]
        def download(self, aid):
            if self.fail == "download" or (self.n == 2 and self.fail == "download_later"):
                raise OSError("download failed")
            return str(self.n).encode()
        def workspace(self, c): return {"idle": not self.running, "files": []}
        def leftovers(self, ids): return ["box"] if self.running else []
        def container_runs(self, conv): return {box: "1" for box in self.leftovers([])}
        def close_sandbox(self, ids, deadline): return {sid: {"absent": True} for sid in ids}
        def grade(self, case, out, truth, evidence, deadline):
            return driver.checkers.grade_case(case, out, truth, evidence)
        def billing(self, r): return {"points": "1"}
        def tasks(self, c):
            return [{"latest_run": None}] + [{"latest_run": {"id": str(i)}}
                                            for i in range(1, max(self.n, 1) + 1)]
        def run(self, r): return {"id": r, "status": "running" if self.running else "succeeded"}
        def events(self, r):
            return [{"type": "agent.step", "payload": {"phase": phase},
                     "created_at": f"2026-12-04T22:00:0{second}+08:00"}
                    for phase, second in [("model", 0), ("turn_end", 1)]] + [
                        {"type": "compaction.end", "payload": {}},
                        {"type": "run.timing", "payload": {"ms": {"done": 1000},
                         "rounds_ms": [[0, 100]]}, "created_at": "2026-12-04T22:00:01+08:00"}]
    return Client()
@pytest.fixture
def run(driver, runner, doc, tmp_path):
    return lambda cases, **kw: driver.run_plan(cases, tmp_path, doc["meta"],
        clock=lambda: at("22:00"), overlap=runner.is_window_overlap, **kw)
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
    for name in ("scores.csv", "later.csv", "truth.json"): (tmp_path / name).write_text(name)
    assert driver.collect_turn_attachments(tmp_path, ["scores.csv"]) == [tmp_path / "scores.csv"]
    (tmp_path / "alias.csv").symlink_to(tmp_path / "truth.json")
    for name in ("truth.json", "TRUTH.JSON", "../truth.json", "../input/scores.csv", "alias.csv"):
        with pytest.raises(ValueError): driver.collect_turn_attachments(tmp_path, [name])
    assert (dirs[0] / "history").read_text() == "keep"
@pytest.mark.parametrize("night", [3, 4, 5])
def test_legacy_sources(driver, doc, night):
    plan = driver.load_legacy_plan(night, doc["meta"])
    assert plan and all(Path(c["source"]).is_file() for c in plan)
    assert all(c["turns"] == driver.legacy_case(c)["turns"] for c in plan)
    if night == 3: assert {c["group"] for c in plan} == {"R", "A", "B"} and "R00" not in str(plan)
    if night == 4: assert len(plan) == 5 and sum(c["rounds"] for c in plan) == 50
    if night == 5: assert all(c["id"].startswith("LX") for c in plan)
@pytest.mark.parametrize("mutating,limit,loss", [(False, 2, 0), (True, 1, 0), (False, 2, 1)])
def test_bounded_dispatch(driver, doc, run, mutating, limit, loss):
    import threading
    barrier, lock, counts = threading.Barrier(limit), threading.Lock(), [0, 0]
    def execute(case, out, evidence):
        with lock: counts[0] += 1; counts[1] = max(counts)
        barrier.wait(timeout=2)
        with lock: counts[0] -= 1
        evidence.update(dict.fromkeys(driver.checkers.REDLINES, 0),
                        lost_results_without_notice=loss)
        evidence["status"] = "succeeded"; return {"ok": True}
    case = dict(doc["cases"][0], group="N", rounds=6, state_mutating=mutating)
    assert driver.effective_concurrency(case, doc["meta"]) == limit
    rows = run([case], executor=execute)
    assert (counts[1], len(rows), {r["ok"] for r in rows}) == (limit, 6, {not loss})
@pytest.mark.parametrize("finish", ["03:50:01", "04:10"])
def test_overlap_stops_dispatch(driver, runner, doc, tmp_path, finish):
    now = [at("22:00")]
    def execute(c, o, e): now[0] = at(finish); return {"ok": True}
    case = dict(doc["cases"][0], rounds=3, concurrency=1)
    rows = driver.run_plan([case, case], tmp_path, doc["meta"], executor=execute,
        clock=lambda: now[0], overlap=runner.is_window_overlap)
    assert len(rows) == 1 and rows[0]["evidence"]["window_overlap"]
    assert json.loads(next(tmp_path.glob("runs/*/*/evidence.json")).read_text())["window_overlap"]
@pytest.mark.parametrize("cid,reason", [("CAP1", "pending_b1_3"), ("DF1_RECOVER", "pending_b1_3"),
    ("DR1", "pending_b1_3"), ("XL_TTL", "pending_b1_3"), ("FB_CONC", "pending_b1_3"),
    ("E1", "pending_b2"), ("FB1", "broken IO")])
def test_pending_and_errors(doc, run, tmp_path, cid, reason):
    def execute(*a): raise OSError("broken IO")
    rows = run([next(c for c in doc["cases"] if c["id"] == cid)], executor=execute)
    assert not rows[0]["ok"] and reason in rows[0]["evidence"]["error_message"]
    assert rows[0]["evidence"]["crashes"] == int(cid == "FB1")
    assert all(next(tmp_path.glob(f"runs/*/*/{n}.json")).is_file()
               for n in ("meta", "evidence", "grade"))
@pytest.mark.parametrize("failure",
    [None, "upload", "download", "grade", "upload_later", "download_later"])
def test_multiturn_generated_truth(driver, doc, run, tmp_path, monkeypatch, client, failure):
    graded, client.fail = [], failure
    def grade(case, out, truth, evidence):
        if failure == "grade": raise ValueError("grade failed")
        graded.append(truth)
        assert [(out / f"turns/R0{i}/draft.csv").read_text() for i in (1, 2)] == ["1", "2"]
        assert (out / "draft.csv").read_text() == "2" and evidence["active_work_seconds"] == 2
        return {"ok": True}
    monkeypatch.setattr(driver.checkers, "grade_case", grade)
    case = dict(doc["cases"][1], rounds=1, turns=[doc["cases"][1]["turns"][0],
        {"prompt": "定稿后再改", "attachments": ["supplement_budget.csv"]}])
    row = run([case], client_factory=lambda c, uid: client)[0]; out = Path(row["path"])
    if failure:
        assert not row["ok"] and row["evidence"]["crashes"] == 1
        assert f"{failure.split('_')[0]} failed" in row["evidence"]["error_message"]
        if failure.endswith("later"):
            records = json.loads((out / "observations.json").read_text())
            assert "1" in records and row["evidence"]["compactions"] >= 1
            assert (out / "artifacts/turns/R01/draft.csv").read_text() == "1"
        return
    assert graded[0]["seed"] == 20261203 and "truth.json" not in client.uploaded and row["ok"]
    assert client.uploaded == ["teachers.csv", "budget.csv", "supplement_budget.csv"]
    assert all(row["evidence"][key] == 0 for key in driver.checkers.REDLINES)
    saved = json.loads((out / "meta.json").read_text())
    assert {"revision", "harness_revision", "case", "run_uid", "model", "seed"} <= saved.keys()
    assert saved["case"] == case and saved["seed"] == 20261203
@pytest.mark.parametrize("port,key", [(18765, "synthetic"), (18800, "")])
def test_default_stack_rejects_production_or_missing_key(driver, tmp_path, monkeypatch, port, key):
    env = tmp_path / "api.env"; env.write_text(f"PICO_OPENAI_PROXY_KEY={key}\n")
    monkeypatch.setattr(driver.subprocess, "check_output", lambda *a, **kw: json.dumps({
        "base": f"http://127.0.0.1:{port}", "env": str(env)}))
    with pytest.raises(ValueError, match="18765|PICO_OPENAI_PROXY_KEY"):
        driver.stack_factory("offline", 0, "pico-deep")
def test_setup_failure_archived(driver, doc, run, monkeypatch, client, tmp_path):
    def broken(*args): raise OSError("isolated stack info unavailable")
    monkeypatch.setattr(driver, "stack_factory", broken)
    row = run([dict(doc["cases"][0], rounds=1)])[0]
    assert not row["ok"] and row["evidence"]["crashes"] == 1
    assert "stack info unavailable" in row["evidence"]["error_message"]
    client.chat = broken
    evidence = {"error_message": "", "crashes": 0, "run_ids": [], "status": "pending"}
    with pytest.raises(OSError):
        driver._Capture(client, tmp_path, evidence).chat("offline", "prompt")
    assert evidence["crashes"] == 1 and "stack info unavailable" in evidence["error_message"]
def test_each_dispatch_gate_and_empty_plan(driver, doc, run, tmp_path):
    calls = []
    def gate(c): calls.append(c["id"]); return len(calls) == 1, "cutoff reached"
    rows = run([dict(doc["cases"][0], rounds=3, concurrency=1)], gate=gate,
               executor=lambda *a: {"ok": True})
    assert len(rows) == 1 and len(calls) == 2
    assert "cutoff" in json.loads((tmp_path / "dispatch_rejected.json").read_text())["reason"]
    assert driver.run_plan([], tmp_path, doc["meta"]) == []
@pytest.mark.parametrize("ok", [False, True])
def test_real_cli_wires_stack_and_nonzero(runner, monkeypatch, tmp_path, ok):
    monkeypatch.setattr(runner, "read_mem_available_mb", lambda: 16384)
    def run(plan, batch, meta, **kw):
        assert batch.parent == tmp_path and kw["stack"] == "offline"
        assert (kw["idx"], kw["model"], kw["seed"]) == (1, "test-model", 7)
        assert kw["gate"](plan[0])[0]; return [{"ok": ok}]
    monkeypatch.setattr(runner.driver, "run_plan", run)
    assert runner.main(["--cases", "XL60_MULTI", "--stack", "offline", "--idx", "1",
        "--model", "test-model", "--seed", "7", "--archive-dir", str(tmp_path)]) == int(not ok)
@pytest.mark.parametrize("mode", ["attachment", "resume", "early_failure"])
def test_review_observation(driver, tmp_path, client, mode):
    client.tasks = lambda c: ([{"latest_run": None}] if mode == "attachment" else []) + [
        {"latest_run": {"id": str(i)}} for i in (1, 2)]
    client.run = lambda r: {"id": r, "status": "failed" if r == "1" and mode == "early_failure"
                           else "succeeded", "error": "upstream timeout" if r == "1" else ""}
    client.events = lambda r: [{"type": kind, "payload": p,
        "created_at": f"2026-12-04T22:00:{second:02d}+08:00"} for kind, p, second in [
        ("agent.step", {"phase": "model"}, 0), ("tool.call", {"tool": "read", "call_id": "x"}, 1),
        ("tool.result", {"call_id": "x"}, 2), ("agent.step", {"phase": "model"}, 12),
        ("agent.step", {"phase": "turn_end"}, 14), ("run.timing", {
            "ms": {"done": 14000}, "rounds_ms": [[0, 500], [12000, 13000]]}, 14)]]
    evidence = {"run_ids": [], "status": "pending", "error_message": "", "login_attempted": False}
    driver._observe(client, "offline", evidence, tmp_path)
    assert evidence["run_ids"] == ["1", "2"] and evidence["active_work_seconds"] == 8
    if mode == "early_failure": assert evidence["status"] == "failed"
    driver._observe(client, "offline", evidence, tmp_path)
    assert evidence["active_work_seconds"] == 8 and evidence["error_message"] == "upstream timeout"
@pytest.mark.parametrize("failed", [False, True])
def test_review_execution_guard(driver, client, failed):
    import threading
    import time
    from contextlib import nullcontext
    client.running, stop, evidence = True, threading.Event(), {"error_message": ""}
    with (pytest.raises(OSError) if failed else nullcontext()), \
            driver.execution_guard(client, "offline", evidence, time.monotonic() + .02, stop):
        if failed: raise OSError("stream timeout")
        assert client.done.wait(1), "heartbeats bypassed hard deadline"
    assert client.done.is_set() and evidence["hung_or_zombies"] == evidence["lock_leaks"] == 0
    assert failed or stop.is_set()
def test_review_workspace_paths(driver, client, tmp_path):
    import hashlib
    raw = b"synthetic"; client.n = 1
    client.artifacts = lambda c: [{"id": "a", "title": "class.docx", "kind": "docx"}]
    client.download = lambda a: raw
    client.workspace = lambda c: {"idle": True, "files": [{"path": "outputs/diagnoses/class.docx",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "delivery_sha256": hashlib.sha256(raw).hexdigest()}]}
    evidence = {"completed_turns": 0, "fake_deliveries": 0, "run_ids": [], "status": "pending",
                "error_message": "", "login_attempted": False}
    driver._Capture(client, tmp_path / "artifacts", evidence).chat("offline", "prompt")
    assert (tmp_path / "artifacts/diagnoses/class.docx").read_bytes() == raw
    assert (tmp_path / "artifacts/turns/R01/diagnoses/class.docx").read_bytes() == raw


@pytest.mark.parametrize("cid", ["LH1", "LX2"])
def test_revision_checker_shares_execution_deadline(driver, doc, tmp_path, client, monkeypatch, cid):
    import io
    import zipfile
    from types import SimpleNamespace
    calls = []
    case = next(c for c in driver.load_legacy_plan(5 if cid == "LX2" else 3, doc["meta"])
                if c["id"] == cid)
    original = driver.legacy_case(case)
    # One turn reaches the same hidden checker without spending time generating attachments.
    original = dict(original, turns=[{"prompt": "synthetic project"}])
    monkeypatch.setattr(driver, "legacy_case", lambda c: original)
    client.timeout_s = 1
    name = original["expect"]["files"][0]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf: zf.writestr("project/readme.txt", "synthetic")
    client.artifacts = lambda c: [{"id": "a", "title": name, "kind": "zip"}]
    client.download = lambda a: buf.getvalue()
    def docker(args, **kw):
        calls.append((args, kw))
        if args[:2] == ["docker", "run"]:
            assert 0 < kw["timeout"] < 1, "checker kept its old 420-second timeout"
            import threading
            threading.Event().wait(kw["timeout"])
            raise subprocess.TimeoutExpired(args, kw["timeout"])
        if args[:2] == ["docker", "ps"]:
            return SimpleNamespace(stdout="checker-container\n", returncode=0)
        return SimpleNamespace(stdout="", returncode=0)
    monkeypatch.setattr(driver.lte.subprocess, "run", docker)
    rows = driver.run_plan([dict(case, rounds=2, concurrency=1)], tmp_path, doc["meta"],
        client_factory=lambda c, uid: client, clock=lambda: at("03:44:59.9"))
    assert len(rows) == 1 and not rows[0]["ok"]
    assert "checker deadline" in rows[0]["evidence"]["error_message"]
    launch = next(args for args, _ in calls if args[:2] == ["docker", "run"])
    assert "--name" in launch and "--label" in launch
    assert any(args[:3] == ["docker", "rm", "-f"] for args, _ in calls)
    assert next(tmp_path.glob("runs/*/*/observations.json")).is_file()


@pytest.mark.parametrize("expired,count", [(False, 1), (False, 2), (True, 1)])
def test_revision_checker_process_and_container_cleanup(driver, tmp_path, monkeypatch, expired,
                                                      count):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    lte = driver.lte
    out = tmp_path / "out"; out.mkdir()
    case = {"expect": {"check": {"script": "lh1_gradebook.py"}}}
    calls, processes = [], []
    real_run, real_popen = subprocess.run, subprocess.Popen
    def launch(args, **kw):
        if args[:2] != ["docker", "run"]: return real_popen(args, **kw)
        p = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw)
        processes.append(p); return p
    def docker(args, **kw):
        calls.append(args)
        if args[:2] == ["docker", "run"]: return real_run(args, **kw)
        return SimpleNamespace(stdout=args[-1].split("=")[-1], returncode=0)
    monkeypatch.setattr(lte.subprocess, "run", docker)
    monkeypatch.setattr(lte.subprocess, "Popen", launch)
    started = time.monotonic()
    def check(_):
        with pytest.raises(TimeoutError, match="checker deadline"):
            lte.run_checker(case, out, lte.CaseResult(case="LH1"), "image", "runsc",
                            deadline=started + (-1 if expired else .3))
    with ThreadPoolExecutor(max_workers=count) as pool: list(pool.map(check, range(count)))
    assert time.monotonic() - started < 2
    assert all(p.poll() is not None for p in processes)
    assert bool(processes) is not expired
    assert expired or any(args[:3] == ["docker", "rm", "-f"] for args in calls)
    names = [args[args.index("--name") + 1] for args in calls if args[:2] == ["docker", "run"]]
    assert len(set(names)) == len(names) == (0 if expired else count)
    assert sorted(args[-1] for args in calls if args[:3] == ["docker", "rm", "-f"]) == sorted(names)


@pytest.mark.parametrize("tamper", [False, True])
def test_revision_infozip_normalization(driver, doc, run, client, tmp_path, monkeypatch, tamper,
                                      capsys):
    import hashlib
    import io
    import struct
    import zipfile
    from types import SimpleNamespace

    import httpx
    from pico_orchestrator.artifact_types import zip_with_utf8_flag
    from pico_orchestrator.true_pi import runner as workspace_runner
    # Info-ZIP emits UTF-8 bytes but leaves bit 11 clear in both ZIP headers.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf: zf.writestr("classfund/春游.csv", "synthetic,100\n")
    raw = bytearray(buf.getvalue())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = raw.index(signature) + offset
        struct.pack_into("<H", raw, pos, struct.unpack_from("<H", raw, pos)[0] & ~0x800)
    raw = bytes(raw); delivered = zip_with_utf8_flag(raw)
    assert hashlib.sha256(raw).digest() != hashlib.sha256(delivered).digest()
    file = {"path": "outputs/projects/classfund.zip", "sha256": hashlib.sha256(raw).hexdigest()}
    def get(url, **kw):
        assert kw["trust_env"] is False and kw["timeout"] <= 5
        return httpx.Response(200, request=httpx.Request("GET", url), **(
            {"json": {"files": [dict(file)]}} if url.endswith("/outputs") else {"content": raw}))
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(workspace_runner, "WorkspaceKey", SimpleNamespace(
        for_run=lambda **kw: SimpleNamespace(path=lambda: "synthetic/workspace")))
    monkeypatch.setattr(workspace_runner, "runner_url", lambda: "http://offline")
    monkeypatch.setattr(workspace_runner, "runner_token", lambda: "synthetic")
    monkeypatch.setattr(sys, "argv", ["probe", "synthetic", "conversation"])
    exec(driver._WORKSPACE_PROBE, {})  # noqa: S102 — repository probe, HTTP is stubbed above
    workspace = json.loads(capsys.readouterr().out)
    assert workspace["files"][0]["sha256"] == file["sha256"]
    assert workspace["files"][0]["delivery_sha256"] == hashlib.sha256(delivered).hexdigest()
    client.workspace = lambda c: workspace
    client.artifacts = lambda c: [{"id": "a", "title": "classfund.zip", "kind": "zip"}]
    client.download = lambda a: delivered + (b"corrupt" if tamper else b"")
    monkeypatch.setattr(driver.checkers, "grade_case", lambda *args: {"ok": True})
    case = dict(doc["cases"][0], generator=None, rounds=1,
                turns=[{"prompt": "synthetic project", "attachments": []}])
    row = run([case], client_factory=lambda c, uid: client)[0]
    assert row["evidence"]["lost_results_without_notice"] == int(tamper)
    assert row["ok"] is not tamper
    if not tamper:
        for prefix in ("", "turns/R01/"):
            assert (Path(row["path"]) / f"artifacts/{prefix}projects/classfund.zip").read_bytes() == delivered


@pytest.mark.parametrize("seconds,resume", [(1850, False), (3650, False), (1850, True),
                                           (1850, "retry")])
@pytest.mark.asyncio
async def test_revision_raw_model_timing(driver, tmp_path, client, seconds, resume):
    from datetime import timedelta

    from pico_orchestrator.true_pi.runtime import _FailoverGate
    from pico_orchestrator.true_pi.timing import TurnTiming
    events, now = [], [0]
    def stamp(t): return (at("22:00") + timedelta(seconds=t)).isoformat()
    async def emit(kind, payload):
        events.append({"type": kind, "payload": payload, "created_at": stamp(now[0])})
    gate, timing = _FailoverGate(emit, ""), TurnTiming(0)
    timing.see("turn_start", {}, 0)
    await gate.emit("agent.step", {"phase": "model"})
    now[0] = 90; timing.see("text_delta", {}, now[0])
    await gate.emit("message.delta", {"text": "draft"})
    now[0] = seconds; timing.see("agent_end", {}, now[0])
    await gate.emit("agent.end" if resume == "retry" else "agent.settled", {"will_retry": True})
    if resume:
        await gate.emit("model.retry" if resume == "retry" else "run.resume",
                        {"delay_ms": 120000} if resume == "retry" else {"wait_seconds": 120})
        now[0] += 120; timing.see("turn_start", {}, now[0])
        await gate.emit("agent.step", {"phase": "model"})
        now[0] += 20; timing.see("text_delta", {}, now[0])
        now[0] += 80; timing.see("agent_end", {}, now[0])
        await gate.emit("agent.settled", {})
    now[0] += 5
    await gate.emit("run.timing", timing.payload(now[0]))
    client.tasks = lambda c: [{"latest_run": {"id": "1"}}]
    client.events = lambda r: events
    evidence = {"run_ids": [], "status": "pending", "error_message": "", "login_attempted": False}
    driver._observe(client, "offline", evidence, tmp_path)
    assert evidence["active_work_seconds"] == seconds + (100 if resume else 0)
    assert json.loads((tmp_path / "observations.json").read_text())["1"]["events"] == events


def test_revision_missing_raw_timing_stays_unknown(driver):
    assert driver._active_seconds([]) is None


def test_revision_deadline_stops_dispatch_even_if_timer_is_delayed(driver, client, monkeypatch):
    import threading
    from types import SimpleNamespace
    monkeypatch.setattr(driver.threading, "Timer", lambda *a: SimpleNamespace(
        start=lambda: None, cancel=lambda: None, join=lambda: None))
    monkeypatch.setattr(driver.time, "monotonic", lambda: 2)
    stop = threading.Event()
    with driver.execution_guard(client, "offline", {"error_message": ""}, 1, stop): pass
    assert stop.is_set()


@pytest.fixture
def evidence(driver):
    e = dict.fromkeys(driver.REDLINES, 0)
    e.update(status="pending", error_message="", run_ids=[], login_attempted=False,
             sandbox_session_ids=[], completed_turns=0, visited_urls=[])
    return e


@pytest.mark.parametrize("failure", ["tasks", "run", "cancel"])
def test_round3_1_monitor_failure_still_cleans(driver, client, evidence, monkeypatch, failure):
    from contextlib import nullcontext
    from types import SimpleNamespace
    client.running = True
    now = [0]
    monkeypatch.setattr(driver.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(driver.threading, "Event", lambda: SimpleNamespace(
        wait=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    def broken(*a, **kw): raise OSError("monitor 502/timeout")
    if failure == "cancel": client.client.post = broken
    else: setattr(client, failure, broken)
    removed = []
    def remove(args, **kw): removed.extend(args[3:]); client.running = False; return b""
    monkeypatch.setattr(driver.subprocess, "check_output", remove)
    with (nullcontext() if failure == "cancel" else pytest.raises(TimeoutError)):
        driver._quiesce(client, "offline", evidence, .3, cancel=True)
    assert client.done.is_set() is (failure != "cancel") and removed == ["box"]
    assert "monitor 502/timeout" in str(evidence["cleanup_errors"])
    assert evidence["crashes"] == 1


def test_round3_1_watchdog_survives_cleanup(driver, client, evidence, monkeypatch):
    import threading
    import time
    from types import SimpleNamespace
    cancelled, checks = [], []
    monkeypatch.setattr(driver.threading, "Timer", lambda *a: SimpleNamespace(
        start=lambda: None, cancel=lambda: cancelled.append(True), join=lambda: None))
    def quiesce(*a, **kw): checks.append(not cancelled)
    monkeypatch.setattr(driver, "_quiesce", quiesce)
    with driver.execution_guard(client, "offline", evidence, time.monotonic() + 1,
                                threading.Event()): pass
    assert checks == [True]


def test_round3_2_close_only_observed_sessions(driver, client, evidence, tmp_path):
    import time
    sessions = {"sbox_browser": True, "sbox_office": True, "sbox_other": True}
    original = client.events
    client.events = lambda rid: original(rid) + [
        {"type": "sandbox.session", "payload": {"session_id": sid, "url": url}}
        for sid, url in [("sbox_browser", "https://www.gov.cn/a"),
                         ("sbox_office", "sandbox://docx/report")]]
    def close(ids, deadline):
        assert deadline > time.monotonic()
        for sid in ids: sessions[sid] = False
        return {sid: {"absent": not sessions[sid]} for sid in ids}
    client.close_sandbox = close
    driver._observe(client, "offline", evidence, tmp_path)
    driver._quiesce(client, "offline", evidence, time.monotonic() + 1)
    assert sessions == {"sbox_browser": False, "sbox_office": False, "sbox_other": True}
    assert set(evidence["cleanup"]["sandbox"]) == {"sbox_browser", "sbox_office"}


def test_round3_3_grade_is_inside_guard(driver, doc, run, client, monkeypatch):
    closed = []
    client.client.close = lambda: closed.append(True)
    def grade(*args):
        assert not closed, "new-case grading escaped execution_guard"
        return {"ok": True}
    monkeypatch.setattr(driver.checkers, "grade_case", grade)
    case = dict(doc["cases"][0], rounds=1, generator=None, turns=[{"prompt": "synthetic"}])
    assert run([case], client_factory=lambda *a: client)[0]["ok"]


def test_round3_3_grade_kills_recalc_process_group(driver, client, tmp_path, monkeypatch):
    import os
    import select
    import time
    real_popen, children, pidfds = subprocess.Popen, [], []
    code = ("import subprocess, sys, time; "
            "p=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "print(p.pid, flush=True); time.sleep(30)")
    def launch(args, **kw):
        p = real_popen([sys.executable, "-c", code], **kw); children.append(p)
        pidfds.append(os.pidfd_open(int(p.stdout.readline()))); return p
    monkeypatch.setattr(driver.subprocess, "Popen", launch)
    with pytest.raises(TimeoutError, match="grade deadline"):
        driver._StackPico.grade(client, {}, tmp_path, None, {}, time.monotonic() + .4)
    assert children and all(p.poll() is not None for p in children)
    for fd in pidfds:
        try:
            poll = select.poll(); poll.register(fd, select.POLLIN)
            assert poll.poll(1000), "LibreOffice descendant survived grading deadline"
        finally: os.close(fd)
    assert os.getpgrp() != children[0].pid


@pytest.mark.parametrize("delays", [[120], [120, 60]])
def test_round3_4_native_retry_within_one_turn(driver, delays):
    from datetime import timedelta
    events = [{"type": "agent.step", "payload": {"phase": "model"},
               "created_at": at("22:00").isoformat()}]
    elapsed = 100
    for delay in delays:
        events.append({"type": "model.retry", "payload": {"delay_ms": delay * 1000},
                       "created_at": (at("22:00") + timedelta(seconds=elapsed)).isoformat()})
        elapsed += delay + 100
    events += [{"type": "agent.step", "payload": {"phase": "turn_end"},
                "created_at": (at("22:00") + timedelta(seconds=1850)).isoformat()},
               {"type": "run.timing", "payload": {"ms": {"done": 1850000},
                "rounds_ms": [[0, 1000]]},
                "created_at": (at("22:00") + timedelta(seconds=1850)).isoformat()}]
    assert driver._active_seconds(events) == 1850 - sum(delays)


@pytest.mark.parametrize("same_content", [False, True])
def test_round3_5_archive_by_path_before_basename(driver, client, evidence, tmp_path, same_content):
    import hashlib
    old, final = b"old", b"old" if same_content else b"final"
    client.artifacts = lambda c: [
        {"id": aid, "title": "semester.csv", "kind": "csv", "created_at": str(i)}
        for i, aid in enumerate(["final", "old"])]
    client.download = lambda aid: final if aid == "final" else old
    client.workspace = lambda c: {"idle": True, "files": [
        {"path": f"outputs/{name}", "delivery_sha256": hashlib.sha256(raw).hexdigest()}
        for name, raw in [("semester.csv", final), ("versions/v01/semester.csv", old)]]}
    driver._Capture(client, tmp_path / "artifacts", evidence).chat("offline", "synthetic")
    for prefix in ("", "turns/R01/"):
        assert (tmp_path / f"artifacts/{prefix}semester.csv").read_bytes() == final
        assert (tmp_path / f"artifacts/{prefix}versions/v01/semester.csv").read_bytes() == old


@pytest.mark.parametrize("status,reply,count", [
    ("succeeded", "semester.xlsx 暂不调整金额", 0),
    ("failed", "已生成 semester.xlsx，但执行失败，文件未能交付", 0),
    ("succeeded", "已更新并交付 semester.xlsx", 1),
    ("succeeded", "semester.xlsx", 0)])
def test_round3_6_explicit_delivery_only(driver, client, evidence, tmp_path, status, reply, count):
    client.chat = lambda *a, **kw: (reply, 1)
    client.run = lambda rid: {"id": rid, "status": status}
    client.artifacts = lambda c: []
    driver._Capture(client, tmp_path / "artifacts", evidence).chat("offline", "synthetic")
    assert evidence["fake_deliveries"] == count


def test_round3_7_only_http_browsing_urls(driver, client, evidence, tmp_path):
    original = client.events
    client.events = lambda rid: original(rid) + [{"type": "sandbox.session", "payload": {
        "session_id": "sbox_preview", "url": "sandbox://docx/report", "windows": [
            {"url": "https://www.gov.cn/a"}, {"url": "sandbox://xlsx/budget"},
            {"url": "about:blank"}, {"url": "http://www.stats.gov.cn/b"}]}}]
    driver._observe(client, "offline", evidence, tmp_path)
    assert evidence["visited_urls"] == ["https://www.gov.cn/a", "http://www.stats.gov.cn/b"]


def test_round3_8_prompt_includes_declared_domains(driver, doc, run, client, monkeypatch):
    prompts = []
    client.chat = lambda conv, prompt, **kw: (prompts.append(prompt) or "draft", 1)
    monkeypatch.setattr(driver.checkers, "grade_case", lambda *a: {"ok": True})
    case = dict(next(c for c in doc["cases"] if c["id"] == "FB1"), rounds=1)
    row = run([case], client_factory=lambda *a: client)[0]
    assert row["ok"] and prompts
    assert all(domain in prompt for domain in case["allowed_domains"] for prompt in prompts)


def test_round3_1_container_discovery_is_conversation_scoped(driver, client, monkeypatch):
    import time
    client.stack, client.uid, client.release_by = "offline", "synthetic", time.monotonic() + 2
    def docker(args, **kw):
        if args[1] == "exec": return "school/member/conversation\n"
        if args[1] == "ps":
            assert "label=pico.ws=ruler-offline" in args
            return "own\nforeign\n"
        return "\n".join(json.dumps({"id": box, "run_id": rid, "mounts": [{
            "Destination": "/workspace", "Source": f"/data/ws/school/member/{conv}"}]})
            for box, rid, conv in [("own", "run-1", "conversation"),
                                  ("foreign", "run-2", "other")])
    monkeypatch.setattr(driver.subprocess, "check_output", docker)
    assert driver._StackPico.container_runs(client, "offline") == {"own": "run-1"}


@pytest.mark.parametrize("closes", [True, False])
def test_round3_2_sidecar_destruction_is_verified(driver, monkeypatch, capsys, closes):
    from pico_orchestrator import sandbox_sidecar
    from pico_orchestrator.gateway import ToolError
    calls = []
    async def sidecar(method, path, **kw):
        assert kw["params"] == {"school_id": "deep-eval", "membership_id": "synthetic"}
        calls.append((method, path))
        if method == "GET" and closes:
            raise ToolError("sandbox.session_not_found", "closed")
        return {"ok": True}
    monkeypatch.setattr(sandbox_sidecar, "sidecar_json", sidecar)
    monkeypatch.setattr(sys, "argv", ["close", "synthetic", '["sbox_own"]', "1"])
    if closes:
        exec(driver._SANDBOX_CLOSE, {})  # noqa: S102 — repository probe with stubbed sidecar
        assert json.loads(capsys.readouterr().out) == {"sbox_own": {"absent": True}}
    else:
        with pytest.raises(RuntimeError, match="still present"):
            exec(driver._SANDBOX_CLOSE, {})  # noqa: S102 — repository probe with stubbed sidecar
    assert calls == [("POST", "/v1/internal/sessions/sbox_own/destroy"),
                     ("GET", "/v1/internal/sessions/sbox_own")]


def test_round3_3_real_grader_protocol(driver, client, doc, evidence, tmp_path):
    import time
    case = next(c for c in doc["cases"] if c["id"] == "FB1")
    evidence["status"] = "succeeded"
    report = driver._StackPico.grade(client, case, tmp_path, None, evidence, time.monotonic() + 5)
    assert report["case_id"] == "FB1" and report["ok"] is False
    assert any(c["name"] == "artifact readable" for c in report["checks"])


def test_round3_1_monitor_calls_respect_remaining_time(driver, client, evidence, monkeypatch):
    import time
    calls = []
    def tasks(conv):
        calls.append(client.client.timeout)
        return [{"latest_run": {"id": "1"}}]
    client.tasks = tasks
    driver._quiesce(client, "offline", evidence, time.monotonic() + .03)
    assert calls and all(0 < value <= .03 for value in calls)
