"""#1506 B1-2b: regular isolated-stack runs; hidden truth never enters uploads."""
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import httpx
import pico_deep_eval_edu as edu_driver
import pico_deep_eval_report as report_mod
import pico_deep_eval_special as special
import pico_deep_eval_stack as stack

ROOT, lte = stack.ROOT, stack.lte

def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec); sys.modules[name] = module
    spec.loader.exec_module(module); return module

cli = _module('deep_eval_cli', 'scripts/pico-deep-eval.py')
ruler = _module('deep_eval_ruler', 'scripts/pico-ruler.py')
generators = cli._generators

def load_legacy_plan(night, meta):
    plan = []
    selections = [('R', 3, 1, ruler.load_cases(''))]
    for group, suite, rounds in [('A', 'office', 2), ('A', 'look', 2),
                                  ('B', 'coding', 3), ('B', 'hard', 3), ('C', 'xlong', 2)]:
        ids = {'LT3', 'LT6', 'LT8', 'LV1', 'LC2', 'LC5', 'LH1', 'LH3', 'LX1', 'LX2', 'LX3'}
        selections.append((group, 5 if group == 'C' else 3, rounds,
                           [c for c in lte.load_cases(suite) if c['id'] in ids]))
    sources = {c['id']: c for _, _, _, cases in selections for c in cases}
    sources['LH2'] = next(c for c in lte.load_cases('hard') if c['id'] == 'LH2')
    selections.append(('N', 4, 10, [sources[c] for c in ('R04', 'R16', 'LH2')]))
    for group, day, rounds, cases in selections:
        if night is not None and night != day: continue
        for case in cases:
            cid = case['id']; source = f"testdata/{'pico-ruler' if cid.startswith('R') else 'longtask-eval'}/{cid}.json"
            plan.append({**case, 'source': source, 'source_id': cid, 'group': group, 'night': day,
                'id': f'N_{cid}' if group == 'N' else cid, 'rounds': rounds,
                'concurrency': meta['n_group_concurrency'] if group == 'N' else 1,
                'state_mutating': False, 'estimated_minutes': case['timeout_s'] / 60})
    return plan

def _supported(case):
    if special.supported(case) or edu_driver.supported(case): return
    if (case['group'] not in {'R', 'A', 'B', 'C', 'N', 'F'} or case['state_mutating']
            or case['id'].startswith(('CAP', 'DF', 'DR', 'E'))):
        raise ValueError(f"{case['id']}: B1-2b unsupported case; later driver required")

def _name(name):
    path = Path(name.replace('\\', '/'))
    if path.is_absolute() or '..' in path.parts or not path.parts:
        raise ValueError(f'unsafe path: {name}')
    if any(p.lower() == 'truth.json' for p in path.parts):
        raise ValueError(f'truth.json upload forbidden: {name}')
    return path

def _source(root, name):
    path = root / _name(name); resolved = path.resolve()
    _name(str(resolved.relative_to(root.resolve())))
    return path

def _upload(client, conv, name, data):
    _name(name)
    def inspect(raw):
        if zipfile.is_zipfile(io.BytesIO(raw)):
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                for info in archive.infolist():
                    _name(info.filename); inspect(archive.read(info))
    inspect(data); return client.upload(conv, name, data)

def _json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

def _snapshot(client, conv, out, n, ops=None):
    workspace = client.workspace(conv)
    turn = out / f'artifacts/turns/R{n:02}'; turn.mkdir(parents=True, exist_ok=True)
    paths = {}
    for file in workspace['files']:
        rel = _name(file['path']); rel = rel.relative_to('outputs') if rel.parts[0] == 'outputs' else rel
        paths.setdefault(file['delivery_sha256'], []).append(rel)
    restored = set()
    def save(raw):
        for name in paths.get(hashlib.sha256(raw).hexdigest(), []):
            restored.add(name); target = turn / name
            target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(raw)
    for old in (out / 'artifacts').rglob('*'):
        if old.is_file() and old.relative_to(out / 'artifacts').parts[0] != 'turns':
            save(old.read_bytes())
    for art in client.monitor.artifacts(conv):
        if art.get('kind') not in lte.NOT_DELIVERED_KINDS | {'plan'}: save(client.monitor.download(art['id']))
    if ops: special.capture_missing(ops, client, conv, paths, restored, save)
    if restored != {p for group in paths.values() for p in group}:
        raise ValueError('workspace outputs missing from delivered artifacts')
    for old in (out / 'artifacts').glob('*'):
        if old.name != 'turns':
            if old.is_dir(): shutil.rmtree(old)
            else: old.unlink()
    shutil.copytree(turn, out / 'artifacts', dirs_exist_ok=True)
    return workspace['files']


def _stack_command(client, rid, action, source):
    raw = subprocess.check_output([
        'docker', 'exec', f'ruler-{client.stack}-api', 'python', '-c', source, action, rid,
    ], text=True, timeout=stack._remaining(client.checker_deadline, 30))
    return raw


def _post_state_debits(client, rid):
    from pico_deep_eval_adapters import container_source, post_test_debits

    source = container_source(post_test_debits) + "\nasyncio.run(post_test_debits(sys.argv[2]))"
    _stack_command(client, rid, 'isolated_settle', source)


def _stack_probe(client, rid, action):
    from pico_deep_eval_adapters import container_source, pico_data

    source = (container_source(pico_data)
              + "\nrequest = {'action': sys.argv[1], 'run_id': sys.argv[2]}\n"
              "print(json.dumps(asyncio.run(pico_data(request, 'deep-eval'))))")
    return json.loads(_stack_command(client, rid, action, source))


def _collect_state_bill(rid, bill, client, record, errors):
    if 'edu_rows' not in bill and not special.plain_failure(record):
        bill['ledger_mode'] = 'isolated'
        try:
            bill['edu_rows'] = _stack_probe(client, rid, 'isolated_debits')['rows']
        except Exception as exc:  # noqa: BLE001 — retain the probe failure, never substitute usage
            bill['edu_points'] = 'unknown'
            errors.append(f'{rid}:isolated:{type(exc).__name__}')
    if 'pico_events' not in bill:
        try:
            bill['pico_events'] = _stack_probe(client, rid, 'usage_events')['events']
        except Exception as exc:  # noqa: BLE001 — evidence failures must not abort dispatch
            bill['pico_points'] = 'unknown'
            errors.append(f'{rid}:pico:{type(exc).__name__}')


def _execute(case, round_no, batch, factory, meta, clock, stop, seed, *,
             mem_reader=cli.read_mem_available_mb, min_mem_mb=8192, ops=None, wait_fn=None,
             edu_config=None, browser_runner=None, edu_ledger_client=None, residual_checker=None):
    if edu_driver.supported(case):
        return edu_driver.execute_edu_case(case, round_no, batch, meta, clock, stop, seed,
            edu_config=edu_config, browser_runner=browser_runner,
            edu_ledger_client=edu_ledger_client, residual_checker=residual_checker,
            mem_reader=mem_reader, min_mem_mb=min_mem_mb)
    uid = uuid.uuid4().hex; out = batch / 'runs' / case['id'] / f'r{round_no}-{uid}'
    out.mkdir(parents=True); started = clock()
    e = {'status': 'pending', 'run_ids': [], 'error_message': '', 'login_attempted': False,
         'sandbox_session_ids': [], 'started_at': started.isoformat(), 'completed_turns': 0}
    _json(out / 'meta.json', {**factory.snapshot, 'case': case, 'round': round_no, 'uid': uid, 'seed': seed})
    for name, value in [('observations', {}), ('billing', {}), ('grade', {'ok': False}), ('evidence', e)]:
        _json(out / f'{name}.json', value)
    ops = (ops or special.StackOps(factory.snapshot)) if special.supported(case) else None
    client = factory(case, uid); conv = f'deep-{uid}'; grade = {'ok': False}; bills = {}; browser_files = {}
    if case.get('source'):
        prefix = 'ruler' if case['source_id'].startswith('R') else 'longtask'
        conv = f"{prefix}-{case['source_id'].lower()}-{uid}"
    _, _, end = cli._night_bounds(started, meta)
    deadline = time.monotonic() + (end - started).total_seconds()
    client.checker_deadline = deadline
    release = threading.Timer(max(0, deadline + 300 - time.monotonic()), client.monitor.client.close)
    release.daemon = True
    release.start()
    class Capture:
        def __getattr__(self, key): return getattr(client, key)
        def upload(self, conv, name, data): return _upload(client, conv, name, data)
        def artifacts(self, conv):
            for art in client.artifacts(conv): seen_artifacts[art['id']] = art
            return list(seen_artifacts.values())
        def chat(self, conv, text, **kw):
            if stop.is_set() or clock() >= end: raise TimeoutError('night execution deadline')
            if case.get('allowed_domains'):
                text += '\n仅允许以下域名，导航、跳转、引用均受此限制，禁止登录：' + ', '.join(case['allowed_domains'])
            with special.restarting(case, client, conv, e, out, stop, ops, deadline) as follow:
                chat_started = time.monotonic()
                try: answer = client.chat(conv, text, **kw)
                except (httpx.TransportError, httpx.HTTPStatusError):
                    if follow is None or not e.get('restart_performed'): raise
                    answer = follow()
                    answer = (answer[0], time.monotonic() - chat_started)
            if ops: e['elapsed_seconds'] = answer[1]
            collect(answer[0])
            return answer
        def follow(self, conv, timeout_s):
            elapsed = client.follow(conv, timeout_s); collect(''); return elapsed
    def collect(reply):
        status = stack._observe(client.monitor, conv, e, out)
        e.setdefault('artifact_turns', []).append(_snapshot(client, conv, out, len(replies) + 1, ops))
        replies.append(reply); e['completed_turns'] += int(status == 'succeeded')
    def monitor_memory():
        try:
            while not watch_done.wait(.1):
                available = mem_reader()
                if available < min_mem_mb:
                    e['error_message'] += f'; MemAvailable {available} MB < {min_mem_mb} MB'; stop.set()
                if stop.is_set(): client.client.close(); cleanup(True); return
        except Exception as exc:  # noqa: BLE001 — watchdog failure cancels the batch and is retained
            e['crashes'] = 1; e['error_message'] += f'; memory watchdog: {exc}'; stop.set(); client.client.close()
    replies, seen_artifacts, watch_done = [], {}, threading.Event(); capture = Capture()
    debit_errors = {}
    watch = threading.Thread(target=monitor_memory, daemon=True)
    try:
        guard = nullcontext(lambda cancel: client.client.close()) if case['id'] == 'FB_CONC' else stack.execution_guard(client, conv, e, deadline, stop)
        with special.session(case, client, e, out, stop, ops), guard as cleanup:
            watch.start()
            if case.get('source'):
                original = {**case, 'id': case['source_id']}
                root = ROOT / case['source']; root = root.parent
                for turn in case['turns']:
                    for att in turn.get('attachments', []):
                        for key in ('file', 'zip_dir'):
                            if key in att:
                                source = _source(root, att[key])
                                if source.is_dir():
                                    for path in source.rglob('*'): _source(root, str(path.relative_to(root)))
                if case['source_id'].startswith('R'):
                    result = ruler.run_case(capture, original, uid, factory.snapshot)
                    grade = result.__dict__; e['fake_deliveries'] = len(result.fake_delivery)
                else:
                    result = lte.run_case(capture, original, uid, 'pico-workspace:v1', 'runsc')
                    grade = result.__dict__; e['fake_deliveries'] = int(result.fake_green)
                status = stack._observe(client.monitor, conv, e, out)
                records = json.loads((out / 'observations.json').read_text())
                if (result.fail_reason == 'wall_clock' or status not in stack._TERMINAL
                        or any(r['run']['status'] not in stack._TERMINAL for r in records.values())): cleanup(True)
            elif case['id'] == 'FB_CONC':
                browser_files = special.browser_capacity(case, factory, uid, out, e, bills, ops, stop, deadline)
            else:
                truth = generators.generate_for_case(case['id'], out / 'inputs', seed=seed) if case.get('generator') else None
                for turn in special.turns(case):
                    if e['status'] not in {'pending', 'succeeded'}: break
                    for name in turn.get('attachments', []):
                        path = _source(out / 'inputs', name); capture.upload(conv, name, path.read_bytes())
                    capture.chat(conv, turn['prompt'])
                    if case['id'] == 'XL_TTL' and len(replies) == 1 and e['status'] == 'succeeded':
                        idle = special.ttl_idle(case, out, clock, stop, deadline, wait_fn)
                if case['id'] == 'XL_TTL' and len(replies) == 2:
                    browser_files = special.ttl_capture(case, client, out, ops, idle)
                if not special.supported(case): grade = client.grade(case, out / 'artifacts', truth, e, deadline)
            if ops:
                records = json.loads((out / 'observations.json').read_text())
                for rid, record in records.items():
                    if special.requires_state_raw(case, record) and not special.plain_failure(record):
                        try:
                            _post_state_debits(client, rid)
                        except Exception as exc:  # noqa: BLE001 — retain the failed debit, still read usage
                            debit_errors[rid] = type(exc).__name__
    except Exception as exc:  # noqa: BLE001 — preserve failed run evidence, never a fake pass
        e['crashes'] = 1; e['error_message'] += f'; {type(exc).__name__}: {exc}'
        grade = {'ok': False, 'error': e['error_message']}
    finally:
        watch_done.set()
        if watch.ident is not None: watch.join()
        try:
            stack._observe(client.monitor, conv, e, out)
            records = json.loads((out / 'observations.json').read_text())
            if special.supported(case) and case['id'] != 'FB_CONC': _snapshot(client, conv, out, max(1, len(replies)), ops)
            for name, data in browser_files.items():
                (out / 'artifacts').mkdir(exist_ok=True); (out / 'artifacts' / name).write_bytes(data)
            for rid, record in records.items():
                if case['id'] != 'FB_CONC': bills[rid] = client.billing(rid, status=record['run']['status'])
                bill = bills.get(rid)
                if special.requires_state_raw(case, record):
                    if rid in debit_errors:
                        bill.update(ledger_mode='isolated', edu_rows=None, edu_points='unknown')
                        e.setdefault('billing_errors', []).append(f'{rid}:isolated:{debit_errors[rid]}')
                    _collect_state_bill(rid, bill, client, record,
                                        e.setdefault('billing_errors', []))
                elif isinstance(bill, dict) and edu_driver.billing_violation(
                        record, bill.get('points'), bill.get('points')):
                    e['billing_overcharges'] = 1
            if special.supported(case):
                special.finish(case, out, e, bills)
                grade = client.grade(case, out / 'artifacts', None, e, deadline)
        except Exception as exc:  # noqa: BLE001 — accounting/observation failures remain failed evidence
            stop.set(); e['crashes'] = 1; e['error_message'] += f'; evidence: {type(exc).__name__}: {exc}'
        finally:
            e['ended_at'] = clock().isoformat(); e['window_overlap'] = cli.is_window_overlap(clock(), meta)
            grade['ok'] = bool(grade['ok'] and special.accepts(case, e['status']) and not e.get('crashes')
                               and not e.get('compaction_failed') and not e.get('window_overlap')
                               and not e.get('billing_overcharges')
                               and not e.get('reconciliation_error')
                               and not e.get('stop_evidence_failed'))
            for name, value in [('evidence', e), ('billing', bills), ('grade', grade)]: _json(out / f'{name}.json', value)
            client.monitor.client.close()
            release.cancel(); release.join()
    return {'ok': grade['ok'], 'out': str(out)}

def run_plan(plan, meta, archive_root, *, stack_name=None, idx=0, model='pico-deep',
             seed=20261203, factory=None, clock=None, gate=None, ops=None,
             mem_reader=cli.read_mem_available_mb, min_mem_mb=8192, wait_fn=None,
             edu_config=None, browser_runner=None, edu_ledger_client=None, residual_checker=None,
             gate_poll_s=30, gate_max_wait_s=900):
    if gate_poll_s <= 0:
        raise ValueError('gate_poll_s must be > 0')
    if gate_max_wait_s < 0:
        raise ValueError('gate_max_wait_s must be >= 0')
    for case in plan: _supported(case)
    if any(edu_driver.supported(c) for c in plan):
        try: edu_driver.validate_edu_config(edu_config)
        except ValueError as exc:
            raise ValueError(f"{','.join(c['id'] for c in plan if edu_driver.supported(c))}: {exc}") from exc
    clock = clock or (lambda: datetime.now(cli.BJ))
    gate = gate or (lambda now, minutes, meta: cli.check_dispatch_gates(
        now, minutes, meta, clock=clock, mem_reader=mem_reader, min_mem_mb=min_mem_mb))
    factory = factory or (None if all(edu_driver.supported(c) for c in plan) else stack.stack_factory(stack_name, idx, model))
    batch = Path(archive_root) / f"{clock():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
    batch.mkdir(parents=True)
    _json(batch / 'meta.json', {**(factory.snapshot if factory is not None else {}), 'started_at': clock().isoformat(), 'plan': plan, 'seed': seed})
    stop, lock, results = threading.Event(), threading.Lock(), []
    class RunCancel(threading.Event):
        """Cancellation wakes dispatch waits; stopping dispatch lets runs finish."""
        def set(self):
            super().set()
            stop.set()
    cancel = RunCancel()
    def job(case, n):
        with lock:
            if stop.is_set() or cancel.is_set(): return
        ok, reason = cli.wait_for_dispatch_gate(
            case['estimated_minutes'], meta, gate=gate, clock=clock,
            poll_interval_s=gate_poll_s, max_wait_s=gate_max_wait_s,
            sleep_fn=wait_fn or stop.wait, cancel=stop,
            on_wait=lambda attempt, elapsed, reason: print(
                f"case={case['id']} run={n} gate=wait attempt={attempt} "
                f"elapsed_s={elapsed:g}: {reason}", flush=True))
        with lock:
            if not ok:
                if not (batch / 'dispatch.json').exists():
                    _json(batch / 'dispatch.json',
                          {'stopped_at': clock().isoformat(), 'reason': reason})
                stop.set(); return
            if stop.is_set() or cancel.is_set(): return
            print(f"case={case['id']} run={n} gate=allow: {reason}", flush=True)
        result = _execute(case, n, batch, factory, meta, clock, cancel, seed,
                          mem_reader=mem_reader, min_mem_mb=min_mem_mb, ops=ops, wait_fn=wait_fn,
                          edu_config=edu_config, browser_runner=browser_runner,
                          edu_ledger_client=edu_ledger_client, residual_checker=residual_checker)
        with lock:
            overlap = cli.is_window_overlap(clock(), meta)
            path = Path(result['out']) / 'evidence.json'
            evidence = json.loads(path.read_text()); evidence['window_overlap'] = overlap
            _json(path, evidence)
            if overlap: result['ok'] = False; cancel.set()
            if overlap or not cli.can_dispatch(clock(), 0, meta)[0]: stop.set()
            results.append(result)
    for case in plan:
        if stop.is_set() or cancel.is_set(): break
        with ThreadPoolExecutor(max_workers=2 if case['group'] == 'N' and not case['state_mutating'] else 1) as pool:
            list(pool.map(lambda n, case=case: job(case, n), range(1, case['rounds'] + 1)))
    report_mod.write_report(batch)
    return {'archive': str(batch), 'ok': bool(results) and len(results) == sum(c['rounds'] for c in plan)
            and all(r['ok'] for r in results)}
