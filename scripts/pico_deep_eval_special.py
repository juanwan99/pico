"""B1-3: isolated configuration, faults and restart evidence; no business-code changes."""
import importlib.util
import json
import math
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from time import monotonic
from urllib.parse import urlparse

import httpx
import pico_deep_eval_stack as stack

spec = importlib.util.spec_from_file_location('deep_fault', stack.ROOT / 'scripts/pico-fault-upstream.py')
fault = importlib.util.module_from_spec(spec); spec.loader.exec_module(fault)
def supported(case):
    return case['id'] in {'XL_TTL', 'FB_CONC', 'CAP1', 'CAP2', 'CAP3', 'CAP4', 'DR1', 'DR2', 'DR3'} or case['id'] in {
        f'DF{i}_{end}' for i in range(1, 4) for end in ('RECOVER', 'EXHAUST')}
def accepts(case, status):
    return status in {'pass': {'succeeded'}, 'pause_or_fail_clean': {'paused', 'failed'},
        'fail_clean': {'failed'}, 'pass_or_fail_clean': {'succeeded', 'failed'}}[
            case.get('expected_outcome', 'pass')]
def turns(case):
    if case['id'] == 'CAP2':
        return json.loads((stack.ROOT / 'testdata/pico-ruler/R04.json').read_text())['turns']
    return case['turns']

_READ_FILE = stack._WORKSPACE_KEY + '''import httpx
from pathlib import Path
from pico_orchestrator.artifact_types import zip_with_utf8_flag
r = httpx.get(f"{runner_url()}/v1/ws/{key.path()}/file", params={"path": sys.argv[3]},
    headers={"x-pico-runner-token": runner_token()}, timeout=5, trust_env=False)
r.raise_for_status()
sys.stdout.buffer.write(zip_with_utf8_flag(r.content) if Path(sys.argv[3]).suffix.lower()
                       == ".zip" else r.content)
'''
_LIST_OUTPUTS = stack._WORKSPACE_KEY + '''import json, httpx
r = httpx.get(f"{runner_url()}/v1/ws/{key.path()}/outputs",
    headers={"x-pico-runner-token": runner_token()}, timeout=5, trust_env=False)
r.raise_for_status()
print(json.dumps(r.json()))
'''
_SANDBOX_HTTP = '''import json, os, sys, httpx
r = httpx.request(sys.argv[3], "http://127.0.0.1:" + os.environ["PICO_SANDBOX_PORT"] +
    "/v1/internal/sessions/" + sys.argv[2] + sys.argv[4],
    params={"school_id": "deep-eval", "membership_id": sys.argv[1]},
    headers={"x-pico-sandbox-token": os.environ["PICO_SANDBOX_TOKEN"]},
    json=json.loads(sys.argv[5]) if sys.argv[4] == "/focus" else None,
    timeout=5, trust_env=False)
if (sys.argv[4] in {"", "/destroy"} and r.status_code == 404 and
        r.json().get("detail", {}).get("code") == "sandbox.session_not_found"):
    sys.stdout.buffer.write(b"null")
else:
    r.raise_for_status()
    sys.stdout.buffer.write(r.content)
'''
class StackOps:
    def __init__(self, snapshot):
        name = snapshot['stack']
        if not re.fullmatch(r'[a-z0-9-]{1,20}', name) or snapshot['base'] not in {
                f'http://127.0.0.1:{p}' for p in (18800, 18810, 18820)}:
            raise ValueError('isolated ruler stack required')
        self.api, self.base = f'ruler-{name}-api', snapshot['base']
    def _docker(self, method, path, **kw):
        with httpx.Client(transport=httpx.HTTPTransport(uds='/var/run/docker.sock'),
                          base_url='http://docker', timeout=30, trust_env=False) as client:
            r = client.request(method, path, **kw); r.raise_for_status()
            return r.json() if r.content else None
    def _inspect(self, target='pico-api'):
        if target not in {'pico-api', 'sandbox-worker'}: raise ValueError(target)
        return self._docker('GET', f'/containers/{self._target(target)[0]}/json')
    def _replace(self, original, target='pico-api'):
        if target not in {'pico-api', 'sandbox-worker'}: raise ValueError(target)
        container, _ = self._target(target)
        self._docker('DELETE', f'/containers/{container}', params={'force': True})
        self._docker('POST', '/containers/create', params={'name': container}, json={
            **original['Config'], 'HostConfig': original['HostConfig']})
        self._docker('POST', f'/containers/{container}/start')
    def sandbox_ttl_seconds(self):
        env = dict(s.split('=', 1) for s in self._inspect('sandbox-worker')['Config']['Env'])
        return int(env.get('PICO_SANDBOX_TTL_S') or 1800)
    def _sandbox(self, uid, sid, method, suffix='', body=None):
        return subprocess.check_output(['docker', 'exec', self._target('sandbox-worker')[0],
            'python', '-c', _SANDBOX_HTTP, uid, sid, method, suffix,
            *([json.dumps(body)] if body is not None else [])], timeout=10)
    def sandbox_get(self, uid, sid): return json.loads(self._sandbox(uid, sid, 'GET'))
    def sandbox_png(self, uid, sid): return self._sandbox(uid, sid, 'GET', '/png')
    def sandbox_destroy(self, uid, sid): self._sandbox(uid, sid, 'POST', '/destroy')
    def sandbox_focus(self, uid, sid, window):
        return json.loads(self._sandbox(uid, sid, 'POST', '/focus',
            {'school_id': 'deep-eval', 'membership_id': uid, 'window_id': window}))
    def _target(self, target):
        targets = {'pico-api': ('api', 0), 'sandbox-worker': ('sb', 1), 'pi-runner': ('runner', 2)}
        if target not in targets: raise ValueError(f'unsupported restart target: {target}')
        suffix, offset = targets[target]
        return self.api.removesuffix('api') + suffix, f'http://127.0.0.1:{urlparse(self.base).port + offset}'
    def restart(self, target):
        container, _ = self._target(target)
        self._docker('POST', f'/containers/{container}/restart', params={'t': 10})
    def list_outputs(self, client, conv):
        return json.loads(subprocess.check_output(['docker', 'exec', *stack.API_PYTHON_ENV, self.api, 'python', '-c',
            _LIST_OUTPUTS, client.uid, conv], text=True, timeout=stack._remaining(client.release_by)))
    def health(self, target='pico-api'):
        _, base = self._target(target)
        deadline = monotonic() + 60
        while True:
            try:
                r = httpx.get(base + '/health', timeout=5, trust_env=False)
                r.raise_for_status()
                if r.status_code != 200: raise RuntimeError('isolated API health must be 200')
                return
            except (httpx.TransportError, httpx.HTTPStatusError, RuntimeError):
                if monotonic() >= deadline: raise
                threading.Event().wait(.1)
    def read_file(self, client, conv, name):
        return subprocess.check_output(['docker', 'exec', *stack.API_PYTHON_ENV, self.api, 'python', '-c',
            _READ_FILE, client.uid, conv, name], timeout=stack._remaining(client.release_by))

def capture_missing(ops, client, conv, paths, restored, save):
    for names in paths.values():
        for name in names:
            if name not in restored: save(ops.read_file(client, conv, 'outputs/' + str(name)))

@contextmanager
def session(case, client, e, out, stop, ops):
    if case['id'] == 'XL_TTL':
        yield; return
    if case['id'] == 'FB_CONC':
        original = ops._inspect('sandbox-worker'); changed = json.loads(json.dumps(original))
        changed['Config']['Env'] = [s for s in original['Config']['Env'] if not s.startswith('PICO_SANDBOX_MAX_SESSIONS=')] + [f"PICO_SANDBOX_MAX_SESSIONS={case['max_sessions']}"]
        try:
            ops._replace(changed, 'sandbox-worker'); ops.health('sandbox-worker'); yield
        finally:
            try: ops._replace(original, 'sandbox-worker'); ops.health('sandbox-worker')
            except Exception:
                stop.set(); raise
        return
    if not supported(case) or case.get('restart_target'):
        yield; return
    original = ops._inspect(); server = thread = None
    config = case.get('fault_config'); uid = client.uid
    state, log = out / 'fault.json', out / 'fault.jsonl'
    env = dict(case.get('cap_env', {}))
    try:
        if config:
            state.write_text(json.dumps({**config, 'reset_token': f"{case['id']}-{uid}"}))
            log.touch(exist_ok=False)
            server = fault.make_server('127.0.0.1', 0, 'http://127.0.0.1:3000', state, log)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            env['DEEPSEEK_BASE_URL'] = f'http://127.0.0.1:{server.server_address[1]}/127.0.0.1:3000/v1'
        changed = json.loads(json.dumps(original))
        changed['Config']['Env'] = [s for s in original['Config']['Env'] if s.split('=', 1)[0] not in env] + [f'{k}={v}' for k, v in env.items()]
        ops._replace(changed); ops.health()
        yield
    finally:
        try:
            if config: state.write_text(json.dumps({'mode': 'off', 'reset_token': f'off-{uid}'}))
        finally:
            try:
                ops._replace(original); ops.health()
            except Exception:
                stop.set(); raise
            finally:
                if server:
                    server.shutdown(); server.server_close(); thread.join()
                if config:
                    e['fault_mode'] = config['mode']
                    e['fault_injected_count'] = sum(json.loads(line)['action'] == f"inject_{config['mode']}" for line in log.read_text().splitlines())

def finish(case, out, e, bills):
    events = [ev for r in json.loads((out / 'observations.json').read_text()).values() for ev in r['events']]
    run_spend_milli = 0
    pause_kinds = set()
    for i, ev in enumerate(events):
        kind, p = ev.get('type', ev.get('kind')), ev.get('payload', {})
        if kind == 'run.stop_evidence' and p.get('kind') in {'cancel', 'spend', 'wall'}:
            pause_kinds.add(p['kind'])
        if kind == 'run.cancel_requested':
            pause_kinds.add('cancel')
        if kind == 'run.status':
            if p.get('code') == 'wall.stop':
                pause_kinds.add('wall')
            if p.get('code') == 'spend.stop':
                pause_kinds.add('spend')
            if p.get('status') in {'cancelled', 'canceled'}:
                pause_kinds.add('cancel')
        if case['id'] == 'CAP1' and kind == 'run.status' and p.get('code') == 'wall.stop':
            e.update(status='paused', stop_reason='wall.stop', error_code='wall.stop')
        if case['id'] == 'CAP2':
            if kind == 'run.status' and p.get('code') == 'spend.stop':
                e.update(status='paused', stop_reason='spend_cap', error_code='spend.stop')
            if kind == 'run.spend':
                run_spend_milli = p['millipoints']
    checks = {}
    for check_kind in ('cancel', 'spend', 'wall'):
        if check_kind in pause_kinds or (case['id'] == 'CAP2' and check_kind == 'spend'):
            checks[check_kind] = stop_evidence_check(events, kind=check_kind)
    spend_check = checks.get('spend')
    if spend_check is not None:
        e['model_calls_after_spend_stop'] = (
            spend_check['after_count'] if spend_check['ok'] else None
        )
    wall_check = checks.get('wall')
    if wall_check is not None:
        e['model_calls_after_wall_stop'] = (
            wall_check['after_count'] if wall_check['ok'] else None
        )
    required = {k: v for k, v in checks.items() if k in pause_kinds}
    if required:
        ok = all(check['ok'] for check in required.values())
        after_count = (sum(check['after_count'] for check in required.values())
                       if ok else None)
        e['model_calls_after_stop'] = after_count
        e['stop_evidence_ok'] = ok
        if not ok:
            e['stop_evidence_error'] = '; '.join(
                check['error'] for check in required.values()
                if not check['ok'] and check.get('error'))
        e['stop_evidence_failed'] = bool(not ok or after_count != 0)
    elif spend_check is not None:
        e['stop_evidence_ok'] = spend_check['ok']
        if not spend_check['ok']:
            e['stop_evidence_error'] = spend_check['error']
    raw_by_run = {}
    from pico_deep_eval_edu import raw_billing_reconciliation
    for rid, bill in bills.items():
        if not isinstance(bill, dict):
            continue
        raw = raw_billing_reconciliation(bill)
        bill['raw_reconciliation'] = raw
        raw_by_run[rid] = raw
        if not raw.get('ok'):
            e['reconciliation_error'] = max(e.get('reconciliation_error', 0), 1)
    if case['id'] == 'CAP2':
        ledger_total = Decimal(0)
        for rid, bill in bills.items():
            raw = raw_by_run.get(rid)
            if isinstance(raw, dict) and raw.get('ok'):
                ledger_total += Decimal(raw['pico_total']) * 1000
            elif isinstance(bill, dict) and bill.get('points') is not None:
                ledger_total += Decimal(str(bill['points'])) * 1000
        ledger_milli = float(ledger_total)
        e['billed_millipoints'] = max(run_spend_milli, ledger_milli)
    if case['id'] == 'CAP3':
        e['auto_continue_count'] = sum(ev.get('type', ev.get('kind')) == 'run.resume' and
            ev.get('payload', {}).get('reason') != 'api.restart' for ev in events)
    if case['id'] == 'CAP4': e['auto_resume_count'] = _resume_count(events)
    if case['id'].endswith('RECOVER'):
        e['recovered'] = e.get('fault_injected_count', 0) >= 2 and e['status'] == 'succeeded'

def _resume_count(events):
    return sum(ev.get('type', ev.get('kind')) == 'run.resume' and
               ev.get('payload', {}).get('reason') == 'api.restart' for ev in events)


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _event_kind(event):
    return event.get('type', event.get('kind'))


def _event_time(event):
    payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
    for key in ('at', 'resumed_at', 'resume_at', 'time'):
        value = payload.get(key)
        if _finite(value):
            return float(value)
    created = event.get('created_at')
    if _finite(created):
        return float(created)
    if isinstance(created, str) and created.strip():
        try:
            parsed = datetime.fromisoformat(created)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return None


_RESUME_KINDS = frozenset({'run.resume', 'run.resumed', 'run.continue', 'run.continued'})


def _resume_time(events, start, end):
    for event in events[start:end]:
        if not isinstance(event, dict):
            continue
        kind, payload = _event_kind(event), event.get('payload')
        payload = payload if isinstance(payload, dict) else {}
        if kind in _RESUME_KINDS or (
                kind == 'run.status' and payload.get('status') in {'running', 'queued', 'preparing'}
                and payload.get('code') not in {'wall.stop', 'spend.stop'}):
            value = _event_time(event)
            if _finite(value):
                return value
    return None


def _request_key(request):
    return json.dumps(request, sort_keys=True, ensure_ascii=False, default=str)


def _new_requests(previous, requests):
    """Requests added in this snapshot (multiset difference from prior snapshots)."""
    seen = dict(previous)
    current = {}
    out = []
    for request in requests:
        key = _request_key(request)
        count = current.get(key, 0)
        current[key] = count + 1
        seen[key] = max(seen.get(key, 0), count + 1)
        if count < previous.get(key, 0):
            continue
        out.append(request)
    return out, seen


def stop_evidence_check(events, *, kind=None):
    """Independent stop boundary + upstream request ledger check (#1662).

    User cancel uses the server's run.cancel_requested.at as the boundary,
    never the moment the runtime noticed the flag; spend/wall pauses use the
    runtime stop_evidence.at recorded before abort. Every relay attempt in
    stop_evidence.requests counts, including 429/504 failures and requests
    cancelled before the first chunk. Every pause segment is checked against
    its own boundary and recovery boundary, so an earlier violation cannot be
    hidden by a later clean segment.
    """
    events = events if isinstance(events, list) else []
    evidence = [(i, ev) for i, ev in enumerate(events)
                if isinstance(ev, dict) and _event_kind(ev) == 'run.stop_evidence'
                and isinstance(ev.get('payload'), dict)]
    if kind is None:
        cancels = [ev for _, ev in evidence if ev['payload'].get('kind') == 'cancel']
        if cancels or any(_event_kind(ev) == 'run.cancel_requested' for ev in events):
            kind = 'cancel'
        else:
            kinds = [ev['payload'].get('kind') for _, ev in evidence]
            kind = next((k for k in ('spend', 'wall') if k in kinds), None)
    if kind not in {'cancel', 'spend', 'wall'}:
        return {'ok': False, 'kind': kind, 'stop_at': None, 'after_count': None,
                'requests_total': None, 'error': 'missing stop evidence'}
    matching = [(i, ev) for i, ev in evidence if ev['payload'].get('kind') == kind]
    if not matching:
        return {'ok': False, 'kind': kind, 'stop_at': None, 'after_count': None,
                'requests_total': None, 'error': f'missing {kind} stop evidence'}

    cancel_stamps = []
    for i, ev in enumerate(events):
        if (isinstance(ev, dict) and _event_kind(ev) == 'run.cancel_requested'
                and isinstance(ev.get('payload'), dict)
                and _finite(ev['payload'].get('at'))):
            cancel_stamps.append((i, float(ev['payload']['at'])))
    if kind == 'cancel' and not cancel_stamps:
        return {'ok': False, 'kind': kind, 'stop_at': None, 'after_count': None,
                'requests_total': None, 'error': 'missing cancel_requested server time'}

    segments = []
    previous_index = -1
    for position, (index, ev) in enumerate(matching):
        payload = ev['payload']
        if kind == 'cancel':
            if len(matching) == 1:
                stop_at = min(stamp for _, stamp in cancel_stamps)
            else:
                in_segment = [stamp for i, stamp in cancel_stamps if previous_index < i <= index]
                if not in_segment:
                    in_segment = [stamp for _, stamp in cancel_stamps[:position + 1]]
                if not in_segment:
                    return {'ok': False, 'kind': kind, 'stop_at': None, 'after_count': None,
                            'requests_total': None, 'error': 'missing cancel_requested server time'}
                stop_at = min(in_segment)
        else:
            stop_at = payload.get('at')
            if not _finite(stop_at):
                return {'ok': False, 'kind': kind, 'stop_at': None, 'after_count': None,
                        'requests_total': None, 'error': 'invalid stop time'}
            stop_at = float(stop_at)
        resume_at = payload.get('resumed_at', payload.get('resume_at'))
        if not _finite(resume_at):
            next_index = matching[position + 1][0] if position + 1 < len(matching) else len(events)
            resume_at = _resume_time(events, index + 1, next_index)
        else:
            resume_at = float(resume_at)
        requests = payload.get('requests')
        if not isinstance(requests, list):
            return {'ok': False, 'kind': kind, 'stop_at': stop_at, 'after_count': None,
                    'requests_total': None, 'error': 'missing request ledger'}
        for request in requests:
            if not isinstance(request, dict) or not _finite(request.get('at')):
                return {'ok': False, 'kind': kind, 'stop_at': stop_at, 'after_count': None,
                        'requests_total': None, 'error': 'invalid request ledger row'}
        segments.append({'index': index, 'stop_at': stop_at, 'resume_at': resume_at,
                         'requests': requests, 'after_count': 0})
        previous_index = index

    seen = {}
    assigned = []
    for position, segment in enumerate(segments):
        fresh, seen = _new_requests(seen, segment['requests'])
        assigned.append((position, fresh))
    all_requests = {}
    for segment in segments:
        for request in segment['requests']:
            all_requests.setdefault(_request_key(request), request)
    for position, requests in assigned:
        segment = segments[position]
        for request in requests:
            at = float(request['at'])
            after = at > segment['stop_at']
            if after and (segment['resume_at'] is None or at < segment['resume_at']):
                segment['after_count'] += 1
            elif at <= segment['stop_at']:
                # A later cumulative snapshot may expose a request that started
                # during an earlier paused segment (before its recovery boundary).
                for earlier in segments[:position]:
                    if (earlier['stop_at'] < at
                        and earlier['resume_at'] is not None
                        and at < earlier['resume_at']):
                        earlier['after_count'] += 1
                        break
    # Requests present in an earlier snapshot but only caught by explicit
    # recovery windows are already counted in that earlier segment above.
    stop_at = segments[0]['stop_at']
    return {
        'ok': True,
        'kind': kind,
        'stop_at': stop_at,
        'after_count': sum(segment['after_count'] for segment in segments),
        'requests_total': len(all_requests),
        'segments': [{'stop_at': segment['stop_at'], 'resume_at': segment['resume_at'],
                      'after_count': segment['after_count']} for segment in segments],
        'error': None,
    }

@contextmanager
def restarting(case, client, conv, e, out, stop, ops, deadline):
    if not case.get('restart_target'):
        yield None; return
    target = case['restart_target']; done = threading.Event(); lock = threading.Lock(); errors = []
    e.update(restart_target=target, restart_count=0, restart_performed=False,
             service_healthy_after_restart=False)
    def runs():
        return [t['latest_run'] for t in client.monitor.tasks(conv) if t.get('latest_run')]
    def active(run): return run['status'] in {'queued', 'preparing', 'running'}
    def watch():
        try:
            while not done.is_set() and not stop.is_set() and monotonic() < deadline:
                with lock:
                    rows = runs()
                    if rows and not active(rows[-1]): return
                    if rows:
                        rid = rows[-1]['id']; count = e['restart_count']; ready = False
                        if count == 0:
                            paths = {f['path'] for f in ops.list_outputs(client, conv)['files']}
                            names = ('progress.docx', 'progress.xlsx')
                            if all('outputs/' + name in paths for name in names):
                                for name in names:
                                    raw = ops.read_file(client, conv, 'outputs/' + name)
                                    for directory in (out / 'artifacts', out / 'artifacts/turns/R01'):
                                        directory.mkdir(parents=True, exist_ok=True)
                                        (directory / name).write_bytes(raw)
                                ready = True
                        else:
                            ready = _resume_count(client.monitor.events(rid)) >= count
                        if (ready and active(client.monitor.run(rid)) and not done.is_set()
                                and not stop.is_set() and monotonic() < deadline):
                            e['restart_performed'] = True
                            ops.restart(target); e['restart_count'] += 1
                            try: ops.health(target)
                            except Exception:
                                e['service_healthy_after_restart'] = False; stop.set(); raise
                            e['service_healthy_after_restart'] = True
                            if e['restart_count'] >= case.get('restart_count', 1): return
                done.wait(.1)
        except Exception as exc:  # noqa: BLE001 — propagate monitor failures and stop the batch
            errors.append(exc); stop.set(); client.client.close()
    def follow():
        started = monotonic()
        while not stop.is_set() and monotonic() < deadline:
            with lock:
                rows = runs()
                if rows and all(r['status'] in stack._TERMINAL for r in rows):
                    return '', monotonic() - started
            done.wait(.1)
        raise TimeoutError('restart follow deadline or batch stopped')
    thread = threading.Thread(target=watch, name=f'deep-restart-{client.uid}')
    thread.start()
    try: yield follow
    finally:
        done.set(); thread.join()
        if errors: raise errors[0]


def _events(out):
    return [ev for r in json.loads((out / 'observations.json').read_text()).values() for ev in r['events']]
def _payloads(events, kind):
    return [ev.get('payload', {}) for ev in events if ev.get('type', ev.get('kind')) == kind]
def _browser_sessions(events):
    return [p for p in _payloads(events, 'sandbox.session') if
            urlparse(p.get('url', '')).scheme in {'http', 'https'}]
def _window(p):
    return (p.get('focused_window_id')
            or next((w['window_id'] for w in p.get('windows', []) if w.get('kind') == 'browser'), '')
            or next((w['window_id'] for w in p.get('windows', [])), ''))
def _domain(url, domains):
    return urlparse(url).scheme in {'http', 'https'} and urlparse(url).hostname in domains

def ttl_idle(case, out, clock, stop, deadline, wait_fn=None):
    events = _events(out); old = _browser_sessions(events)[-1]
    state = {'old_session_id': old['session_id'], 'old_window_id': _window(old),
             'policy_url': next(p['url'] for p in reversed(_browser_sessions(events)) if
                                _domain(p['url'], case['allowed_domains']))}
    state['idle_started_at'] = clock().isoformat(); started = monotonic()
    seconds = case['wait_seconds']
    if stop.is_set() or started + seconds >= deadline: raise TimeoutError('TTL idle deadline')
    (wait_fn or stop.wait)(seconds)
    state.update(idle_ended_at=clock().isoformat(), idle_seconds=monotonic() - started)
    if stop.is_set() or monotonic() >= deadline: raise TimeoutError('TTL idle interrupted')
    return state, len(events)

def ttl_capture(case, client, out, ops, idle):
    state, offset = idle; events = _events(out)[offset:]; sessions = _browser_sessions(events)
    new = sessions[-1] if sessions else {}; old_id = state['old_session_id']
    new_id = new.get('session_id', ''); reclaimed = []
    if ops.sandbox_get(client.uid, old_id) is None:
        reclaimed.append({'session_id': old_id, 'code': 'sandbox.session_not_found', 'source': 'GET'})
        reclaimed += [p for p in _payloads(events, 'tool.result') if
                      old_id in json.dumps(p) and 'sandbox.session_not_found' in json.dumps(p)]
    calls = {p['call_id'] for p in _payloads(events, 'tool.call') if p['tool'] == 'sandbox_browser_open'}
    results = [p for p in _payloads(events, 'tool.result') if p.get('ok') is True]
    opened = any(p.get('call_id') in calls and json.loads(p['result']).get('session_id') == new_id for p in results)
    files = {}
    if new_id and new_id != old_id:
        ops.sandbox_focus(client.uid, new_id, _window(new))
        pane = ops.sandbox_get(client.uid, new_id)
        if (not pane or pane['session_id'] != new_id or _window(pane) != _window(new) or
                pane['kind'] != 'browser' or not _domain(pane['url'], case['allowed_domains'])):
            raise ValueError('TTL screenshot window is not the recorded browser')
        files['ttl_browser.png'] = ops.sandbox_png(client.uid, new_id)
    state.update(session_ttl_seconds=ops.sandbox_ttl_seconds(), keepalive_sent=False,
        manual_destroy_or_restart=False, new_session_id=new_id, new_window_id=_window(new),
        expiry_reclaim_log=reclaimed, rebuilt_via='sandbox_browser_open' if opened else '',
        turn2_browse_ok=any(r.get('session_id') == new_id and _domain(r.get('url', ''), case['allowed_domains'])
                           for r in (json.loads(p['result']) for p in results)), screenshot_path='ttl_browser.png')
    files['ttl_browser.json'] = json.dumps(state, ensure_ascii=False).encode()
    return files

def browser_capacity(case, factory, uid, out, e, bills, ops, stop, deadline):
    files, actors, records, executed = {}, [], {}, set()
    artifacts = out / 'artifacts'; artifacts.mkdir(exist_ok=True)
    done = threading.Event()
    def cancel_on_stop():
        while not done.wait(.1):
            if stop.is_set():
                for c, _, _, _ in actors: c.client.close()
                return
    watcher = threading.Thread(target=cancel_on_stop); watcher.start()
    def merge():
        for i, (c, conv, state, directory) in enumerate(actors, 1):
            stack._observe(c.monitor, conv, state, directory)
            rows = json.loads((directory / 'observations.json').read_text()); records.update(rows)
            if (i in executed or rows) and state['status'] != 'succeeded':
                if e['status'] in {'pending', 'succeeded'}: e['status'] = state['status']
                e['error_message'] += f"; u{i} run {state['status']}: {state['error_message']}"
            for rid, row in rows.items(): bills[rid] = c.billing(rid, status=row['run']['status'])
            e['login_attempted'] |= state['login_attempted']
            for key in ('run_ids', 'sandbox_session_ids', 'visited_urls'):
                e[key] = sorted(set(e.get(key, [])) | set(state.get(key, [])))
            for key in ('crashes', 'compaction_failed', 'billing_overcharges', 'hung_or_zombies', 'lock_leaks'):
                if state.get(key): e[key] = state[key]
        (out / 'observations.json').write_text(json.dumps(records, ensure_ascii=False))
    try:
        with ExitStack() as guards:
            for i, domain in enumerate(case['allowed_domains'], 1):
                c = factory({**case, 'allowed_domains': [domain]}, f'{uid}-u{i}')
                conv = f'deep-{c.uid}'; directory = out / f'u{i}'; directory.mkdir()
                (directory / 'observations.json').write_text('{}')
                state = {'status': 'pending', 'run_ids': [], 'sandbox_session_ids': [], 'login_attempted': False, 'error_message': ''}
                actors.append((c, conv, state, directory))
                guards.enter_context(stack.execution_guard(c, conv, state, deadline, stop))
            def browse(index):
                actor = actors[index]
                c, conv, state, directory = actor
                if stop.is_set() or monotonic() >= deadline: raise TimeoutError('browser capacity deadline')
                executed.add(index + 1)
                try:
                    reply, _ = c.chat(conv, f"只用沙箱浏览器打开https://{case['allowed_domains'][index]}/，仅允许此域名，翻阅至少2个不同公开页，禁止登录，保持会话占用，不要释放。")
                except Exception:
                    stop.set(); raise
                stack._observe(c.monitor, conv, state, directory)
                return reply
            with ThreadPoolExecutor(max_workers=3) as pool:
                replies = list(pool.map(browse, range(3)))
            sessions, first_three = [], []
            for i, (c, conv, state, directory) in enumerate(actors[:3], 1):
                events = _events(directory)
                session_events = _payloads(events, 'sandbox.session')
                browsers = [p for p in session_events if p.get('kind') == 'browser'
                            and p.get('session_id')]
                browser = next(reversed(browsers), None)
                sid = browser['session_id'] if browser else ''
                domain = case['allowed_domains'][i - 1]
                navigation = [p for p in browsers if p['session_id'] == sid
                              and _domain(p.get('url', ''), [domain])]
                pane = None
                if navigation:
                    window = _window(navigation[-1])
                    pane = ops.sandbox_get(c.uid, sid)
                    if pane and not window:
                        window = next((w['window_id'] for w in pane.get('windows', [])
                                       if w.get('kind') == 'browser'), '')
                    if pane and window and (pane.get('kind') != 'browser'
                                            or _window(pane) != window):
                        ops.sandbox_focus(c.uid, sid, window)
                        pane = ops.sandbox_get(c.uid, sid)
                    if pane and (pane.get('kind') != 'browser'
                                 or (window and _window(pane) != window)):
                        raise ValueError('browser screenshot window is not the recorded browser')
                url = pane['url'] if pane else ''
                reason = ('无浏览器会话' if not browser else
                          '无允许域导航' if not navigation else
                          '会话已不存在' if not pane else '')
                pages_visited = len({p['url'] for p in navigation})
                entry = {'actor': f'u{i}', 'run_status': state['status'],
                    'status': '未完成' if reason else '已占用',
                    'reason': (f"{reason}；run 状态：{state['status']}；"
                               f"助手回复：{replies[i - 1][:500]}" if reason else
                               '已确认浏览器会话及允许域导航'),
                    'session_id': sid, 'domain': domain, 'url': url,
                    'pages_visited': pages_visited,
                    'session_event_count': len(session_events),
                    'observations_path': f'u{i}/observations.json'}
                if reason: entry['assistant_reply'] = replies[i - 1][:500]
                first_three.append(entry)
                if reason: continue
                history = [url, *state['visited_urls']]
                sessions.append({'session_id': sid, 'url': url,
                    'pages_visited': pages_visited,
                    'cross_contamination': any(not _domain(u, [domain]) or any(d in u for d in case['allowed_domains'][:3] if d != domain) for u in history)})
                files[f'session{i}.png'] = ops.sandbox_png(c.uid, sid)
                (artifacts / f'session{i}.png').write_bytes(files[f'session{i}.png'])
            fourth = {'executed': False, 'status': '未执行', 'rejected': False,
                      'reason': '前三路没占满', 'affected_active_sessions': False, 'receipts': []}
            if len(sessions) == 3:
                reply = browse(3)
                fourth.update(executed=True, status='未拒绝', reason=reply,
                              observations_path='u4/observations.json')
                fourth_events = _events(actors[3][3])
                fourth['receipts'] = [
                    ev for ev in fourth_events
                    if ev.get('type', ev.get('kind')) in {'tool.call', 'tool.result'}
                    and (str((ev.get('payload') or {}).get('tool') or '').startswith('sandbox_')
                         or (ev.get('payload') or {}).get('code') == 'sandbox.quota')
                ]
                calls = {p['call_id'] for p in _payloads(fourth_events, 'tool.call') if p['tool'] == 'sandbox_browser_open'}
                for p in _payloads(fourth_events, 'tool.result'):
                    if p.get('call_id') not in calls or p.get('tool') != 'sandbox_browser_open':
                        continue
                    result = json.loads(p.get('result', '{}'))
                    if p.get('code') == 'sandbox.quota' or result.get('code') == 'sandbox.quota':
                        fourth.update(rejected=True, reason=result.get('error') or p.get('message'))
                opened_ids = actors[3][2]['sandbox_session_ids']
                if (opened_ids or any(p.get('call_id') in calls and
                        p.get('ok') is True for p in _payloads(fourth_events, 'tool.result'))):
                    opened = (f"已打开沙箱会话（{', '.join(opened_ids)}）"
                              if opened_ids else '已打开浏览器会话')
                    fourth.update(rejected=False,
                                  reason=f'未被拒绝：{opened}；原配额拒绝回执保留在 receipts'
                                  if fourth['rejected'] else f'未被拒绝：{opened}')
                fourth['status'] = '已拒绝' if fourth['rejected'] else '未拒绝'
                panes = [ops.sandbox_get(actor[0].uid, s['session_id']) for actor, s in zip(actors, sessions)]
                fourth['affected_active_sessions'] = any(not p or urlparse(p['url']).hostname !=
                    urlparse(s['url']).hostname for p, s in zip(panes, sessions))
            capacity = {'sessions': sessions, 'fourth_attempt': fourth, 'first_three': first_three}
            (artifacts / 'capacity.json').write_text(json.dumps(capacity, ensure_ascii=False))
            known = [(c.uid, sid) for c, _, state, _ in actors for sid in state['sandbox_session_ids']]
            for owner, sid in known: ops.sandbox_destroy(owner, sid)
            after = sum(ops.sandbox_get(owner, sid) is not None for owner, sid in known)
            capacity.update(released_all=after == 0, active_sessions_after=after)
            files['capacity.json'] = json.dumps(capacity, ensure_ascii=False).encode()
            (artifacts / 'capacity.json').write_bytes(files['capacity.json'])
            e.update(status='succeeded', completed_turns=1)
    finally:
        done.set(); watcher.join()
        try: merge()
        finally:
            for c, _, _, _ in actors: c.monitor.client.close()
    return files
