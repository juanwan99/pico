"""B2a: drill-only browser coordination and exact, read-only personal-ledger comparison."""
import csv
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
DRILL_SCHOOL_ID = 'dd792255-de1c-4c6e-a750-5b15c7a213c1'
STOPPED = {'failed', 'paused', 'cancelled', 'canceled', 'stopped', 'aborted', 'interrupted'}

@dataclass(frozen=True)
class EduConfig:
    edu_base: str
    pico_ui_base: str
    school_id: str
    login_name: str
    password_env: str = 'EDU_ACCEPT_PASSWORD'

def validate_edu_config(cfg):
    if (cfg is None or cfg.school_id != DRILL_SCHOOL_ID or not cfg.login_name.startswith('drill.')
            or not cfg.edu_base.strip() or not cfg.pico_ui_base.strip()):
        raise ValueError('E cases require drill school, drill.* login and both base URLs')

def supported(case): return case.get('group') == 'E'

def _artifacts_present(case, out):
    required = list(case['required_artifacts'])
    if case['id'] == 'E7':
        required += [f'versions/v{i}/plan.{ext}' for i in range(1, 5) for ext in ('docx', 'xlsx')]
    present = lambda p: p.is_file() and p.stat().st_size > 0
    captured = lambda ext: any(present(p) and p.relative_to(out).parts[0] not in {'artifacts', 'inputs'} for p in out.rglob(ext))
    return (all(present(out / 'artifacts' / name) for name in required) and
            captured('*.png') and captured('*.har'))

def run_browser_case(spec, out_dir, deadline, *, browser_runner=None, checkpoint=None, stop=None):
    from pico_deep_eval_runner import _source
    cfg = EduConfig(**{k: spec[k] for k in ('edu_base', 'pico_ui_base', 'school_id', 'login_name')})
    validate_edu_config(cfg)
    turns, attachments = [], []
    for turn in spec['turns']:
        files = [str(_source(Path(spec.get('inputs_dir', out_dir)), name).resolve())
                 for name in turn.get('attachments', [])]
        attachments.extend(files); prompt = turn['prompt']
        if spec.get('allowed_domains'):
            prompt += '\n仅允许以下域名，导航、跳转、引用均受此限制，禁止登录：' + ', '.join(spec['allowed_domains'])
        turns.append({**turn, 'prompt': prompt, 'attachments': files})
    timeout = deadline - time.monotonic()
    if timeout <= 0: raise TimeoutError('browser deadline before launch')
    payload = {**cfg.__dict__, 'case_id': spec['id'], 'turns': turns, 'attachments': attachments,
               'out_dir': str(out_dir), 'timeout_s': timeout}
    del payload['password_env']
    stop = stop if stop is not None else threading.Event()
    if browser_runner is None:
        script = ROOT / 'scripts/pico_deep_eval_browser.mjs'
        if not script.is_file(): raise FileNotFoundError(script)
        proc = subprocess.Popen(['node', str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, start_new_session=True,
            env={**os.environ, 'EDU_ACCEPT_PASSWORD': os.environ.get(spec.get('password_env', 'EDU_ACCEPT_PASSWORD'), '')})
        done = threading.Event()
        def kill():
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass  # swallow-ok: browser process group already exited
        def watch():
            while not done.wait(.05):
                if stop.is_set() or time.monotonic() >= deadline: stop.set(); kill(); return
        watcher = threading.Thread(target=watch); watcher.start(); receipt = None
        try:
            proc.stdin.write(json.dumps(payload) + '\n'); proc.stdin.flush()
            for line in proc.stdout:
                message = json.loads(line)
                if stop.is_set(): raise TimeoutError('browser cancelled')
                if message['type'] == 'result': receipt = message['evidence']; break
                response = checkpoint(message)
                proc.stdin.write(json.dumps(response) + '\n'); proc.stdin.flush()
            if receipt is None: raise subprocess.CalledProcessError(proc.wait(timeout=max(.01, deadline - time.monotonic())), proc.args)
        finally:
            done.set(); kill(); watcher.join(); proc.wait(timeout=max(.01, deadline + 300 - time.monotonic()))
            proc.stdin.close(); proc.stdout.close()
    else: receipt = browser_runner(payload, checkpoint=checkpoint, stop=stop)
    if stop.is_set() or time.monotonic() >= deadline: raise TimeoutError('browser deadline/cancellation')
    common = ('sso_ok preview_ok download_ok conversation_id run_ids status completed_turns '
              'active_work_seconds elapsed_seconds visited_urls login_attempted run_statuses')
    specific = {'E2': 'sse_events sse_span_seconds sse_disconnects proxy_errors',
        'E3': 'refreshed_mid_run same_session_reconnected history_intact',
        'E4': 'context_a_closed context_b_isolated same_session_recovered history_intact',
        'E5': 'stop_clicked resumed_same_session stopped_run_id', 'E7': 'versions_verified'}
    from pico_deep_eval_report import REDLINES
    keys = common.split() + specific.get(spec['id'], '').split() + list(REDLINES) + ['reconciliation_error']
    e = {k: receipt[k] for k in keys if k in receipt}
    if 'visited_urls' in e:
        e['visited_urls'] = [urlunsplit((*urlsplit(u)[:3], '', '')) for u in e['visited_urls']]
    e['evidence_artifacts_present'] = _artifacts_present(spec, Path(out_dir))
    return e

def fetch_wallet_snapshot(cfg, edu_token, *, http_get=None):
    validate_edu_config(cfg)
    response = (http_get or httpx.get)(f'{cfg.edu_base.rstrip("/")}/api/v1/schools/{cfg.school_id}/ai/wallet',
        headers={'Authorization': f'Bearer {edu_token}'}, timeout=10)
    response.raise_for_status(); return response.json()

def _points(value):
    if isinstance(value, dict): value = None if value.get('tokens_unknown') else value.get('points')
    if value is None or isinstance(value, float) or str(value).strip().lower() in {'', 'unknown'}:
        return 'unknown'
    number = Decimal(value)
    return str(number) if number.is_finite() else 'unknown'

def stopped_record(record):
    run = dict(record['run'])
    if run['status'] == 'succeeded':
        stop = None
        for event in record['events']:
            if event.get('type', event.get('kind')) != 'run.status':
                continue
            payload = event.get('payload', {})
            if payload.get('code') in {'wall.stop', 'spend.stop'}:
                stop = event
            elif payload.get('status') == 'running':
                stop = None
        if stop is not None:
            run['status'] = 'paused'
            run['ended_at'] = stop.get('created_at')
    return {**record, 'run': run}


def _utc_seconds(value):
    at = datetime.fromisoformat(value)
    return at.replace(tzinfo=at.tzinfo or UTC).timestamp()


def model_calls_after_stop(record):
    """Compare request clocks with stopped intervals; model steps may be buffered."""
    ended = record['run'].get('ended_at')
    ended = _utc_seconds(ended) if ended else None
    stopped, steps, start = False, 0, None
    intervals, requests, timings = [], set(), 0
    for event in record['events']:
        kind, payload = event.get('type', event.get('kind')), event.get('payload', {})
        at = event.get('created_at')
        at = _utc_seconds(at) if at else None
        if kind == 'run.cancel_requested' or (kind == 'run.status' and (payload.get('status') in STOPPED
                or payload.get('code') in {'wall.stop', 'spend.stop'})):
            if not stopped:
                start = at
            stopped = True
        elif kind == 'run.status' and payload.get('status') == 'running':
            if stopped:
                intervals.append((start, at))
            stopped = False
        if kind == 'agent.step' and payload.get('phase') == 'model':
            steps += 1
        if kind == 'run.timing':
            timings += 1
            origin = _utc_seconds(payload['started_at'])
            requests.update(origin + a / 1000 for a, _ in payload.get('llm_ms', []))
    if stopped:
        intervals.append((start, None))
    elif ended is not None:
        intervals.append((ended, None))
    if not steps and not requests:
        return 0
    if not timings or not intervals or any(a is None for a, _ in intervals):
        return None
    return sum(any(at > a and (b is None or at < b) for a, b in intervals) for at in requests)


def billing_violation(record, pico_points, edu_points):
    record = stopped_record(record)
    p, d = _points(pico_points), _points(edu_points)
    status = record['run']['status']
    if status == 'failed':
        return 'unknown' in (p, d) or any(Decimal(v) != 0 for v in (p, d))
    if status in STOPPED:
        return ('unknown' in (p, d) or Decimal(p) != Decimal(d)
                or model_calls_after_stop(record) != 0)
    return False


def collect_case_billing(case, run_ids, run_statuses, *, pico_billing_fn, edu_ledger_fn, errors=None):
    runs = []; errors = [] if errors is None else errors
    for rid in run_ids:
        row = {'case_id': case['id'], 'run_id': rid, 'status': run_statuses[rid]}
        for side, fn in [('pico', pico_billing_fn), ('edu', edu_ledger_fn)]:
            try: row[f'{side}_points'] = _points(fn(rid, **({'status': row['status']} if side == 'pico' else {})))
            except Exception as exc:  # noqa: BLE001 — retain this row, mark unknown and preserve safe failure type
                row[f'{side}_points'] = 'unknown'; errors.append(f'{rid}:{side}:{type(exc).__name__}')
        runs.append(row)
    return {'case_id': case['id'], 'runs': runs}

def reconcile_e_batch(batch_dir, current_runs, out_artifacts_dir, e):
    runs = [r for path in sorted(Path(batch_dir).glob('runs/E*/r*-*/billing.json'))
            for r in json.loads(path.read_text())['runs']] + list(current_runs)
    errors = len({f'E{i}' for i in range(1, 9)} - {r['case_id'] for r in runs})
    Path(out_artifacts_dir).mkdir(parents=True, exist_ok=True)
    with (Path(out_artifacts_dir) / 'reconciliation.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['case_id', 'run_id', 'status', 'pico_points', 'edu_points', 'match'])
        writer.writeheader()
        for r in sorted(runs, key=lambda r: (r['case_id'], r['run_id'])):
            p, d = [_points(None if r.get('tokens_unknown') else r.get(f'{side}_points')) for side in ('pico', 'edu')]
            known = 'unknown' not in (p, d)
            overcharge = (r['status'] == 'failed' and any(v != 'unknown' and Decimal(v) != 0 for v in (p, d))
                          or r['status'] in STOPPED - {'failed'} and r.get('model_calls_after_stop') != 0)
            if overcharge: e['billing_overcharges'] = 1
            match = known and Decimal(p) == Decimal(d) and not overcharge
            errors += int(not match)
            writer.writerow({k: r[k] for k in ('case_id', 'run_id', 'status')} |
                            {'pico_points': p, 'edu_points': d, 'match': str(match).lower()})
    e['reconciliation_error'] = max(e.get('reconciliation_error', 0), errors)


def execute_edu_case(case, round_no, batch, meta, clock, stop, seed, *, edu_config,
                     browser_runner=None, edu_ledger_client=None, residual_checker=None,
                     mem_reader=None, min_mem_mb=8192):
    from pico_deep_eval_runner import _json, cli, generators, stack
    validate_edu_config(edu_config)
    uid = uuid.uuid4().hex; out = batch / 'runs' / case['id'] / f'r{round_no}-{uid}'
    out.mkdir(parents=True); started = clock(); _, _, end = cli._night_bounds(started, meta)
    deadline = time.monotonic() + (end - started).total_seconds()
    e = {'started_at': started.isoformat(), 'status': 'pending', 'run_ids': []}
    grade, bills = {'ok': False}, {'case_id': case['id'], 'runs': []}
    state, statuses, done = {'run_ids': [], 'error_message': ''}, {}, threading.Event()
    _json(out / 'meta.json', {'case': case, 'round': round_no, 'uid': uid, 'seed': seed})
    def checkpoint(message):
        if stop.is_set(): raise TimeoutError('batch cancelled')
        if message['type'] == 'session':
            e['conversation_id'] = message['conversation_id']
            state['guarded'] = guards.enter_context(stack.execution_guard(edu_ledger_client.lifecycle(e['conversation_id'], edu_config), e['conversation_id'], state, deadline, stop))
        else:
            if not state.get('guarded'): raise ValueError('session checkpoint required before dispatch')
            rid = message['run_id']; statuses[rid] = 'stopped' if message['type'] == 'stopped' else message['status']
            state['run_ids'] = e['run_ids'] = list(statuses)
            if message['type'] == 'stopped':
                e['stopped_run_id'] = rid
                if residual_checker is None: raise ValueError('stop residual checker required')
                residual = residual_checker(e['conversation_id'], rid, edu_config)
                for key in ('residual_locks_after_stop', 'residual_containers_after_stop', 'workspace_idle'): e[key] = residual[key]
                if any(residual[k] != 0 for k in ('residual_locks_after_stop', 'residual_containers_after_stop')) or residual['workspace_idle'] is not True: raise RuntimeError('stop residuals')
                e['stop_checkpoint_verified'] = True
        return {'continue': True}
    def monitor():
        try:
            while not done.wait(.05):
                if (mem_reader or cli.read_mem_available_mb)() < min_mem_mb: e.update(crashes=1, error_message='MemAvailable below threshold'); stop.set(); return
        except Exception as exc: e.update(crashes=1, error_message=type(exc).__name__); stop.set()  # noqa: BLE001 — retain failure and cancel batch
    watcher = threading.Thread(target=monitor)
    try:
        if stop.is_set(): raise TimeoutError('batch cancelled')
        truth = generators.generate_for_case(case['id'], out / 'inputs', seed=seed) if case.get('generator') else None
        with ExitStack() as guards:
            watcher.start()
            try:
                receipt = run_browser_case({**case, **edu_config.__dict__, 'inputs_dir': out / 'inputs'}, out, deadline, browser_runner=browser_runner, checkpoint=checkpoint, stop=stop)
                e.update(receipt)
                if 'run_statuses' in receipt: statuses.update(e.pop('run_statuses'))
                for rid in receipt['run_ids']: statuses.setdefault(rid, 'unknown')
                state['run_ids'] = list(statuses)
                if not statuses or not state.get('guarded'): raise ValueError('browser returned no guarded session/runs')
                if (e['status'] != 'succeeded' or e.get('sse_disconnects') or e.get('proxy_errors')
                        or any(s not in STOPPED | {'succeeded'} for s in statuses.values())):
                    raise RuntimeError('browser returned incomplete execution')
                if case['id'] == 'E5' and (not e.get('stop_checkpoint_verified') or e['stopped_run_id'] not in receipt['run_ids']): raise ValueError('stop checkpoint missing')
                state['guarded'](False)  # A cleanup timeout reaches the guard as an exception: cancel.
            finally: done.set(); watcher.join()
    except Exception as exc:  # noqa: BLE001 — retain failure type, never credentials from exception text
        e['crashes'] = 1; e.setdefault('error_message', type(exc).__name__); grade['ok'] = False
    finally:
        for key in ('lock_leaks', 'hung_or_zombies', 'crashes'):
            if key in state: e[key] = max(e.get(key, 0), state[key]) if state[key] is not None else None
        for run in state.get('cleanup', {}).get('runs', []):
            expected_stop = (case['id'] == 'E5' and run['id'] == e.get('stopped_run_id')
                and e.get('stop_checkpoint_verified') and run['status'] in STOPPED - {'failed'})
            statuses[run['id']] = 'stopped' if expected_stop else run['status']
            if not expected_stop and run['status'] != 'succeeded': e['status'] = run['status']
        e['run_ids'] = list(statuses)
        try:
            bills = collect_case_billing(case, statuses, statuses, pico_billing_fn=lambda rid, **kw: edu_ledger_client.pico_billing(rid, **kw), edu_ledger_fn=lambda rid: edu_ledger_client.edu_ledger(rid), errors=e.setdefault('billing_errors', []))
            if e['billing_errors']: e['crashes'] = 1
            for row in bills['runs']:
                if row['status'] in STOPPED:
                    monitor = edu_ledger_client.lifecycle(e['conversation_id'], edu_config).monitor
                    record = {'run': monitor.run(row['run_id']), 'events': monitor.events(row['run_id'])}
                    record['run']['status'] = row['status']
                    row['model_calls_after_stop'] = model_calls_after_stop(record)
                    if billing_violation(record, row['pico_points'], row['edu_points']):
                        e['billing_overcharges'] = 1
            if case['id'] == 'E8': reconcile_e_batch(batch, bills['runs'], out / 'artifacts', e)
            e['evidence_artifacts_present'] = _artifacts_present(case, out)
            if not e.get('crashes'): grade = stack._StackPico.grade(None, case, out / 'artifacts', truth, e, deadline)
            if not e['evidence_artifacts_present']: grade.setdefault('reliability_failures', []).append('executor evidence artifacts missing')
        except Exception as exc: e.update(crashes=1, error_message=e.get('error_message', '') + '; final evidence:' + type(exc).__name__)  # noqa: BLE001 — retained failure, no fake pass
        e['ended_at'] = clock().isoformat(); e['window_overlap'] = cli.is_window_overlap(clock(), meta)
        grade['ok'] = bool(grade['ok'] and e.get('evidence_artifacts_present') and not any(
            e.get(k) for k in ('window_overlap', 'crashes', 'billing_overcharges', 'reconciliation_error')))
        for name, value in [('evidence', e), ('billing', bills), ('grade', grade), ('observations', {})]:
            _json(out / f'{name}.json', value)
    return {'ok': grade['ok'], 'out': str(out)}
