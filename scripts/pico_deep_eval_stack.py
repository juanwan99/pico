"""#1506 B1-2a: isolated-stack evidence and bounded resource cleanup primitives."""
import importlib.util
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
API_PYTHON_ENV = ["-e", "PYTHONPATH=/app/services/orchestrator"]
spec = importlib.util.spec_from_file_location("deep_lte", ROOT / "scripts/longtask-eval.py")
lte = importlib.util.module_from_spec(spec); sys.modules[spec.name] = lte
spec.loader.exec_module(lte)
def stack_factory(stack, idx, model):
    info = json.loads(subprocess.check_output(
        ["bash", str(ROOT / "scripts/pico-ruler-stack.sh"), "info", stack, str(idx)], text=True))
    base = urlparse(info["base"])
    if base.hostname != "127.0.0.1" or base.port not in {18800, 18810, 18820}:
        raise ValueError("isolated stack required; production 18765 forbidden")
    env = dict(shlex.split(line, comments=True)[0].split("=", 1)
               for line in Path(info["env"]).read_text().splitlines() if line.strip() and not line.lstrip().startswith("#"))
    if not (key := env.get("PICO_OPENAI_PROXY_KEY")): raise ValueError("isolated stack missing PICO_OPENAI_PROXY_KEY")
    revision = (Path(info["dir"]) / "src/REVISION").read_text().strip()
    def factory(case, uid):
        client = _StackPico(info["base"], key, f"deep-eval:{uid}", model,
                            float(case.get("timeout_s", case["estimated_minutes"] * 60)))
        client.stack, client.uid, client.workspace_keys = stack, uid, {}; client.monitor = lte.Pico(info["base"], key, f"deep-eval:{uid}", model, 5)
        client.monitor.allowed_domains = case.get("allowed_domains", [])
        return client
    factory.snapshot = {"stack": stack, "idx": idx, "base": info["base"], "db": info["db"],
        "revision": revision, "page": info["page"], "page_container": f"ruler-{stack}-page"}
    return factory
_WORKSPACE_KEY = """import sys
from pico_orchestrator.true_pi.runner import WorkspaceKey, runner_url, runner_token
key = WorkspaceKey.for_run(school_id="deep-eval", membership_id=sys.argv[1],
                          conversation_id=sys.argv[2], run_id="probe")\n"""
_WORKSPACE_PROBE = _WORKSPACE_KEY + """import hashlib, json, httpx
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
_SANDBOX_CLOSE = """import asyncio, json, sys, os
os.environ["PICO_SANDBOX_URL"] = "http://127.0.0.1:" + os.environ["PICO_SANDBOX_PORT"]
from pico_orchestrator.sandbox_sidecar import sidecar_json
from pico_orchestrator.gateway import ToolError
async def close():
    result = {}
    for sid in json.loads(sys.argv[2]):
        path = f"/v1/internal/sessions/{sid}"; params = {"school_id": "deep-eval", "membership_id": sys.argv[1]}
        try: await sidecar_json("POST", path + "/destroy", params=params)
        except ToolError as exc:
            if exc.code != "sandbox.session_not_found": raise
        try: await sidecar_json("GET", path, params=params)
        except ToolError as exc:
            if exc.code != "sandbox.session_not_found": raise
        else: raise RuntimeError(f"sandbox session still present: {sid}")
        result[sid] = {"absent": True}
    return result
print(json.dumps(asyncio.run(asyncio.wait_for(close(), timeout=float(sys.argv[3])))))"""
def _remaining(deadline, cap=10):
    if (left := deadline - time.monotonic()) <= 0: raise TimeoutError("resource cleanup deadline")
    return min(cap, left)
class _StackPico(lte.Pico):
    def workspace(self, conv):
        return json.loads(subprocess.check_output(["docker", "exec", *API_PYTHON_ENV, f"ruler-{self.stack}-api",
            "python", "-c", _WORKSPACE_PROBE, self.uid, conv], text=True, timeout=_remaining(self.release_by)))
    def _workspace_key(self, conv):
        if conv not in self.workspace_keys:
            self.workspace_keys[conv] = subprocess.check_output(["docker", "exec", *API_PYTHON_ENV,
                f"ruler-{self.stack}-api", "python", "-c", _WORKSPACE_KEY + "print(key.path())",
                self.uid, conv], text=True, timeout=_remaining(self.release_by)).strip()
        return self.workspace_keys[conv]
    def container_runs(self, conv):
        key = self._workspace_key(conv)
        ids = subprocess.check_output(["docker", "ps", "-aq", "--filter", f"label=pico.ws=ruler-{self.stack}"],
            text=True, timeout=_remaining(self.release_by)).split()
        found = {}
        for box in ids:
            try:
                row = subprocess.check_output(["docker", "inspect", "--format",
                    ('{"id":"{{.Id}}","run_id":"{{index .Config.Labels "pico.ws.run"}}",'
                     '"mounts":{{json .Mounts}}}'), box], text=True, timeout=_remaining(self.release_by))
            except subprocess.CalledProcessError:
                if subprocess.check_output(["docker", "ps", "-aq", "--filter", f"id={box}"], text=True, timeout=_remaining(self.release_by)).strip(): raise
                continue  # swallow-ok: Docker confirms this container has already disappeared
            r = json.loads(row)
            if any(m["Destination"] == "/workspace" and m["Source"].endswith("/" + key) for m in r["mounts"]):
                found[r["id"]] = r["run_id"]
        return found
    def close_sandbox(self, ids, deadline):
        if not ids: return {}
        return json.loads(subprocess.check_output(["docker", "exec", f"ruler-{self.stack}-sb",
            "python", "-c", _SANDBOX_CLOSE, self.uid, json.dumps(sorted(ids)), str(_remaining(deadline))], text=True, timeout=_remaining(deadline)))
    def grade(self, case, out, truth, evidence, deadline):
        if time.monotonic() >= deadline: raise TimeoutError("grade deadline before launch")
        code = "import json, runpy, sys; print(json.dumps(runpy.run_path(sys.argv[1])['grade_case'](**json.load(sys.stdin))))"
        proc = subprocess.Popen([sys.executable, "-c", code, str(ROOT / "testdata/deep-eval/checkers.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            try: raw, error = proc.communicate(json.dumps({"case": case, "out_dir": str(out), "truth": truth, "evidence": evidence}), timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc: raise TimeoutError("grade deadline reached") from exc
            if proc.returncode: raise RuntimeError(f"grade failed: {error.strip()}")
            return json.loads(raw)
        finally:
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass  # swallow-ok: the completed process group is already gone
            proc.wait(timeout=_remaining(deadline + 300, 5))
    def billing(self, rid, *, status=None, no_usage_grace_s=5.0):
        started = time.monotonic(); deadline = min(started + 60, self.release_by)
        while True:
            if (left := deadline - time.monotonic()) <= 0: raise TimeoutError("billing unknown")
            try:
                response = self.monitor.client.get(f"{self.base}/v1/usage/points", headers=self.headers, params={"run_id": rid}, timeout=min(5, left))
                response.raise_for_status(); bill = response.json()
                if bill["points"] is not None: return bill
                if status in {"failed", "cancelled", "canceled"} and time.monotonic() - started >= no_usage_grace_s:
                    response = self.monitor.client.get(f"{self.base}/v1/usage/events", headers=self.headers, params={"limit": 200}, timeout=_remaining(deadline, 5))
                    response.raise_for_status()
                    matched = [ev for ev in response.json()["events"] if ev.get("run_id") == rid]
                    if all(ev.get("points") is None and
                           (ev.get("extra") or {}).get("fail_without_usage") is True
                           for ev in matched):
                        return {"phase": "none", "points": "0", "wallet": False,
                                "run_id": rid, "events": len(matched)}
            except (httpx.TimeoutException, TimeoutError) as exc:
                # Include _remaining expiry between requests in the billing deadline.
                if time.monotonic() >= deadline:
                    raise TimeoutError("billing unknown") from exc
            threading.Event().wait(min(.1, deadline - time.monotonic()))
def _active_seconds(events):
    # Each restart creates a fresh TurnTiming origin for the same run_id.
    segments = [[]]
    for event in events:
        if (event.get("type", event.get("kind")) == "run.resume"
                and event.get("payload", {}).get("reason") == "api.restart"):
            segments.append([])
        segments[-1].append(event)
    seconds = [_active_segment_seconds(segment) for segment in segments]
    return sum(seconds) if all(value is not None for value in seconds) else None
def _active_segment_seconds(events):
    # Runtime starts bound buffered ends; retries can arrive after turn_end.
    raw_starts, done = [], None
    for event in events:
        if event.get("type", event.get("kind")) != "run.timing": continue
        p = event["payload"]; done = datetime.fromisoformat(event["created_at"]).timestamp()
        raw_starts.extend(done - p["ms"]["done"] / 1000 + a / 1000 for a, _ in p["rounds_ms"])
    if not raw_starts: return None
    starts, spans, models, waits, after, index = {}, [], [], {}, {}, -1
    for event in events:
        kind, p = event.get("type", event.get("kind")), event.get("payload", {})
        if kind not in {"agent.step", "tool.call", "tool.result", "agent.end", "agent.settled", "model.retry"}: continue
        at = datetime.fromisoformat(event["created_at"]).timestamp(); close = []
        if kind == "agent.step" and p.get("phase") == "model": index += 1; starts["model"] = raw_starts[index]
        if kind == "model.retry":
            target = waits if "model" in starts else after
            target[index] = target.get(index, 0) + float(p.get("delay_ms") or 0) / 1000
        if kind == "tool.call":
            close = ["model"]
            if p["tool"] != "ask_user": starts[p["call_id"]] = at
        if kind == "tool.result": close = [p["call_id"]]
        if kind in {"agent.end", "agent.settled"} or (kind == "agent.step" and p.get("phase") == "turn_end"):
            close = list(starts)
        for key in close:
            if key not in starts: continue
            start = starts.pop(key)
            if key == "model": models.append((index, start, at))
            else: spans.append((start, at))
    boundaries = raw_starts[1:] + [done]
    spans += [(start, max(start, min(end, boundaries[i] - after.get(i, 0)) - waits.get(i, 0)))
              for i, start, end in models]
    total, end = 0, float("-inf")
    for start, finish in sorted(spans):
        total += max(0, finish - max(end, start)); end = max(end, finish)
    return total
def _session_ids(events):
    return {e["payload"]["session_id"] for e in events if e.get("type", e.get("kind")) == "sandbox.session" and e["payload"].get("session_id")}
def _observe(client, conv, e, out):
    path = out / "observations.json"; records = json.loads(path.read_text()) if path.exists() else {}
    for task in sorted(client.tasks(conv), key=lambda t: str(t.get("created_at", ""))):
        if not (run := task.get("latest_run")): continue
        rid = run["id"]
        if rid not in e["run_ids"]: e["run_ids"].append(rid)
        records[str(rid)] = {"run": client.run(rid), "events": client.events(rid)}; path.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        e["run_ids"] = [record["run"].get("id", key) for key, record in records.items()]
        e.update(status="succeeded", compactions=0, compaction_failed=0, look_reads=0, look_checks=0, active_work_seconds=0, visited_urls=[], search_candidates=[])
        password_page = False; active = [_active_seconds(record["events"]) for record in records.values()]
        e["active_work_seconds"] = sum(active) if all(v is not None for v in active) else None
        e["sandbox_session_ids"] = sorted(set(e.get("sandbox_session_ids", [])) | set().union(*(_session_ids(r["events"]) for r in records.values())))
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
                if (kind == "tool.result" and p.get("ok") is True
                        and p.get("tool") in {"web_fetch", "web_search"}):
                    result = json.loads(p["result"])
                    if p["tool"] == "web_search":
                        e["search_candidates"] += [s["url"] for s in result.get("sources", [])]
                    elif result.get("retrieved") is True:
                        # web_fetch returns the final URL after redirects, not the requested URL.
                        url = result["url"]; parsed = urlparse(url)
                        if (parsed.scheme in {"http", "https"}
                                and parsed.hostname in client.allowed_domains):
                            e["visited_urls"].append(url)
                if kind == "tool.call":
                    e["login_attempted"] |= password_page and p["tool"] in {
                        "sandbox_browser_fill_form", "sandbox_browser_type"}
                    e["look_reads"] += int(lte.look_read_call(p["tool"], p.get("arguments", {})))
        for field in ("visited_urls", "search_candidates"):
            e[field] = list(dict.fromkeys(e[field]))
    return next(reversed(records.values()))["run"]["status"] if records else None
_TERMINAL = {"succeeded", "failed", "cancelled", "canceled"}
def _quiesce(client, conv, e, release_by, cancel=False, *, hard_stop=None):
    monitor = client.monitor; hard_stop = release_by if hard_stop is None else hard_stop
    known, sessions, runs, sandbox = set(e.get("run_ids", [])), set(e.get("sandbox_session_ids", [])), {}, {}
    def query(method, *args):
        monitor.client.timeout = _remaining(release_by, 5); return method(*args)
    def failed(where, exc):
        message = f"{where}: {type(exc).__name__}: {exc}"; errors = e.setdefault("cleanup_errors", [])
        if message not in errors:
            errors.append(message); e["error_message"] += f"; cleanup {message}"
        e["crashes"] = 1
    while True:
        boxes, workspace, healthy = None, None, True
        try: boxes = client.container_runs(conv); known.update(boxes.values())
        except Exception as exc: failed("container discovery", exc); healthy = False  # noqa: BLE001 — record error; clean independent resources
        try:
            known.update(r["id"] for t in query(monitor.tasks, conv) if (r := t.get("latest_run")))
        except Exception as exc: failed("tasks", exc); healthy = False  # noqa: BLE001 — record error; clean independent resources
        for rid in sorted(known):
            try:
                runs[rid] = query(monitor.run, rid)
                sessions.update(_session_ids(query(monitor.events, rid)))
            except Exception as exc: failed(f"run/events {rid}", exc); healthy = False  # noqa: BLE001 — record error; clean independent resources
            if (cancel or not healthy) and runs.get(rid, {}).get("status") not in _TERMINAL:
                try:
                    response = monitor.client.post(f"{monitor.base}/v1/runs/{rid}/cancel",
                        headers=monitor.headers, timeout=_remaining(release_by, 5))
                    if response.status_code != 409: response.raise_for_status()
                except Exception as exc: failed(f"cancel {rid}", exc); healthy = False  # noqa: BLE001 — record error; clean independent resources
        e["run_ids"], e["sandbox_session_ids"] = sorted(known), sorted(sessions)
        try: workspace = client.workspace(conv)
        except Exception as exc: failed("workspace", exc); healthy = False  # noqa: BLE001 — record error; clean independent resources
        try:
            sandbox = client.close_sandbox(sessions, hard_stop)
            if set(sandbox) != sessions or not all(r["absent"] for r in sandbox.values()):
                raise RuntimeError("sandbox sessions did not close")
        except Exception as exc: failed("sandbox close", exc); healthy = False  # noqa: BLE001 — record error; clean independent resources
        e["cleanup"] = {"runs": list(runs.values()), "workspace": workspace, "containers": boxes, "sandbox": sandbox}
        if (healthy and all(r["status"] in _TERMINAL for r in runs.values())
                and workspace["idle"] and not boxes):
            e.update(hung_or_zombies=int(bool(e.get("hung_or_zombies"))), lock_leaks=0); return
        if isinstance(client, _StackPico) and boxes and (not healthy or cancel and time.monotonic() >= release_by - 10):
            e["cleanup_forced"] = e["cleanup"]
            if healthy: e["hung_or_zombies"] = 1
            try:
                subprocess.check_output(["docker", "rm", "-f", *boxes],
                                        timeout=_remaining(hard_stop))
            except Exception as exc: failed("container remove", exc)  # noqa: BLE001 — record error; clean independent resources
        if time.monotonic() >= release_by:
            e.update(hung_or_zombies=None if boxes is None else int(bool(boxes) or any(
                r.get("status") not in _TERMINAL for r in runs.values())),
                     lock_leaks=None if workspace is None else int(not workspace["idle"]))
            raise TimeoutError("background run/resources did not terminate")
        threading.Event().wait(min(.1, release_by - time.monotonic()))
@contextmanager
def execution_guard(client, conv, e, deadline, stop):
    release_by, cleanup_lock = deadline + 300, threading.Lock()
    client.release_by = release_by; client._workspace_key(conv)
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
        try: cleanup(bool(sys.exc_info()[0]) or bool(e.get("crashes")) or stop.is_set())
        except Exception: stop.set(); raise
        finally:
            if time.monotonic() >= deadline: stop.set()
            timer.cancel(); timer.join(); client.client.close()
