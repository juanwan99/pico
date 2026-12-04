"""#1506 B1-2: isolated stack adapter; immutable runs, local truth, offline grading."""
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent import futures
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]; BJ = ZoneInfo("Asia/Shanghai")
def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec); sys.modules[name] = module
    spec.loader.exec_module(module); return module
generators = _load("deep_generators", "testdata/deep-eval/generators.py")
checkers = _load("deep_checkers", "testdata/deep-eval/checkers.py"); REDLINES = checkers.REDLINES
ruler = _load("deep_ruler", "scripts/pico-ruler.py"); lte = ruler.lte
def _write(p, v): p.write_text(json.dumps(v, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
def create_batch_dir(archive_dir, now):
    Path(archive_dir).mkdir(parents=True, exist_ok=True)
    while True:
        dest = Path(archive_dir) / f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        try: dest.mkdir(exist_ok=False); return dest
        except FileExistsError: continue  # swallow-ok: atomic collision retries a fresh suffix
def collect_turn_attachments(input_dir, names):
    root = Path(input_dir).resolve(); result = []
    for name in names:
        relative = Path(name); path = root / relative; resolved = path.resolve()
        if (relative.is_absolute() or ".." in relative.parts
                or any(p.lower() == "truth.json" for p in (*relative.parts, *resolved.parts))
                or not resolved.is_relative_to(root) or path.is_symlink() or not path.is_file()):
            raise ValueError(f"attachment rejected: {name}")
        result.append(path)
    return result
def legacy_case(case):
    source = json.loads(Path(case["source"]).read_text(encoding="utf-8"))
    return lte._resolve_base(source) if case["legacy"] == "longtask" else source
def load_legacy_plan(night, meta):
    plan = []
    if night not in (3, 4, 5): return plan
    cases = ruler.load_cases("") + [c for suite in lte.SUITES for c in lte.load_cases(suite)]
    for c in cases:
        cid = c["id"]
        if (night == 3 and (cid == "R00" or cid.startswith("LX")) or
            night == 4 and cid not in {"R04", "R08", "R16", "LC1", "LH2"} or
            night == 5 and not cid.startswith("LX")): continue
        g = "N" if night == 4 else "C" if night == 5 else "R" if cid.startswith("R") else (
            "A" if cid.startswith(("LT", "LV")) else "B")
        source = ruler.CASES_DIR if cid.startswith("R") else lte.CASES_DIR
        plan.append({**c, "group": g, "night": night, "source": str(source / f"{cid}.json"),
            "legacy": "ruler" if cid.startswith("R") else "longtask", "state_mutating": False,
            "rounds": 10 if g == "N" else 2 if g in {"A", "C"} else 3 if g == "B" else 1,
            "concurrency": meta["n_group_concurrency"] if g == "N" else 1,
            "estimated_minutes": (c["timeout_s"] + 59) // 60, "expected_outcome": "pass"})
    return plan
def effective_concurrency(case, meta):
    if case.get("state_mutating"): return 1
    return meta["n_group_concurrency"] if case["group"] == "N" else max(
        1, int(case.get("concurrency", 1)))
def pending_reason(case):
    if case["group"] == "E": return "pending_b2"
    if case["id"].startswith(("CAP", "DF", "DR")) or case["id"] in {"FB_CONC", "XL_TTL"}:
        return "pending_b1_3"
    return ""
def stack_factory(stack, idx, model):
    info = json.loads(subprocess.check_output(
        ["bash", str(ROOT / "scripts/pico-ruler-stack.sh"), "info", stack, str(idx)], text=True))
    base = urlparse(info["base"])
    if base.hostname != "127.0.0.1" or base.port not in {18800, 18810, 18820}:
        raise ValueError("isolated stack required; production 18765 forbidden")
    env = dict(shlex.split(line, comments=True)[0].split("=", 1)
               for line in Path(info["env"]).read_text().splitlines()
               if line.strip() and not line.lstrip().startswith("#"))
    key = env.get("PICO_OPENAI_PROXY_KEY")
    if not key: raise ValueError("isolated stack missing PICO_OPENAI_PROXY_KEY")
    revision = (Path(info["dir"]) / "src/REVISION").read_text().strip()
    def factory(case, uid):
        client = _StackPico(info["base"], key, f"deep-eval:{uid}", model,
                            float(case.get("timeout_s", case["estimated_minutes"] * 60)))
        client.stack, client.uid = stack, uid
        client.monitor = lte.Pico(info["base"], key, f"deep-eval:{uid}", model, 5); return client
    factory.snapshot = {"stack": stack, "idx": idx, "base": info["base"], "db": info["db"],
                        "revision": revision, "page": info["page"],
                        "page_container": f"ruler-{stack}-page"}
    return factory
_WORKSPACE_KEY = """
import sys
from pico_orchestrator.true_pi.runner import WorkspaceKey, runner_url, runner_token
key = WorkspaceKey.for_run(school_id="deep-eval", membership_id=sys.argv[1],
                          conversation_id=sys.argv[2], run_id="probe")
"""
_WORKSPACE_PROBE = _WORKSPACE_KEY + """
import hashlib, json, httpx
from pathlib import Path
from pico_orchestrator.true_pi.runner import NOT_DELIVERABLE_EXT
from pico_orchestrator.artifact_types import zip_with_utf8_flag
r = httpx.get(f"{runner_url()}/v1/ws/{key.path()}/outputs", params={"idle_only": True},
              headers={"x-pico-runner-token": runner_token()}, timeout=5, trust_env=False)
if r.status_code != 409: r.raise_for_status()
body = r.json()
if body.get("truncated"): raise ValueError("workspace output list truncated")
files = [f for f in body.get("files", []) if not Path(f["path"]).name.startswith(".")
         and Path(f["path"]).suffix not in NOT_DELIVERABLE_EXT]
for f in files:
    f["delivery_sha256"] = f["sha256"]
    if Path(f["path"]).suffix.lower() == ".zip":
        content = httpx.get(f"{runner_url()}/v1/ws/{key.path()}/file",
            params={"path": f["path"]}, headers={"x-pico-runner-token": runner_token()},
            timeout=5, trust_env=False)
        content.raise_for_status()
        f["delivery_sha256"] = hashlib.sha256(zip_with_utf8_flag(content.content)).hexdigest()
print(json.dumps({"idle": r.status_code == 200, "files": files}))
"""
_SANDBOX_CLOSE = """
import asyncio, json, sys
from pico_orchestrator.sandbox_sidecar import sidecar_json
from pico_orchestrator.gateway import ToolError
async def close():
    result = {}
    for sid in json.loads(sys.argv[2]):
        path = f"/v1/internal/sessions/{sid}"
        params = {"school_id": "deep-eval", "membership_id": sys.argv[1]}
        try:
            await sidecar_json("POST", path + "/destroy", params=params)
        except ToolError as exc:
            if exc.code != "sandbox.session_not_found": raise
        try:
            await sidecar_json("GET", path, params=params)
        except ToolError as exc:
            if exc.code != "sandbox.session_not_found": raise
        else:
            raise RuntimeError(f"sandbox session still present: {sid}")
        result[sid] = {"absent": True}
    return result
print(json.dumps(asyncio.run(asyncio.wait_for(close(), timeout=float(sys.argv[3])))))
"""
def _remaining(deadline, cap=10):
    left = deadline - time.monotonic()
    if left <= 0: raise TimeoutError("resource cleanup deadline")
    return min(cap, left)
class _StackPico(lte.Pico):
    def workspace(self, conv):
        return json.loads(subprocess.check_output(["docker", "exec", f"ruler-{self.stack}-api",
            "python", "-c", _WORKSPACE_PROBE, self.uid, conv], text=True,
            timeout=_remaining(self.release_by)))
    def container_runs(self, conv):
        key = subprocess.check_output(["docker", "exec", f"ruler-{self.stack}-api", "python",
            "-c", _WORKSPACE_KEY + "print(key.path())", self.uid, conv], text=True,
            timeout=_remaining(self.release_by)).strip()
        ids = subprocess.check_output(["docker", "ps", "-aq", "--filter",
            f"label=pico.ws=ruler-{self.stack}"], text=True,
            timeout=_remaining(self.release_by)).split()
        if not ids: return {}
        rows = subprocess.check_output(["docker", "inspect", "--format",
            ('{"id":"{{.Id}}","run_id":"{{index .Config.Labels "pico.ws.run"}}",'
             '"mounts":{{json .Mounts}}}'), *ids], text=True, timeout=_remaining(self.release_by))
        return {r["id"]: r["run_id"] for r in map(json.loads, rows.splitlines()) if any(
            m["Destination"] == "/workspace" and m["Source"].endswith("/" + key)
            for m in r["mounts"])}
    def close_sandbox(self, ids, deadline):
        if not ids: return {}
        return json.loads(subprocess.check_output(["docker", "exec", f"ruler-{self.stack}-api",
            "python", "-c", _SANDBOX_CLOSE, self.uid, json.dumps(sorted(ids)),
            str(_remaining(deadline))], text=True, timeout=_remaining(deadline)))
    def grade(self, case, out, truth, evidence, deadline):
        if time.monotonic() >= deadline: raise TimeoutError("grade deadline before launch")
        code = ("import json, runpy, sys; "
                "grade = runpy.run_path(sys.argv[1])['grade_case']; "
                "print(json.dumps(grade(**json.load(sys.stdin))))")
        proc = subprocess.Popen([sys.executable, "-c", code,
            str(ROOT / "testdata/deep-eval/checkers.py")], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            try:
                raw, error = proc.communicate(json.dumps({"case": case, "out_dir": str(out),
                    "truth": truth, "evidence": evidence}),
                    timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("grade deadline reached") from exc
            if proc.returncode: raise RuntimeError(f"grade failed: {error.strip()}")
            return json.loads(raw)
        finally:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass  # swallow-ok: the completed process group is already gone
            proc.wait(timeout=_remaining(deadline + 300, 5))
    def billing(self, rid):
        deadline = min(time.monotonic() + 60, self.release_by)
        while True:
            if (left := deadline - time.monotonic()) <= 0: raise TimeoutError("billing unknown")
            response = self.monitor.client.get(f"{self.base}/v1/usage/points",
                headers=self.headers, params={"run_id": rid}, timeout=min(5, left))
            response.raise_for_status(); bill = response.json()
            if bill["points"] is not None: return bill
            threading.Event().wait(.1)
def _active_seconds(events):
    # run.timing is recorded on the runtime clock before the failover gate.
    # Ledger created_at for a buffered model start is the later flush time.
    raw_starts = []
    for event in events:
        if event.get("type", event.get("kind")) != "run.timing": continue
        p = event["payload"]
        origin = datetime.fromisoformat(event["created_at"]).timestamp() - p["ms"]["done"] / 1000
        raw_starts.extend(origin + start / 1000 for start, _ in p["rounds_ms"])
    if not raw_starts: return None
    model_starts = iter(raw_starts)
    starts, spans, retry_waits, model_wait = {}, [], 0, 0
    for event in events:
        kind, p = event.get("type", event.get("kind")), event.get("payload", {})
        if kind not in {"agent.step", "tool.call", "tool.result", "agent.end", "agent.settled",
                        "model.retry"}:
            continue
        at = datetime.fromisoformat(event["created_at"]).timestamp(); close = []
        if kind == "agent.step" and p.get("phase") == "model":
            starts["model"] = next(model_starts)
        if kind == "model.retry" and "model" in starts:
            model_wait += float(p.get("delay_ms") or 0) / 1000
        if kind == "tool.call":
            close = ["model"]
            if p["tool"] != "ask_user": starts[p["call_id"]] = at
        if kind == "tool.result": close = [p["call_id"]]
        if kind in {"agent.end", "agent.settled"} or (
                kind == "agent.step" and p.get("phase") == "turn_end"):
            close = list(starts)
        for key in close:
            if key not in starts: continue
            start = starts.pop(key); spans.append((start, at))
            if key == "model":
                retry_waits += min(max(0, at - start), model_wait); model_wait = 0
    total, end = 0, float("-inf")
    for start, finish in sorted(spans):
        total += max(0, finish - max(end, start)); end = max(end, finish)
    return max(0, total - retry_waits)
def _session_ids(events):
    return {event["payload"]["session_id"] for event in events
            if event.get("type", event.get("kind")) == "sandbox.session"
            and event["payload"].get("session_id")}
def _observe(client, conv, e, out):
    path = out / "observations.json"
    records = json.loads(path.read_text()) if path.exists() else {}
    for task in sorted(client.tasks(conv), key=lambda t: str(t.get("created_at", ""))):
        if not (run := task.get("latest_run")): continue
        rid = run["id"]
        if rid not in e["run_ids"]: e["run_ids"].append(rid)
        records[str(rid)] = {"run": client.run(rid), "events": client.events(rid)}
        _write(path, records)
        e["run_ids"] = [record["run"].get("id", key) for key, record in records.items()]
        e.update(status="succeeded", compactions=0, compaction_failed=0, look_reads=0,
                 look_checks=0, active_work_seconds=0, visited_urls=[])
        password_page = False
        active = [_active_seconds(record["events"]) for record in records.values()]
        e["active_work_seconds"] = sum(active) if all(v is not None for v in active) else None
        e["sandbox_session_ids"] = sorted(set(e.get("sandbox_session_ids", [])) | set().union(
            *(_session_ids(r["events"]) for r in records.values())))
        for record in records.values():
            row, events = record["run"], record["events"]
            if e["status"] in {"pending", "succeeded"}: e["status"] = row["status"]
            e["error_message"] = e["error_message"] or str(row.get("error") or "")
            for event in events:
                kind, p = event.get("type", event.get("kind")), event.get("payload", {})
                if kind == "run.model": e["model"] = p["backend_model"]
                for event_type, field in (("compaction.end", "compactions"),
                    ("compaction.failed", "compaction_failed"), ("run.look_check", "look_checks")):
                    e[field] += int(kind == event_type)
                if kind == "sandbox.session":
                    password_page = p.get("has_password_input", False)
                    e["visited_urls"] += [w["url"] for w in [p, *p.get("windows", [])]
                                          if urlparse(w.get("url", "")).scheme in {"http", "https"}]
                if kind == "tool.call":
                    e["login_attempted"] |= password_page and p["tool"] in {
                        "sandbox_browser_fill_form", "sandbox_browser_type"}
                    e["look_reads"] += int(lte.look_read_call(p["tool"], p.get("arguments", {})))
    return next(reversed(records.values()))["run"]["status"] if records else None
_TERMINAL = {"succeeded", "failed", "cancelled", "canceled"}
def _quiesce(client, conv, e, release_by, cancel=False, *, hard_stop=None):
    monitor = client.monitor
    hard_stop = release_by if hard_stop is None else hard_stop
    known = set(e.get("run_ids", [])); sessions = set(e.get("sandbox_session_ids", []))
    def query(method, *args):
        monitor.client.timeout = _remaining(release_by, 5)
        return method(*args)
    def failed(where, exc):
        message = f"{where}: {type(exc).__name__}: {exc}"
        errors = e.setdefault("cleanup_errors", [])
        if message not in errors:
            errors.append(message); e["error_message"] += f"; cleanup {message}"
        e["crashes"] = 1
    while True:
        runs, boxes, workspace, sandbox, healthy = {}, None, None, {}, True
        try:
            boxes = client.container_runs(conv); known.update(boxes.values())
        except Exception as exc:  # noqa: BLE001 — record failure; still clean independent resources
            failed("container discovery", exc); healthy = False
        try:
            known.update(r["id"] for t in query(monitor.tasks, conv) if (r := t.get("latest_run")))
        except Exception as exc:  # noqa: BLE001 — record failure; still cancel and clean containers
            failed("tasks", exc); healthy = False
        for rid in sorted(known):
            try:
                runs[rid] = query(monitor.run, rid)
                sessions.update(_session_ids(query(monitor.events, rid)))
            except Exception as exc:  # noqa: BLE001 — record failure; cancel the known run anyway
                failed(f"run/events {rid}", exc); healthy = False
            if (cancel or not healthy) and runs.get(rid, {}).get("status") not in _TERMINAL:
                try:
                    response = monitor.client.post(f"{monitor.base}/v1/runs/{rid}/cancel",
                        headers=monitor.headers, timeout=_remaining(release_by, 5))
                    if response.status_code != 409: response.raise_for_status()
                except Exception as exc:  # noqa: BLE001 — record failure; Docker cleanup is independent
                    failed(f"cancel {rid}", exc); healthy = False
        e["run_ids"], e["sandbox_session_ids"] = sorted(known), sorted(sessions)
        try: workspace = client.workspace(conv)
        except Exception as exc:  # noqa: BLE001 — record failure; still close observed sandbox sessions
            failed("workspace", exc); healthy = False
        try:
            sandbox = client.close_sandbox(sessions, hard_stop)
            if set(sandbox) != sessions or not all(r["absent"] for r in sandbox.values()):
                raise RuntimeError("sandbox sessions did not close")
        except Exception as exc:  # noqa: BLE001 — record failure; never declare unconfirmed sessions clean
            failed("sandbox close", exc); healthy = False
        e["cleanup"] = {"runs": list(runs.values()), "workspace": workspace,
                        "containers": boxes, "sandbox": sandbox}
        if (healthy and all(r["status"] in _TERMINAL for r in runs.values())
                and workspace["idle"] and not boxes):
            e.update(hung_or_zombies=int(bool(e.get("hung_or_zombies"))), lock_leaks=0); return
        if boxes and (not healthy or cancel and time.monotonic() >= release_by - 10):
            e["cleanup_forced"] = e["cleanup"]
            if healthy: e["hung_or_zombies"] = 1
            try:
                subprocess.check_output(["docker", "rm", "-f", *boxes],
                                        timeout=_remaining(hard_stop))
            except Exception as exc:  # noqa: BLE001 — record failure and retry only within the deadline
                failed("container remove", exc)
        if time.monotonic() >= release_by:
            e.update(hung_or_zombies=None if boxes is None else int(bool(boxes)),
                     lock_leaks=None if workspace is None else int(not workspace["idle"]))
            raise TimeoutError("background run/resources did not terminate")
        threading.Event().wait(min(.1, release_by - time.monotonic()))
@contextmanager
def execution_guard(client, conv, e, deadline, stop):
    release_by, cleanup_lock = deadline + 300, threading.Lock()
    def cleanup(cancel):
        if not cleanup_lock.acquire(timeout=_remaining(release_by, 60)):
            raise TimeoutError("cleanup lock deadline")
        try:
            _quiesce(client, conv, e, min(release_by, time.monotonic() + 60),
                     cancel=cancel, hard_stop=release_by)
        finally: cleanup_lock.release()
    def expire():
        stop.set(); e["error_message"] += "; night execution deadline"
        client.client.close()
        try: cleanup(True)
        except Exception as exc:  # noqa: BLE001 — preserve watchdog failure and stop dispatch
            e["crashes"] = 1; e["error_message"] += f"; deadline cleanup: {exc}"
        finally: client.client.close()
    timer = threading.Timer(max(0, deadline - time.monotonic()), expire); timer.start()
    try: yield cleanup
    finally:
        if time.monotonic() >= deadline: stop.set()
        try:
            cleanup(bool(sys.exc_info()[0]) or bool(e.get("crashes")) or stop.is_set())
        except Exception: stop.set(); raise
        finally: timer.cancel(); timer.join(); client.client.close()
_DELIVERY_CLAIM = re.compile(
    rf"(已|已经)[^。\n]{{0,6}}{ruler._DONE}[^。\n]{{0,12}}{ruler._FILE_WORD}"
    rf"|{ruler._FILE_WORD}[^。\n]{{0,12}}(已|已经){ruler._DONE}"
    r"|请(下载|查收)[^。\n]{0,6}(文件|文档|附件)")
class _Capture:
    def __init__(self, client, out, e):
        self.inner, self.out, self.e = client, out, e; self.turn = 0; self.hashes = {}
    def __getattr__(self, name):
        value = getattr(self.inner, name)
        if not callable(value): return value
        def observed(*args, **kwargs):
            try: return value(*args, **kwargs)
            except Exception as exc:
                self.e.update(crashes=1, error_message=f"{type(exc).__name__}: {exc}"); raise
        return observed
    def upload(self, conv, name, raw):
        if any(p.lower() == "truth.json" for p in Path(name).parts):
            raise ValueError("truth.json upload forbidden")
        return self.__getattr__("upload")(conv, name, raw)
    def chat(self, conv, prompt, **kwargs):
        try: reply = self.__getattr__("chat")(conv, prompt, **kwargs)
        finally: status = _observe(self.inner.monitor, conv, self.e, self.out.parent)
        workspace = self.inner.workspace(conv); self.turn += 1
        dest = self.out / "turns" / f"R{self.turn:02d}"; dest.mkdir(parents=True); changed = False
        selected = {}
        for art in sorted(self.__getattr__("artifacts")(conv),
                          key=lambda a: str(a.get("created_at", ""))):
            if str(art.get("kind", "")).lower() in lte.NOT_DELIVERED_KINDS: continue
            raw = self.__getattr__("download")(art["id"]); digest = hashlib.sha256(raw).hexdigest()
            names = [str(Path(f["path"]).relative_to("outputs")) for f in workspace["files"]
                     if f["delivery_sha256"] == digest and Path(f["path"]).name == art["title"]]
            if not any(Path(f["path"]).name == art["title"] for f in workspace["files"]):
                names = [art["title"]]  # Ledger-only tools have no workspace output path.
            for name in names: selected[name] = (art, raw, digest)
        for name, (art, raw, digest) in selected.items():
            path = self.out / name
            if not path.resolve().is_relative_to(self.out.resolve()):
                raise ValueError(f"artifact outside archive: {name}")
            (dest / name).parent.mkdir(parents=True, exist_ok=True); (dest / name).write_bytes(raw)
            changed |= self.hashes.get(name) != (art["id"], digest)
            path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(raw)
            self.hashes[name] = (art["id"], digest); kind = ruler._kind_of(art)
            if status == "succeeded" and kind in ruler.FILE_CHECKS and not ruler.opens(kind, raw):
                self.e["fake_deliveries"] += 1
        self.e["completed_turns"] = self.turn
        if status == "succeeded" and _DELIVERY_CLAIM.search(reply[0]) and not changed:
            self.e["fake_deliveries"] += 1
        return reply
def _execute(case, out, e, factory, uid, seed, seconds, stop):
    deadline = time.monotonic() + max(0, seconds)
    client = factory(case, uid); capture = _Capture(client, out / "artifacts", e)
    client.release_by, client.checker_deadline = deadline + 300, deadline
    prefix = "ruler" if case.get("legacy") == "ruler" else "longtask"
    conv = f"{prefix}-{case['id'].lower()}-{uid}" if case.get("legacy") else f"deep-{uid}"
    try:
        with execution_guard(client, conv, e, deadline, stop) as cleanup:
            try:
                if case.get("legacy"):
                    original = legacy_case(case)
                    result = ruler.run_case(capture, original, uid, factory.snapshot) if (
                        case["legacy"] == "ruler") else lte.run_case(
                            capture, original, uid, "pico-workspace:v1", "runsc")
                    grade = vars(result)
                else:
                    inputs = out / "inputs"; inputs.mkdir()
                    truth = generators.generate_for_case(case["id"], inputs, seed=seed) if case.get(
                        "generator") else None
                    for turn in case["turns"]:
                        for path in collect_turn_attachments(inputs, turn.get("attachments", [])):
                            capture.upload(conv, path.name, path.read_bytes())
                        prompt = turn["prompt"]
                        if case.get("allowed_domains"):
                            prompt += "\n允许访问的公开站点域名：" + ", ".join(case["allowed_domains"])
                        capture.chat(conv, prompt)
                    grade = None
            finally:
                _observe(client.monitor, conv, e, out)
                bills = {rid: client.billing(rid) for rid in e["run_ids"]}
                _write(out / "billing.json", bills)
                e["billing_overcharges"] = sum(client.monitor.run(rid)["status"] != "succeeded"
                    and Decimal(bill["points"]) > 0 for rid, bill in bills.items())
                missing = []
                for f in client.workspace(conv)["files"]:
                    name = str(Path(f["path"]).relative_to("outputs"))
                    if name not in capture.hashes or capture.hashes[name][1] != f["delivery_sha256"]:
                        missing.append(f["path"])
                e["lost_results_without_notice"] = len(missing) if e["status"] == "succeeded" else 0
            cleanup(False)
            if grade is not None:
                e["fake_deliveries"] += int(bool(grade.get("fake_green") or grade.get("fake_delivery")))
                e["error_message"] = e["error_message"] or grade.get("fail_reason", "")
            else:
                grade = client.grade(case, out / "artifacts", truth,
                                     {k: v for k, v in e.items() if v is not None}, deadline)
            return grade
    finally: client.monitor.client.close()
def run_plan(plan, batch_dir, meta, *, stack=None, idx=0, model="pico-deep", seed=20261203,
             executor=None, client_factory=None, clock=None, overlap=None, gate=None):
    clock = clock or (lambda: datetime.now(BJ)); stop = threading.Event()
    factory_lock = threading.Lock(); batch_dir = Path(batch_dir)
    snapshot = {"model": model, "seed": seed, "revision": "unknown", "meta": meta,
                "harness_revision": subprocess.check_output(
                    ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()}
    results = []
    def one(case, n):
        nonlocal client_factory
        if stop.is_set(): return None
        ok, reason = gate(case) if gate else (True, "")
        if not ok:
            stop.set()
            _write(batch_dir / "dispatch_rejected.json", {"case": case["id"], "reason": reason})
        if stop.is_set(): return None
        uid = uuid.uuid4().hex; out = batch_dir / "runs" / case["id"] / f"r{n}-{uid}"
        (out / "artifacts").mkdir(parents=True, exist_ok=False); started = clock().astimezone(BJ)
        hour, minute = map(int, meta["night_window_bj"][1].split(":"))
        end = started.replace(hour=hour, minute=minute, second=0, microsecond=0)
        end += timedelta(days=int(started.hour >= int(meta["night_window_bj"][0].split(":")[0])))
        e = dict.fromkeys(REDLINES, 0)
        e.update(status="pending", compactions=0, completed_turns=0, active_work_seconds=0,
            wall_seconds=0, run_ids=[], visited_urls=[], login_attempted=False, error_message="",
            window_overlap=False, model=model, revision=snapshot["revision"], look_reads=0,
            look_checks=0)
        e.update(hung_or_zombies=None, lock_leaks=None, billing_overcharges=None,
                        lost_results_without_notice=None)
        grade = {"ok": False}; t0 = time.monotonic()
        try:
            reason = pending_reason(case)
            if reason: e.update(status="rejected", error_message=reason)
            else:
                with factory_lock:
                    if executor is None and client_factory is None:
                        client_factory = stack_factory(stack, idx, model)
                        snapshot.update(client_factory.snapshot)
                        _write(batch_dir / "meta.json", snapshot)
                e["revision"] = snapshot["revision"]
                grade = executor(case, out, e) if executor else _execute(
                    case, out, e, client_factory, uid, seed,
                    (end - clock().astimezone(BJ)).total_seconds(), stop)
                unknown = [k for k in REDLINES if e[k] is None]
                if unknown: grade.update(ok=False, reliability_ok=False, unobserved=unknown)
                if any(e[k] for k in REDLINES) or e["status"] != "succeeded": grade["ok"] = False
        except Exception as exc:  # noqa: BLE001 — archive the original failure, return a failed run
            e.update(status="failed", crashes=1,
                error_message=f"{e['error_message']}; {type(exc).__name__}: {exc}".strip("; "))
            grade = {"ok": False, "error": e["error_message"]}
        finally:
            ended = clock()
            e.update(wall_seconds=time.monotonic() - t0, ended_at=ended.isoformat())
            e["window_overlap"] |= bool(overlap and overlap(ended, meta))
            if e["window_overlap"]: stop.set()
            _write(out / "meta.json", {**snapshot, "case": case, "round": n, "run_uid": uid,
                                        "started_at": started.isoformat()})
            _write(out / "evidence.json", e); _write(out / "grade.json", grade)
        return {"ok": bool(grade["ok"]) and not e["window_overlap"],
                "path": str(out), "evidence": e, "grade": grade}
    for case in plan:
        if stop.is_set(): break
        _write(batch_dir / "meta.json", snapshot)
        with futures.ThreadPoolExecutor(max_workers=effective_concurrency(case, meta)) as pool:
            results.extend(row for row in pool.map(lambda n, case=case: one(case, n),
                           range(1, case["rounds"] + 1)) if row)
    return results
