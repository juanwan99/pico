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
from decimal import Decimal, InvalidOperation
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

def billing_violation(record, pico_points, edu_points):
    if record['run']['status'] != 'failed':
        return False
    values = [pico_points] if edu_points == 'unchecked' else [pico_points, edu_points]
    return any(v == 'unknown' or Decimal(v) != 0 for v in map(_points, values))


def unchecked(reason):
    return {'edu_points': 'unchecked', 'raw_reconciliation': {'ok': None, 'reason': reason}}


class LedgerPollError(RuntimeError):
    """A later probe failed after this poll read debits or refreshed usage."""

    def __init__(self, error, rows, refreshed):
        self.error_type = type(error).__name__
        super().__init__(self.error_type)
        self.rows = rows
        self.refreshed = refreshed


def collect_case_billing(case, run_ids, run_statuses, *, pico_billing_fn, edu_ledger_fn,
                         raw_events_fn=None, raw_rows_fn=None, errors=None):
    runs = []; errors = [] if errors is None else errors
    for rid in run_ids:
        row = {'case_id': case['id'], 'run_id': rid, 'status': run_statuses[rid]}
        for side, fn, key, read_rows in (
                ('pico', pico_billing_fn, 'pico_events', raw_events_fn),
                ('edu', edu_ledger_fn, 'edu_rows', raw_rows_fn)):
            row[key] = None
            try:
                result = fn(rid, **({'status': row['status']} if side == 'pico' else {}))
                if side == 'edu' and isinstance(result, dict):
                    if 'pico_events' in result:
                        row.update(pico_events=result['pico_events'],
                                   pico_points=_points(result['pico_points']))
                    if result.get('points') == 'unchecked':
                        row.update(unchecked(result['reason']), edu_rows=result['edu_rows'])
                        continue
                row[f'{side}_points'] = _points(result)
                if isinstance(result, dict) and key in result:
                    row[key] = result[key]
                elif read_rows is not None and row[f'{side}_points'] != 'unknown':
                    row[key] = read_rows(rid)
            except LedgerPollError as exc:
                row.update(edu_points='unknown', edu_rows=exc.rows, **exc.refreshed,
                           raw_reconciliation={'ok': False, 'error': exc.error_type})
                errors.append(f'{rid}:edu:{exc.error_type}')
            except Exception as exc:  # noqa: BLE001 — retain failure type without credentials
                row[f'{side}_points'] = 'unknown'
                errors.append(f'{rid}:{side}:{type(exc).__name__}')
        if 'raw_reconciliation' not in row:
            row['raw_reconciliation'] = raw_reconciliation(
                row.get('pico_events'), row.get('edu_rows'))
        runs.append(row)
    return {'case_id': case['id'], 'runs': runs}


def _raw_amount(value):
    if not isinstance(value, str):
        return None
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):  # swallow-ok: invalid decimal is reported as unknown points
        return None
    return number if number.is_finite() else None


def _is_free_sandbox_event(event):
    return event.get('kind') == 'sandbox' and event.get('points') is None


def pico_usage(pico_events):
    """Validate raw usage independently of wallet availability."""
    errors = []
    events_by_id = {}
    required_ids = set()
    pico_ids = []
    pico_total = Decimal(0)
    for event in pico_events:
        if (not isinstance(event, dict) or not isinstance(event.get('id'), str)
                or not event['id'] or 'points' not in event
                or not isinstance(event.get('kind', 'llm'), str)
                or not event.get('kind', 'llm')
                or type(event.get('tokens_unknown')) is not bool
                or type(event.get('estimated')) is not bool):
            errors.append('invalid raw event fields')
            continue
        event_id = event['id']
        if event_id in events_by_id:
            errors.append(f'duplicate pico event id {event_id}')
        events_by_id[event_id] = event
        pico_ids.append(event_id)
        if event['estimated']:
            errors.append(f'unknown pico event {event_id}')
            continue
        if _is_free_sandbox_event(event):
            continue
        amount = _raw_amount(event['points'])
        if amount is None:
            errors.append(f'unknown pico points {event_id}')
            continue
        if (event['tokens_unknown']
                and event.get('kind', 'llm') not in {'search', 'api', 'image'}
                and (event.get('kind') == 'sandbox' or amount != 0)):
            errors.append(f'unknown pico tokens {event_id}')
            continue
        pico_total += amount
        if amount > 0:
            required_ids.add(event_id)
    return pico_total, errors, events_by_id, required_ids, pico_ids


def raw_reconciliation(pico_events, edu_rows):
    """Independent raw usage reconciliation: event IDs, individual amounts and Decimal totals (#1662).

    Missing rows, extra/duplicate rows, duplicate event IDs, unknown values and
    non-finite numbers all fail closed. Free sandbox events may have no Edu
    debit row (0-point contract); every other raw event must appear once.
    """
    if not isinstance(pico_events, list) or not isinstance(edu_rows, list):
        return {'ok': False, 'error': 'missing raw ledger rows', 'pico_total': None,
                'edu_total': None, 'pico_event_ids': [], 'edu_row_ids': []}
    pico_total, errors, events_by_id, required_ids, pico_ids = pico_usage(pico_events)
    edu_ids = []
    edu_seen = set()
    edu_total = Decimal(0)
    for row in edu_rows:
        if (not isinstance(row, dict) or not isinstance(row.get('pico_event_id'), str)
                or not row['pico_event_id'] or 'points' not in row):
            errors.append('invalid edu ledger row')
            continue
        event_id = row['pico_event_id']
        if event_id in edu_seen:
            errors.append(f'duplicate edu row {event_id}')
        edu_seen.add(event_id)
        edu_ids.append(event_id)
        event = events_by_id.get(event_id)
        if event is None:
            errors.append(f'foreign edu row {event_id}')
        if row['points'] is None:
            if event is not None and _is_free_sandbox_event(event):
                continue
            errors.append(f'unknown edu points {event_id}')
            continue
        amount = _raw_amount(row['points'])
        if amount is None:
            errors.append(f'invalid edu points {event_id}')
            continue
        if event is not None:
            expected = Decimal(0) if _is_free_sandbox_event(event) else _raw_amount(event['points'])
            if amount != expected:
                errors.append(f'amount mismatch {event_id}')
        edu_total += amount
    for event_id in sorted(required_ids):
        if event_id not in edu_seen:
            errors.append(f'missing edu row {event_id}')
    if len(set(pico_ids)) != len(pico_ids):
        errors.append('duplicate pico event ids')
    if len(edu_ids) != len(set(edu_ids)):
        errors.append('duplicate edu rows')
    if pico_total != edu_total:
        errors.append(f'total mismatch pico={pico_total} edu={edu_total}')
    return {
        'ok': not errors,
        'error': '; '.join(dict.fromkeys(errors)) or None,
        'pico_total': str(pico_total),
        'edu_total': str(edu_total),
        'pico_event_ids': pico_ids,
        'edu_row_ids': edu_ids,
    }


def _stopped_run_events(client, run_id):
    getter = getattr(client, 'run_events', None)
    if not callable(getter):
        return None, 'run events adapter missing'
    try:
        events = getter(run_id)
    except Exception as exc:  # noqa: BLE001 — retain safe failure type, never credentials
        return None, f'run events failed: {type(exc).__name__}'
    if not isinstance(events, list):
        return None, 'run events invalid'
    return events, None


def reconcile_e_batch(batch_dir, current_runs, out_artifacts_dir, e):
    def missing_runs(case_id, evidence, rows):
        expected = set(evidence.get('run_ids', []))
        if evidence.get('stopped_run_id'):
            expected.add(evidence['stopped_run_id'])
        return len(expected - {r['run_id'] for r in rows if r['case_id'] == case_id})

    runs = list(current_runs)
    errors = missing_runs('E8', e, runs)
    for folder in sorted(Path(batch_dir).glob('runs/E*/r*-*')):
        billing, evidence = folder / 'billing.json', folder / 'evidence.json'
        rows = json.loads(billing.read_text())['runs'] if billing.exists() else []
        if evidence.exists():
            errors += missing_runs(folder.parent.name, json.loads(evidence.read_text()), rows)
        runs.extend(rows)
    errors += len({f'E{i}' for i in range(1, 9)} - {r['case_id'] for r in runs})
    Path(out_artifacts_dir).mkdir(parents=True, exist_ok=True)
    with (Path(out_artifacts_dir) / 'reconciliation.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['case_id', 'run_id', 'status', 'pico_points', 'edu_points', 'match'])
        writer.writeheader()
        for r in sorted(runs, key=lambda r: (r['case_id'], r['run_id'])):
            if r.get('edu_points') == 'unchecked':
                errors += 1
                writer.writerow({key: r[key] for key in writer.fieldnames if key != 'match'}
                                | {'match': 'unchecked'})
                continue
            p, d = [_points(None if r.get('tokens_unknown') else r.get(f'{side}_points')) for side in ('pico', 'edu')]
            known = 'unknown' not in (p, d)
            overcharge = billing_violation({'run': r}, p, d)
            if overcharge: e['billing_overcharges'] = 1
            raw = raw_reconciliation(r.get('pico_events'), r.get('edu_rows'))
            r['raw_reconciliation'] = raw
            raw_ok = bool(
                isinstance(raw, dict) and raw.get('ok')
                and _raw_amount(raw.get('pico_total')) is not None
                and _raw_amount(raw.get('edu_total')) is not None
                and _raw_amount(raw.get('pico_total')) == _raw_amount(p)
                and _raw_amount(raw.get('edu_total')) == _raw_amount(d))
            match = known and Decimal(p) == Decimal(d) and not overcharge and raw_ok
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
            bills = collect_case_billing(
                case, statuses, statuses,
                pico_billing_fn=lambda rid, **kw: edu_ledger_client.pico_billing(rid, **kw),
                edu_ledger_fn=lambda rid: edu_ledger_client.edu_ledger(rid),
                raw_events_fn=lambda rid: (getattr(edu_ledger_client, 'raw_events', {}) or {}).get(rid),
                raw_rows_fn=lambda rid: (getattr(edu_ledger_client, 'raw_rows', {}) or {}).get(rid),
                errors=e.setdefault('billing_errors', []),
            )
            if e['billing_errors']: e['crashes'] = 1
            for row in bills['runs']:
                if billing_violation({'run': row}, row['pico_points'], row['edu_points']):
                    e['billing_overcharges'] = 1
                raw = row.get('raw_reconciliation')
                if not raw['ok'] or 'unknown' in (row['pico_points'], row['edu_points']):
                    e['reconciliation_error'] = max(e.get('reconciliation_error', 0), 1)
            if case['id'] == 'E5' and e.get('stopped_run_id'):
                from pico_deep_eval_special import stop_evidence_check

                events, error = _stopped_run_events(edu_ledger_client, e['stopped_run_id'])
                check = (stop_evidence_check(events, kind='cancel') if events is not None
                         else {'ok': False, 'after_count': None, 'error': error})
                e['model_calls_after_stop'] = check['after_count'] if check['ok'] else None
                e['stop_evidence_ok'] = check['ok']
                if not check['ok']:
                    e['stop_evidence_error'] = check['error']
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
