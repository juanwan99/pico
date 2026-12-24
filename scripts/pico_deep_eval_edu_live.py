"""Drill-only HTTP ledger and no-shell probe adapters for the E coordinator."""
import json
import os
import shlex
import subprocess
import time

import httpx
from pico_deep_eval_edu import (
    STOPPED,
    LedgerPollError,
    _raw_amount,
    fetch_wallet_snapshot,
    validate_edu_config,
)
from pico_deep_eval_stack import _remaining


def _command(value):
    if not value or not (args := shlex.split(value)):
        raise ValueError('E cases require both read-only command adapters')
    return args

def _invoke(args, payload, run, *, deadline=None):
    timeout = 30 if deadline is None else _remaining(deadline, 30)
    try:
        result = run(args, input=json.dumps(payload), capture_output=True, text=True, timeout=timeout, check=False)
        if result.returncode: raise RuntimeError('read-only adapter failed')
        body = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise TimeoutError('read-only adapter timed out') from None
    except (OSError, subprocess.SubprocessError, ValueError):
        raise RuntimeError('read-only adapter execution/JSON failure') from None
    if deadline is not None: _remaining(deadline, 30)
    if not isinstance(body, dict): raise ValueError('adapter must return a JSON object')  # noqa: TRY004 — external JSON protocol
    return body

def _events(body):
    events = body.get('events')
    if not isinstance(events, list): raise ValueError('probe missing usage events')  # noqa: TRY004 — external JSON protocol
    seen = set()
    for event in events:
        if (not isinstance(event, dict) or not isinstance(event.get('id'), str) or not event['id'] or 'total_tokens' not in event
                or not isinstance(event.get('kind', 'llm'), str) or not event.get('kind', 'llm') or type(event.get('tokens_unknown')) is not bool
                or type(event.get('estimated')) is not bool):
            raise ValueError('probe missing raw event fields')
        if event['id'] in seen: raise ValueError('duplicate usage event id')
        seen.add(event['id'])
        if event['total_tokens'] is not None and _raw_amount(event['total_tokens']) is None:
            raise ValueError('invalid token count')
    return events

def _unknown(events):
    return any(e['estimated'] or (e['tokens_unknown'] and e['total_tokens'] is not None)
               for e in events)


class _DrillClient:
    def __init__(self, edu_config, *, pico_probe_cmd=None, http_client=None, subprocess_run=subprocess.run, sleep_fn=time.sleep,
                 grace_s=15.0, poll_interval_s=0.5):
        validate_edu_config(edu_config); self.probe_cmd = _command(pico_probe_cmd)
        self.cfg, self.http = edu_config, http_client or httpx.Client(follow_redirects=True); self.run_command, self.sleep = subprocess_run, sleep_fn
        self.grace_s, self.poll_interval_s = grace_s, poll_interval_s; self.edu_token = self.token = None
    def _http(self, method, url, *, deadline=None, **kw):
        cap = kw.pop('timeout', 10); timeout = cap if deadline is None else _remaining(deadline, cap)
        try:
            response = self.http.request(method, url, timeout=timeout, **kw)
        except httpx.TimeoutException:
            raise TimeoutError('drill HTTP timed out') from None
        except httpx.HTTPError:
            raise RuntimeError('drill HTTP transport failed') from None
        if deadline is not None: _remaining(deadline)
        if response.status_code >= 400 and response.status_code not in {401, 409}:
            raise RuntimeError(f'drill HTTP status {response.status_code}')
        return response
    def _authenticate(self, deadline=None):
        password = os.environ.get(self.cfg.password_env)
        if not password: raise ValueError('drill password environment variable is missing')
        def step(method, url, key=None, **kw):
            response = self._http(method, url, deadline=deadline, **kw)
            if response.status_code >= 400: raise RuntimeError('drill authentication failed')
            if key is None: return None
            try: value = response.json()[key]
            except (ValueError, KeyError, TypeError):
                raise RuntimeError('drill authentication response invalid') from None
            if not isinstance(value, str) or not value: raise RuntimeError('drill authentication field missing')
            return value
        base = self.cfg.edu_base.rstrip('/')
        self.edu_token = step('POST', base + '/api/v1/auth/login', 'access_token',
            json={'login_name': self.cfg.login_name, 'password': password})
        ticket = step('POST', f'{base}/api/v1/schools/{self.cfg.school_id}/pico/web-ticket',
                      'ticket', headers={'Authorization': f'Bearer {self.edu_token}'})
        step('GET', self.cfg.pico_ui_base.rstrip('/') + '/api/auth/edu-sso', params={'ticket': ticket})
        self.token = step('POST', self.cfg.pico_ui_base.rstrip('/') + '/api/auth/refresh', 'token')
    def _request(self, method, url, *, edu=False, deadline=None, **kw):
        if not self.token: self._authenticate(deadline)
        for attempt in range(2):
            response = self._http(method, url, deadline=deadline, **{**kw, 'headers': {
                'Authorization': f'Bearer {self.edu_token if edu else self.token}'}})
            if response.status_code != 401:
                if edu and response.status_code != 200: raise RuntimeError('drill wallet HTTP not 200')
                return response
            if attempt == 0: self._authenticate(deadline)
        raise RuntimeError('drill HTTP unauthorized after refresh')
    def _json(self, path, **kw):
        response = self._request('GET', self.cfg.pico_ui_base.rstrip('/') + '/api/pico' + path, **kw)
        if response.status_code >= 400: raise RuntimeError('drill query failed')
        try: return response.json()
        except ValueError: raise RuntimeError('drill HTTP JSON invalid') from None
    def probe(self, action, *, deadline=None, **kw):
        return _invoke(self.probe_cmd, {'action': action, **kw}, self.run_command, deadline=deadline)
    def _poll(self, deadline):
        left = deadline - time.monotonic()
        if left <= 0: return False
        self.sleep(min(self.poll_interval_s, left)); return True

class LiveEduLedgerClient(_DrillClient):
    def __init__(self, edu_config, *, edu_ledger_cmd=None, pico_probe_cmd=None,
                 http_client=None, subprocess_run=subprocess.run, sleep_fn=time.sleep,
                 grace_s=15.0, poll_interval_s=0.5):
        validate_edu_config(edu_config); self.ledger_cmd = _command(edu_ledger_cmd)
        super().__init__(edu_config, pico_probe_cmd=pico_probe_cmd, http_client=http_client,
            subprocess_run=subprocess_run, sleep_fn=sleep_fn, grace_s=grace_s, poll_interval_s=poll_interval_s)
        self.billing = {}; self.raw_events = {}; self.raw_rows = {}; self.release_by = float('inf')
    def pico_billing(self, run_id, *, status=''):
        deadline = min(time.monotonic() + self.grace_s, self.release_by)
        return self._pico_billing(run_id, status, deadline)

    def _pico_billing(self, run_id, status, deadline):
        while True:
            bill = self._json('/v1/usage/tokens', params={'run_id': run_id}, deadline=deadline); events = _events(self.probe('usage_events', run_id=run_id, deadline=deadline))
            self.raw_events[run_id] = events; ids = [e['id'] for e in events]
            result = {'total_tokens': None, 'tokens_unknown': True, 'pico_event_ids': ids}; known = not _unknown(events)
            if events and known and bill.get('phase') == 'settled':
                counts = [int(e['total_tokens']) for e in events if e['total_tokens'] is not None]
                if counts:
                    result.update(total_tokens=str(sum(counts)), tokens_unknown=False)
                break
            if not self._poll(deadline) or time.monotonic() >= deadline:
                break
        result['pico_events'] = events
        self.billing[run_id] = {'total_tokens': result['total_tokens'], 'status': status}
        return result

    def edu_ledger(self, run_id, *, status=''):
        deadline = min(time.monotonic() + self.grace_s, self.release_by)
        if not self.token: self._authenticate(deadline)
        fetch_wallet_snapshot(self.cfg, self.edu_token, http_get=lambda url, **kw:
                              self._request('GET', url, edu=True, deadline=deadline, **kw))
        if run_id not in self.raw_events:
            self.raw_events[run_id] = _events(self.probe('usage_events', run_id=run_id, deadline=deadline))
        events = self.raw_events[run_id]
        bill = self.billing.get(run_id, {})
        if _unknown(events):
            return {'total_tokens': None, 'tokens_unknown': True}

        current_rows = None
        refreshed = {}
        while True:
            ids = [e['id'] for e in events]
            try:
                response = _invoke(self.ledger_cmd, {'school_id': self.cfg.school_id, 'run_id': run_id,
                    'pico_event_ids': ids}, self.run_command, deadline=deadline)
                rows = response.get('rows')
                if not isinstance(rows, list) or any(
                        not isinstance(r, dict) or not isinstance(r.get('pico_event_id'), str)
                        or 'total_tokens' not in r for r in rows):
                    raise ValueError('ledger missing row fields')
                current_rows = [
                    {'pico_event_id': r['pico_event_id'], 'total_tokens': r['total_tokens']} for r in rows
                ]
                self.raw_rows[run_id] = current_rows
                debits = {r['pico_event_id']: r['total_tokens'] for r in current_rows}
                if len(debits) != len(current_rows):
                    # Further releases cannot undo a duplicate. Reconcile the original rows.
                    return {**refreshed, 'total_tokens': None, 'tokens_unknown': True,
                            'edu_rows': current_rows}
                # The ledger only sees the IDs we sent. Check for releases during
                # the query before accepting even a complete (or empty) result.
                latest = _events(self.probe('usage_events', run_id=run_id, deadline=deadline))
                if {e['id'] for e in latest} != set(ids):
                    refreshed = {'pico_events': latest, 'pico_tokens': 'unknown'}
                    pico = self._pico_billing(run_id, bill.get('status', status), deadline)
                    events = pico['pico_events']
                    refreshed = {'pico_events': events, 'pico_tokens': pico['total_tokens']}
                    if pico['tokens_unknown']:
                        break
                elif (total := self._debit_total(events, debits)) is not None:
                    return {**refreshed, 'total_tokens': str(total), 'tokens_unknown': False}
            except (TimeoutError, RuntimeError, ValueError) as exc:
                if current_rows is None:
                    raise
                if refreshed and isinstance(exc, TimeoutError):
                    break
                raise LedgerPollError(exc, current_rows, refreshed) from exc
            if not self._poll(deadline) or time.monotonic() >= deadline:
                break
        if refreshed:
            return {**refreshed, 'total_tokens': 'unchecked', 'reason': '新增用量后等待学校同步超时',
                    'edu_rows': current_rows}
        return {'total_tokens': None, 'tokens_unknown': True, 'edu_rows': current_rows}

    @staticmethod
    def _debit_total(events, debits):
        if not events or debits.keys() != {e['id'] for e in events}:
            return None
        counts = []
        for event in events:
            value = debits[event['id']]
            if value is None and event['total_tokens'] is None:
                continue
            amount = _raw_amount(value)
            if amount is None:
                return None
            counts.append(amount)
        return sum(counts) if counts else None

    def run_events(self, run_id):
        deadline = min(time.monotonic() + self.grace_s, self.release_by)
        body = self._json(f'/v1/runs/{run_id}/events', deadline=deadline)
        events = body.get('events') if isinstance(body, dict) else None
        if not isinstance(events, list): raise ValueError('run events missing')  # noqa: TRY004 — external JSON protocol
        return events
    def lifecycle(self, conversation_id, edu_config):
        validate_edu_config(edu_config)
        if edu_config != self.cfg: raise ValueError('lifecycle identity differs from ledger')
        return _Lifecycle(self, conversation_id)

class _Monitor:
    def __init__(self, owner, lifecycle):
        self.owner = owner; self.base = owner.cfg.pico_ui_base.rstrip('/') + '/api/pico'
        self.client = self; self.timeout = 5; self.lifecycle = lifecycle
    @property
    def headers(self): return {'Authorization': f'Bearer {self.owner.token}'}
    def post(self, url, **kw): return self.owner._request('POST', url, deadline=self.lifecycle.release_by, **kw)
    def tasks(self, conv): return self.owner._json('/v1/tasks', params={'conversation_id': conv}, timeout=self.timeout, deadline=self.lifecycle.release_by)['tasks']
    def run(self, rid): return self.owner._json(f'/v1/runs/{rid}', timeout=self.timeout, deadline=self.lifecycle.release_by)['run']
    def events(self, rid): return self.owner._json(f'/v1/runs/{rid}/events', timeout=self.timeout, deadline=self.lifecycle.release_by)['events']
    def close(self):
        # Browser streams belong to the browser process; this facade owns no stream.
        pass

class _Lifecycle:
    @property
    def release_by(self): return self.owner.release_by
    @release_by.setter
    def release_by(self, value): self.owner.release_by = value
    def __init__(self, owner, conv):
        self.owner, self.conv = owner, conv; self.monitor = _Monitor(owner, self); self.client = self.monitor
    def _workspace_key(self, conv): return conv
    def _state(self, conv):
        state = self.owner.probe('lifecycle_state', conversation_id=conv, deadline=self.release_by)
        if (not isinstance(state.get('containers'), dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in state['containers'].items())
                or not isinstance(state.get('workspace'), dict)
                or type(state['workspace'].get('idle')) is not bool):
            raise ValueError('probe missing lifecycle fields')
        return state
    def container_runs(self, conv): return self._state(conv)['containers']
    def workspace(self, conv): return self._state(conv)['workspace']
    def close_sandbox(self, ids, hard_stop):
        if not ids: return {}
        result = self.owner.probe('close_sandbox', conversation_id=self.conv, session_ids=sorted(ids), deadline=min(self.release_by, hard_stop))
        if (set(result) != set(ids) or any(not isinstance(r, dict)
                or type(r.get('absent')) is not bool for r in result.values())):
            raise ValueError('probe missing sandbox closure fields')
        return result

def make_residual_checker(edu_config, *, pico_probe_cmd=None, http_client=None,
                          subprocess_run=subprocess.run, sleep_fn=time.sleep,
                          grace_s=15.0, poll_interval_s=0.5):
    validate_edu_config(edu_config); _command(pico_probe_cmd)
    owner = _DrillClient(edu_config,
        pico_probe_cmd=pico_probe_cmd, http_client=http_client, subprocess_run=subprocess_run,
        sleep_fn=sleep_fn, grace_s=grace_s, poll_interval_s=poll_interval_s)
    def check(conversation_id, run_id, cfg):
        validate_edu_config(cfg)
        if cfg != edu_config: raise ValueError('residual identity differs from drill identity')
        deadline = time.monotonic() + grace_s
        while owner._json(f'/v1/runs/{run_id}', deadline=deadline)['run']['status'] not in STOPPED | {'succeeded'}:
            if not owner._poll(deadline): raise TimeoutError('run is not terminal')
        while True:
            result = owner.probe('residuals', conversation_id=conversation_id, run_id=run_id, deadline=deadline)
            if (any(type(result.get(k)) is not int or result[k] < 0 for k in (
                    'residual_containers_after_stop', 'residual_locks_after_stop'))
                    or type(result.get('workspace_idle')) is not bool):
                raise ValueError('probe missing residual fields')
            if (result['residual_containers_after_stop'] == result['residual_locks_after_stop'] == 0
                    and result['workspace_idle']): return result
            if not owner._poll(deadline) or time.monotonic() >= deadline: return result
    return check
