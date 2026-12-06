#!/usr/bin/env python3
"""#1506 B1-1: offline night plan and dispatch gates; execution follows in B1-2."""

import argparse
import importlib.util
import os
import shlex
import subprocess
import sys
import time as time_mod
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pico_deep_eval_edu import DRILL_SCHOOL_ID, EduConfig, supported, validate_edu_config

ROOT = Path(__file__).resolve().parents[1]
BJ = ZoneInfo("Asia/Shanghai")
_spec = importlib.util.spec_from_file_location(
    "deep_eval_generators", ROOT / "testdata/deep-eval/generators.py")
_generators = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_generators)
load_cases = _generators.load_cases


def _night_bounds(now, meta):
    """Use an aware timestamp and the night beginning on/before it, in Beijing."""
    local = now.astimezone(BJ)
    start = datetime.combine(local.date(), time.fromisoformat(meta["night_window_bj"][0]), BJ)
    if local < start:
        start -= timedelta(days=1)
    end = datetime.combine(start.date() + timedelta(days=1),
                           time.fromisoformat(meta["night_window_bj"][1]), BJ)
    return local, start, end


def in_night_window(now, meta):
    local, start, end = _night_bounds(now, meta)
    return start <= local <= end


def can_dispatch(now, estimated_minutes, meta):
    local, _, end = _night_bounds(now, meta)
    if not in_night_window(now, meta):
        return False, "outside night window (Asia/Shanghai)"
    cutoff = datetime.combine(end.date(), time.fromisoformat(meta["cutoff_bj"]), BJ)
    if local >= cutoff:
        return False, f"cutoff reached: {cutoff.isoformat()}"
    hard_stop = datetime.combine(end.date(), time.fromisoformat(meta["hard_stop_bj"]), BJ)
    if local + timedelta(minutes=estimated_minutes) > hard_stop:
        return False, f"estimated end exceeds hard_stop: {hard_stop.isoformat()}"
    return True, "time gates passed"


def is_window_overlap(ended_at, meta):
    local, _, end = _night_bounds(ended_at, meta)
    hard_stop = datetime.combine(end.date(), time.fromisoformat(meta["hard_stop_bj"]), BJ)
    maintenance_start, maintenance_end = map(time.fromisoformat, meta["maintenance_window_bj"])
    return local > hard_stop or maintenance_start <= local.time() <= maintenance_end


def read_mem_available_mb(meminfo_path="/proc/meminfo"):
    for line in Path(meminfo_path).read_text(encoding="utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise ValueError(f"{meminfo_path}: missing MemAvailable field")


def run_precheck(cmd=None):
    if not cmd:
        return True, "precheck not configured"
    try:
        result = subprocess.run(shlex.split(cmd), capture_output=True, text=True,
                                timeout=30, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return False, f"precheck failed: {exc}"
    if result.returncode != 0:
        return False, f"precheck exit {result.returncode}: {result.stderr or result.stdout}"
    return True, "precheck passed"


def check_dispatch_gates(now, estimated_minutes, meta, *, min_mem_mb=8192,
                         mem_reader=read_mem_available_mb, precheck=run_precheck, clock=None):
    ok, reason = can_dispatch(now, estimated_minutes, meta)
    if not ok:
        return ok, reason
    try:
        available = mem_reader()
    except (OSError, ValueError) as exc:
        return False, f"MemAvailable unavailable: {exc}"
    if available < min_mem_mb:
        return False, f"MemAvailable {available} MB < {min_mem_mb} MB"
    ok, reason = precheck()
    if ok:
        ok, time_reason = can_dispatch((clock or (lambda: datetime.now(BJ)))(), estimated_minutes, meta)
        if not ok:
            return False, time_reason
    return ok, f"MemAvailable {available} MB; {reason}"


def wait_for_dispatch_gate(estimated_minutes, meta, *, gate, clock=None,
                           poll_interval_s=30, max_wait_s=900, sleep_fn=None,
                           cancel=None, on_wait=None):
    """Refs #1506, #1562: retry resource gates within the existing time window."""
    clock = clock or (lambda: datetime.now(BJ))
    sleep_fn = sleep_fn or time_mod.sleep
    started, checks = clock(), 0
    waited = 0.0
    while True:
        if cancel is not None and cancel.is_set():
            return False, 'cancelled while waiting for dispatch gate'
        now = clock()
        ok, reason = can_dispatch(now, estimated_minutes, meta)
        if not ok:
            return False, reason
        ok, reason = gate(now, estimated_minutes, meta)
        checks += 1
        elapsed = max((clock() - started).total_seconds(), waited)
        if ok:
            if checks > 1:
                reason += f' (after {elapsed:g}s, {checks - 1} retries)'
            return True, reason
        time_ok, time_reason = can_dispatch(clock(), estimated_minutes, meta)
        if not time_ok:
            return False, time_reason
        if elapsed >= max_wait_s:
            if checks > 1:
                reason += f' (waited {elapsed:g}s, {checks} checks)'
            return False, reason
        step = min(poll_interval_s, max_wait_s - elapsed)
        if not can_dispatch(clock() + timedelta(seconds=step), estimated_minutes, meta)[0]:
            return False, reason
        if on_wait is not None:
            on_wait(checks, elapsed, reason)
        interrupted = sleep_fn(step)
        waited += step
        if interrupted or (cancel is not None and cancel.is_set()):
            return False, 'cancelled while waiting for dispatch gate'


def build_night_plan(doc, *, night=None, case_ids=None):
    if case_ids is not None:
        unknown = set(case_ids) - {case["id"] for case in doc["cases"]}
        if unknown:
            raise ValueError(f"unknown case_id: {', '.join(sorted(unknown))}")
    plan = [case for case in doc["cases"]
            if (night is None or case["night"] == night)
            and (case_ids is None or case["id"] in case_ids)]
    if not plan:
        raise ValueError("empty night plan: no cases match the selection")
    return plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--night", type=int, choices=range(1, 7))
    parser.add_argument("--cases", help="comma-separated case IDs")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--archive-dir", type=Path, default=Path("/data/pico-deep-eval"))
    parser.add_argument("--min-mem-mb", type=int, default=8192)
    parser.add_argument("--precheck-cmd", help="external check; timeout 30s; no shell")
    parser.add_argument("--gate-poll-seconds", type=int, default=30)
    parser.add_argument("--gate-max-wait-seconds", type=int, default=900)
    parser.add_argument("--stack", help="existing isolated ruler stack")
    parser.add_argument("--idx", type=int, choices=range(3), default=0)
    parser.add_argument("--model", default="pico-deep")
    parser.add_argument("--seed", type=int, default=20261203)
    parser.add_argument("--include-legacy", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--report-out", type=Path)
    parser.add_argument("--edu-base")
    parser.add_argument("--pico-ui-base")
    parser.add_argument("--edu-school", default=DRILL_SCHOOL_ID)
    parser.add_argument("--edu-login")
    parser.add_argument("--edu-ledger-cmd", default=os.environ.get("PICO_DEEP_EVAL_EDU_LEDGER_CMD"))
    parser.add_argument("--pico-probe-cmd", default=os.environ.get("PICO_DEEP_EVAL_PICO_PROBE_CMD"))
    args = parser.parse_args(argv)
    if args.gate_poll_seconds <= 0:
        parser.error('--gate-poll-seconds must be > 0')
    if args.gate_max_wait_seconds < 0:
        parser.error('--gate-max-wait-seconds must be >= 0')
    if args.report_only:
        from pico_deep_eval_report import write_report
        try:
            summary = write_report(args.archive_dir, out_dir=args.report_out,
                                   baseline_path=args.baseline)
        except (FileNotFoundError, ValueError) as exc:
            print(f"report error: {exc}", file=sys.stderr)
            return 2
        print(f"report={(args.report_out or args.archive_dir) / 'report.md'} "
              f"valid_runs={summary['valid_runs']} ok={summary['ok']}")
        return 0 if summary['ok'] else 1
    doc = load_cases()
    ids = None if args.cases is None else [c.strip() for c in args.cases.split(",") if c.strip()]
    import pico_deep_eval_runner as driver
    if args.include_legacy:
        doc = {**doc, "cases": [*doc["cases"], *driver.load_legacy_plan(None, doc["meta"])]}
    try:
        plan = build_night_plan(doc, night=args.night, case_ids=ids)
    except ValueError as exc:
        parser.error(str(exc))
    edu_config = edu_ledger_client = residual_checker = None
    if not args.dry_run and any(supported(c) for c in plan):
        edu_config = EduConfig(args.edu_base or '', args.pico_ui_base or '', args.edu_school, args.edu_login or '')
        from pico_deep_eval_edu_live import LiveEduLedgerClient, make_residual_checker
        try:
            validate_edu_config(edu_config)
            edu_ledger_client = LiveEduLedgerClient(edu_config,
                edu_ledger_cmd=args.edu_ledger_cmd, pico_probe_cmd=args.pico_probe_cmd)
            residual_checker = make_residual_checker(edu_config, pico_probe_cmd=args.pico_probe_cmd)
        except ValueError as exc: parser.error(str(exc))
    clock = lambda: datetime.now(BJ)
    gate = lambda now, minutes, meta: check_dispatch_gates(
        now, minutes, meta, min_mem_mb=args.min_mem_mb, mem_reader=read_mem_available_mb,
        precheck=lambda: run_precheck(args.precheck_cmd), clock=clock)
    print(f"archive_dir={args.archive_dir}")
    print("night/id/rounds/concurrency/state_mutating/estimated_minutes")
    for case in plan:
        print("/".join(str(case[k]).lower() if k == "state_mutating" else str(case[k]) for k in
                       ("night", "id", "rounds", "concurrency", "state_mutating",
                        "estimated_minutes")))
        now = clock()
        if args.dry_run:
            ok, reason = gate(now, case["estimated_minutes"], doc["meta"])
        else:
            ok, reason = wait_for_dispatch_gate(
                case["estimated_minutes"], doc["meta"], gate=gate, clock=clock,
                poll_interval_s=args.gate_poll_seconds, max_wait_s=args.gate_max_wait_seconds,
                on_wait=lambda attempt, elapsed, reason, cid=case['id']: print(
                    f"case={cid} gate=wait attempt={attempt} elapsed_s={elapsed:g}: {reason}",
                    flush=True))
        print(f"checked_at={now.isoformat()} gate={'allow' if ok else 'reject'}: {reason}",
              flush=True)
        if not args.dry_run and not ok:
            print(f"dispatch rejected: {case['id']}: {reason}", file=sys.stderr)
            return 2
    if args.dry_run:
        return 0
    if not args.stack and any(not supported(c) for c in plan):
        print("B1-2b execution requires --stack (isolated stack)", file=sys.stderr)
        return 2
    try:
        report = driver.run_plan(plan, doc["meta"], args.archive_dir, stack_name=args.stack,
            idx=args.idx, model=args.model, seed=args.seed, clock=clock, edu_config=edu_config,
            edu_ledger_client=edu_ledger_client, residual_checker=residual_checker,
            mem_reader=read_mem_available_mb, min_mem_mb=args.min_mem_mb,
            gate=gate, gate_poll_s=args.gate_poll_seconds,
            gate_max_wait_s=args.gate_max_wait_seconds)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"archive={report['archive']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
