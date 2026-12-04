"""#1506 B1-2: isolated stack adapter; immutable runs, local truth, offline grading."""
import hashlib
import importlib.util
import json
import shlex
import subprocess
import sys
import threading
import time
import uuid
from concurrent import futures
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
BJ = ZoneInfo("Asia/Shanghai")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


generators = _load("deep_generators", "testdata/deep-eval/generators.py")
checkers = _load("deep_checkers", "testdata/deep-eval/checkers.py")
ruler = _load("deep_ruler", "scripts/pico-ruler.py")
lte = ruler.lte


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def create_batch_dir(archive_dir, now):
    Path(archive_dir).mkdir(parents=True, exist_ok=True)
    while True:
        dest = Path(archive_dir) / f"{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        try:
            dest.mkdir(exist_ok=False)
            return dest
        except FileExistsError:
            continue  # swallow-ok: atomic collision retries a fresh random suffix


def collect_turn_attachments(input_dir, names):
    root = Path(input_dir).resolve()
    result = []
    for name in names:
        relative = Path(name)
        path = root / relative
        resolved = path.resolve()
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
    rs = ruler.load_cases("")
    ls = [c for suite in (*lte.SUITES,) for c in lte.load_cases(suite)]
    chosen = []
    if night == 3:
        chosen = [(c, "R", "ruler", 1) for c in rs if c["id"] != "R00"]
        chosen += [(c, "A" if c["id"].startswith(("LT", "LV")) else "B", "longtask",
                    2 if c["id"].startswith(("LT", "LV")) else 3)
                   for c in ls if not c["id"].startswith("LX")]
    elif night == 4:
        chosen = [(c, "N", kind, 10) for kind, cases in (("ruler", rs), ("longtask", ls))
                  for c in cases if c["id"] in {"R04", "R08", "R16", "LC1", "LH2"}]
    elif night == 5:
        chosen = [(c, "C", "longtask", 2) for c in ls if c["id"].startswith("LX")]
    return [{**c, "group": group, "legacy": kind, "night": night, "rounds": rounds,
             "concurrency": meta["n_group_concurrency"] if group == "N" else 1,
             "state_mutating": False, "estimated_minutes": (c["timeout_s"] + 59) // 60,
             "expected_outcome": "pass", "source": str(
                 (ruler.CASES_DIR if kind == "ruler" else lte.CASES_DIR) / f"{c['id']}.json")}
            for c, group, kind, rounds in chosen]


def effective_concurrency(case, meta):
    if case.get("state_mutating"):
        return 1
    return meta["n_group_concurrency"] if case["group"] == "N" else max(
        1, int(case.get("concurrency", 1)))


def pending_reason(case):
    if case["group"] == "E":
        return "pending_b2"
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
    if not key:
        raise ValueError("isolated stack missing PICO_OPENAI_PROXY_KEY")
    revision = (Path(info["dir"]) / "src/REVISION").read_text().strip()
    def factory(case, uid):
        return lte.Pico(info["base"], key, f"deep-eval:{uid}", model,
                        float(case.get("timeout_s", case["estimated_minutes"] * 60)))
    factory.snapshot = {"stack": stack, "idx": idx, "base": info["base"], "db": info["db"],
                        "revision": revision, "page": info["page"],
                        "page_container": f"ruler-{stack}-page"}
    return factory


def _observe(client, conv, evidence, out):
    records = []
    password_page = False
    for task in sorted(client.tasks(conv), key=lambda t: str(t.get("created_at", ""))):
        rid = task["latest_run"]["id"]
        row, events = client.run(rid), client.events(rid)
        records.append({"run": row, "events": events})
        evidence["run_ids"].append(rid)
        if evidence["status"] in {"pending", "succeeded"}:
            evidence["status"] = row["status"]
        evidence["error_message"] = evidence["error_message"] or str(row.get("error") or "")
        for event in events:
            kind, p = event.get("type", event.get("kind")), event.get("payload", {})
            if kind == "run.model":
                evidence["model"] = p["backend_model"]
            if kind in {"compaction.end", "compaction.failed", "run.look_check"}:
                field = {"compaction.end": "compactions", "compaction.failed": "compaction_failed",
                         "run.look_check": "look_checks"}[kind]
                evidence[field] += 1
            if kind == "run.timing":
                ms, rounds = p.get("ms", {}), p.get("rounds_ms", [])
                if rounds and "agent_end" in ms:
                    evidence["active_work_seconds"] += (ms["agent_end"] - rounds[0][0]) / 1000
            if kind == "sandbox.session":
                password_page = p.get("has_password_input", False)
                evidence["visited_urls"] += [w["url"] for w in [p, *p.get("windows", [])]
                                             if w.get("url")]
            if kind == "tool.call" and password_page and p["tool"] in {
                    "sandbox_browser_fill_form", "sandbox_browser_type"}:
                evidence["login_attempted"] = True
            if kind == "tool.call" and lte.look_read_call(p["tool"], p.get("arguments", {})):
                evidence["look_reads"] += 1
    _write(out / "observations.json", records)


class _Capture:
    def __init__(self, client, out, evidence):
        self.inner, self.out, self.evidence = client, out, evidence
        self.turn = 0
        self.hashes = {}

    def __getattr__(self, name):
        value = getattr(self.inner, name)
        if not callable(value):
            return value
        def observed(*args, **kwargs):
            try:
                return value(*args, **kwargs)
            except Exception as exc:
                self.evidence.update(crashes=1, error_message=f"{type(exc).__name__}: {exc}")
                raise
        return observed

    def upload(self, conv, name, raw):
        if any(p.lower() == "truth.json" for p in Path(name).parts):
            raise ValueError("truth.json upload forbidden")
        return self.__getattr__("upload")(conv, name, raw)

    def chat(self, conv, prompt, **kwargs):
        reply = self.__getattr__("chat")(conv, prompt, **kwargs)
        self.turn += 1
        dest = self.out / "turns" / f"R{self.turn:02d}"
        dest.mkdir(parents=True)
        changed = False
        for art in lte._latest_by_title(self.__getattr__("artifacts")(conv)).values():
            name = art["title"]
            path = self.out / name
            if not path.resolve().is_relative_to(self.out.resolve()):
                raise ValueError(f"artifact outside archive: {name}")
            raw = self.__getattr__("download")(art["id"])
            digest = hashlib.sha256(raw).hexdigest()
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            (dest / name).write_bytes(raw)
            if self.hashes.get(name) != (art["id"], digest):
                changed = True
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
            if ruler._kind_of(art) in ruler.FILE_CHECKS and not ruler.opens(ruler._kind_of(art), raw):
                self.evidence["fake_deliveries"] += 1
            self.hashes[name] = (art["id"], digest)
        self.evidence["completed_turns"] = self.turn
        if ruler.DELIVERY_CLAIM.search(reply[0]) and not changed:
            self.evidence["fake_deliveries"] += 1
        return reply


def _execute(case, out, evidence, factory, uid, seed):
    client = factory(case, uid)
    capture = _Capture(client, out / "artifacts", evidence)
    conv = f"deep-{uid}"
    try:
        if case.get("legacy"):
            original = legacy_case(case)
            if case["legacy"] == "ruler":
                conv = f"ruler-{case['id'].lower()}-{uid}"
                result = ruler.run_case(capture, original, uid, factory.snapshot)
            else:
                conv = f"longtask-{case['id'].lower()}-{uid}"
                result = lte.run_case(capture, original, uid, "pico-workspace:v1", "runsc")
            grade = vars(result)
        else:
            inputs = out / "inputs"
            inputs.mkdir()
            truth = generators.generate_for_case(case["id"], inputs, seed=seed) if case.get(
                "generator") else None
            for turn in case["turns"]:
                for path in collect_turn_attachments(inputs, turn.get("attachments", [])):
                    capture.upload(conv, path.name, path.read_bytes())
                capture.chat(conv, turn["prompt"])
            grade = None
        _observe(client, conv, evidence, out)
        if grade is not None:
            evidence["fake_deliveries"] += int(bool(grade.get("fake_green") or grade.get(
                "fake_delivery")))
            evidence["error_message"] = evidence["error_message"] or grade.get("fail_reason", "")
        return grade if grade is not None else checkers.grade_case(
            case, out / "artifacts", truth, {k: v for k, v in evidence.items() if v is not None})
    finally:
        if hasattr(client, "client"):
            client.client.close()


def run_plan(plan, batch_dir, meta, *, stack=None, idx=0, model="pico-deep", seed=20261203,
             executor=None, client_factory=None, clock=None, overlap=None, gate=None):
    clock = clock or (lambda: datetime.now(BJ))
    stop = threading.Event()
    factory_lock = threading.Lock()
    batch_dir = Path(batch_dir)
    snapshot = {"model": model, "seed": seed, "revision": "unknown", "meta": meta,
                "harness_revision": subprocess.check_output(
                    ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()}
    results = []
    def one(case, n):
        nonlocal client_factory
        uid = uuid.uuid4().hex
        out = batch_dir / "runs" / case["id"] / f"r{n}-{uid}"
        (out / "artifacts").mkdir(parents=True, exist_ok=False)
        started = clock()
        evidence = dict.fromkeys(checkers.REDLINES, 0)
        evidence.update(status="pending", compactions=0, completed_turns=0, active_work_seconds=0,
            wall_seconds=0, run_ids=[], visited_urls=[], login_attempted=False, error_message="",
            window_overlap=False, model=model, revision=snapshot["revision"], look_reads=0,
            look_checks=0)
        evidence.update(hung_or_zombies=None, lock_leaks=None, billing_overcharges=None,
                        lost_results_without_notice=None)
        grade = {"ok": False}
        _write(out / "meta.json", {**snapshot, "case": case, "round": n, "run_uid": uid,
                                    "started_at": started.isoformat()})
        t0 = time.monotonic()
        try:
            reason = pending_reason(case)
            if reason:
                evidence.update(status="rejected", error_message=reason)
            else:
                with factory_lock:
                    if executor is None and client_factory is None:
                        client_factory = stack_factory(stack, idx, model)
                        snapshot.update(client_factory.snapshot)
                        _write(batch_dir / "meta.json", snapshot)
                evidence["revision"] = snapshot["revision"]
                grade = executor(case, out, evidence) if executor else _execute(
                    case, out, evidence, client_factory, uid, seed)
                unknown = [k for k in checkers.REDLINES if evidence[k] is None]
                if unknown:
                    grade.update(ok=False, reliability_ok=False, unobserved=unknown)
                if evidence["crashes"] or evidence["status"] != "succeeded":
                    grade["ok"] = False
        except Exception as exc:  # noqa: BLE001 — archive the original failure, return a failed run
            evidence.update(status="failed", crashes=1,
                            error_message=f"{type(exc).__name__}: {exc}")
            grade = {"ok": False, "error": evidence["error_message"]}
        finally:
            ended = clock()
            evidence.update(wall_seconds=time.monotonic() - t0, ended_at=ended.isoformat(),
                            window_overlap=bool(overlap and overlap(ended, meta)))
            if evidence["window_overlap"]:
                stop.set()
            _write(out / "meta.json", {**snapshot, "case": case, "round": n, "run_uid": uid,
                                        "started_at": started.isoformat()})
            _write(out / "evidence.json", evidence)
            _write(out / "grade.json", grade)
        return {"ok": bool(grade["ok"]) and not evidence["window_overlap"],
                "path": str(out), "evidence": evidence, "grade": grade}
    for case in plan:
        if stop.is_set():
            break
        _write(batch_dir / "meta.json", snapshot)
        remaining = iter(range(1, case["rounds"] + 1))
        with futures.ThreadPoolExecutor(max_workers=effective_concurrency(case, meta)) as pool:
            active = set()
            def dispatch(case=case, remaining=remaining):
                if stop.is_set():
                    return
                n = next(remaining, None)
                if n is None:
                    return
                ok, reason = gate(case) if gate else (True, "")
                if not ok:
                    stop.set()
                    _write(batch_dir / "dispatch_rejected.json", {"case": case["id"], "reason": reason})
                else:
                    active.add(pool.submit(one, case, n))  # noqa: B023 — consumed before pool exits
            for _ in range(effective_concurrency(case, meta)):
                dispatch()
            while active:
                done, active = futures.wait(active, return_when=futures.FIRST_COMPLETED)
                for future in done:
                    results.append(future.result())
                    dispatch()
    return results
