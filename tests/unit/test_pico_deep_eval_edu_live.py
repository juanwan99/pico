"""B2b-1: synthetic HTTP and no-shell probe contracts, never real services."""
import importlib
import json
import subprocess
import threading
import time
from dataclasses import replace
from types import SimpleNamespace as NS

import httpx
import pico_deep_eval_edu as edu
import pico_deep_eval_stack as stack
import pytest


@pytest.fixture
def live(): return importlib.import_module('pico_deep_eval_edu_live')
@pytest.fixture
def cfg():
    return edu.EduConfig('https://edu.example', 'https://pico.example',
                         edu.DRILL_SCHOOL_ID, 'drill.synthetic')
@pytest.fixture
def env(live, cfg, monkeypatch):
    monkeypatch.setenv(cfg.password_env, 'synthetic-secret')
    state = NS(events=[{'id': 'event-a', 'points': '0.1', 'tokens_unknown': False,
                       'estimated': False}, {'id': 'event-b', 'points': '0.2',
                       'tokens_unknown': False, 'estimated': False}],
               points='0.3', phase='settled', rows=None, calls=[], commands=[], fail=None,
               status='succeeded', boxes={}, idle=True, refresh=0, unauthorized=set())
    def http(request):
        path = request.url.path; state.calls.append(request)
        assert not path.endswith('/usage/events')
        if path in state.unauthorized:
            state.unauthorized.remove(path); return httpx.Response(401)
        if path.endswith('/login'):
            assert json.loads(request.content) == {'login_name': cfg.login_name,
                                                   'password': 'synthetic-secret'}
            body = {'access_token': 'synthetic-edu-token'}
        elif path.endswith('/web-ticket'):
            assert request.headers['authorization'] == 'Bearer synthetic-edu-token'
            body = {'ticket': 'synthetic-ticket'}
        elif path.endswith('/edu-sso'):
            assert request.url.params['ticket'] == 'synthetic-ticket'
            return httpx.Response(302, headers={'location': '/c/new', 'set-cookie': 'session=synthetic; Path=/'})
        elif path == '/c/new': body = {}
        elif path.endswith('/refresh'):
            assert 'session=synthetic' in request.headers['cookie']
            state.refresh += 1; body = {'token': 'synthetic-pico-token'}
        elif path.endswith('/points'): body = {'points': state.points, 'phase': state.phase}
        elif path.endswith('/wallet'): body = {'balance': '1'}
        elif path.endswith('/tasks'): body = {'tasks': [{'latest_run': {'id': 'run'}}]}
        elif path.endswith('/cancel'):
            state.status = 'cancelled'; state.boxes = {}; state.idle = True; body = {}
        elif path.endswith('/events'):
            body = {'events': [{'type': 'sandbox.session', 'payload': {'session_id': 'session'}}]}
        else: body = {'run': {'id': 'run', 'status': state.status}}
        return httpx.Response(200, json=body)
    def command(args, **kw):
        assert isinstance(args, list) and args in (['synthetic-probe', '--readonly'], ['synthetic-ledger'])
        assert not kw.get('shell') and 0 < kw['timeout'] <= 30 and kw['capture_output'] and kw['text']
        payload = json.loads(kw['input']); state.commands.append(payload)
        if payload.get('action') not in {'lifecycle_state', 'close_sandbox'}: assert kw['timeout'] == 30
        if state.fail == 'exit': return NS(returncode=1, stdout='synthetic-secret', stderr='synthetic-secret')
        if state.fail == 'json': return NS(returncode=0, stdout='synthetic-secret')
        if state.fail == 'missing': return NS(returncode=0, stdout='{}')
        action = payload.get('action')
        if action == 'usage_events': body = {'events': state.events}
        elif action == 'lifecycle_state': body = {'containers': state.boxes, 'workspace': {'idle': state.idle}}
        elif action == 'close_sandbox': body = {sid: {'absent': True} for sid in payload['session_ids']}
        elif action == 'residuals': body = {'residual_containers_after_stop': 0,
            'residual_locks_after_stop': 0, 'workspace_idle': True}
        else:
            assert payload == {'school_id': cfg.school_id, 'run_id': 'run',
                               'pico_event_ids': [e['id'] for e in state.events]}
            body = {'rows': state.rows if state.rows is not None else [
                {'pico_event_id': e['id'], 'points': e['points']} for e in state.events]}
        return NS(returncode=0, stdout=json.dumps(body))
    client = httpx.Client(transport=httpx.MockTransport(http), follow_redirects=True)
    options = {'pico_probe_cmd': 'synthetic-probe --readonly', 'http_client': client,
               'subprocess_run': command, 'grace_s': 0, 'sleep_fn': lambda _: None}
    state.client = live.LiveEduLedgerClient(cfg, edu_ledger_cmd='synthetic-ledger', **options)
    state.options = options
    yield state
    client.close()
@pytest.mark.parametrize('field,value', [('school_id', 'other'), ('login_name', 'other')])
def test_drill_only(live, cfg, field, value):
    with pytest.raises(ValueError):
        live.LiveEduLedgerClient(replace(cfg, **{field: value}), edu_ledger_cmd='x', pico_probe_cmd='x')
@pytest.mark.parametrize('ledger,probe', [(None, 'x'), ('x', None), (' ', 'x'), ('x', ' ')])
def test_commands_required(live, cfg, ledger, probe):
    with pytest.raises(ValueError): live.LiveEduLedgerClient(cfg, edu_ledger_cmd=ledger, pico_probe_cmd=probe)
def test_password_lazy_and_secret_safe(env, cfg, monkeypatch, capsys):
    monkeypatch.delenv(cfg.password_env)
    with pytest.raises(ValueError) as error: env.client.pico_billing('run')
    assert 'synthetic-secret' not in str(error.value) + str(capsys.readouterr())
@pytest.mark.parametrize('unauthorized', ['/api/pico/v1/usage/points',
    f'/api/v1/schools/{edu.DRILL_SCHOOL_ID}/ai/wallet'])
def test_decimal_wallet_refresh(env, unauthorized):
    env.unauthorized.add(unauthorized)
    assert env.client.pico_billing('run')['points'] == '0.3'
    assert env.client.edu_ledger('run') == {'points': '0.3', 'tokens_unknown': False}
    assert env.refresh == 2
    assert {p.get('action') for p in env.commands} == {'usage_events', None}
@pytest.mark.parametrize('change', [{'tokens_unknown': True}, {'estimated': True}, {'points': None}])
def test_unknown_events(env, change):
    env.events[0].update(change)
    assert env.client.pico_billing('run')['tokens_unknown']
    assert env.client.edu_ledger('run')['points'] is None
@pytest.mark.parametrize('points,phase', [('0.4', 'settled'), (None, 'pending'), ('0.3', 'live')])
def test_unknown_points_view(env, points, phase):
    env.points, env.phase = points, phase
    assert env.client.pico_billing('run')['points'] is None
@pytest.mark.parametrize('rows', [[], [{'pico_event_id': 'event-a', 'points': '0.1'}],
    [{'pico_event_id': 'event-a', 'points': None}, {'pico_event_id': 'event-b', 'points': '0.2'}]])
def test_missing_ledger_never_zero(env, rows):
    env.rows = rows
    assert env.client.edu_ledger('run')['tokens_unknown']
@pytest.mark.parametrize('status', sorted(edu.STOPPED))
def test_stopped_empty(env, status):
    env.events = []; env.points = None; env.phase = 'pending'
    assert env.client.pico_billing('run', status=status) == {
        'points': '0', 'tokens_unknown': False, 'pico_event_ids': []}
    assert env.client.edu_ledger('run')['points'] == '0'
    assert env.client.edu_ledger('run', status=status)['points'] == '0'
def test_empty_success_unknown_and_positive_stop(env):
    env.events = []; env.points = None
    assert env.client.pico_billing('run')['points'] is None
    assert env.client.edu_ledger('run')['points'] is None
    env.points = '1'
    assert env.client.pico_billing('run', status='cancelled')['points'] is None
@pytest.mark.parametrize('failure', ['exit', 'json', 'missing'])
def test_probe_fail_closed(env, failure, capsys):
    env.fail = failure
    with pytest.raises((ValueError, RuntimeError)) as error: env.client.pico_billing('run')
    assert 'synthetic-secret' not in str(error.value) + str(capsys.readouterr())
@pytest.mark.parametrize('failure', ['exit', 'json', 'missing'])
def test_ledger_fail_closed(env, failure):
    env.client.pico_billing('run'); env.fail = failure
    with pytest.raises((ValueError, RuntimeError)): env.client.edu_ledger('run')
@pytest.mark.parametrize('cancel', [False, True])
def test_execution_guard(env, cfg, monkeypatch, cancel):
    monkeypatch.setattr(stack.subprocess, 'check_output', lambda *a, **kw: pytest.fail('local Docker forbidden'))
    adapter = env.client.lifecycle('conv', cfg)
    assert adapter.monitor.base == cfg.pico_ui_base + '/api/pico'
    assert adapter.close_sandbox([], time.monotonic() + 1) == {}
    state = {'run_ids': ['run'], 'error_message': ''}
    if cancel: env.status = 'running'; env.boxes = {'synthetic-box': 'run'}; env.idle = False
    try:
        with stack.execution_guard(adapter, 'conv', state, time.monotonic() + 10, threading.Event()):
            if cancel: raise ValueError('synthetic browser failure')
    except ValueError:
        assert cancel
    assert state['lock_leaks'] == state['hung_or_zombies'] == 0
    assert bool([r for r in env.calls if r.url.path.endswith('/cancel')]) is cancel
    assert any(p.get('action') == 'close_sandbox' for p in env.commands)
@pytest.mark.parametrize('failure', [None, 'running', 'exit', 'json', 'missing'])
def test_residuals(live, cfg, env, failure):
    check = live.make_residual_checker(cfg, **env.options)
    if failure == 'running': env.status = 'running'
    else: env.fail = failure
    if failure:
        with pytest.raises((ValueError, RuntimeError, TimeoutError)): check('conv', 'run', cfg)
    else:
        env.unauthorized.add('/api/pico/v1/runs/run')
        assert check('conv', 'run', cfg) == {'residual_containers_after_stop': 0,
            'residual_locks_after_stop': 0, 'workspace_idle': True}
        with pytest.raises(ValueError): check('conv', 'run', replace(cfg, login_name='other'))
def test_residual_command_required(live, cfg):
    with pytest.raises(ValueError): live.make_residual_checker(cfg)
@pytest.mark.parametrize('change', [{'tokens_unknown': True}, {'estimated': True}, {'points': None}])
def test_direct_edu_unknown(env, change):
    env.events[0].update(change)
    assert env.client.edu_ledger('run') == {'points': None, 'tokens_unknown': True}
@pytest.mark.parametrize('bad', [{'id': 'event-a'}, {'id': 'event-a', 'points': '1',
    'tokens_unknown': 0, 'estimated': False}])
def test_raw_event_fields_required(env, bad):
    env.events = [bad]
    with pytest.raises(ValueError): env.client.pico_billing('run')
@pytest.mark.parametrize('key,value', [('residual_containers_after_stop', -1),
    ('residual_locks_after_stop', True), ('workspace_idle', 0)])
def test_residual_types(live, cfg, env, key, value):
    original = env.options['subprocess_run']
    def command(args, **kw):
        result = original(args, **kw); body = json.loads(result.stdout); body[key] = value
        return NS(returncode=0, stdout=json.dumps(body))
    with pytest.raises(ValueError):
        live.make_residual_checker(cfg, **{**env.options, 'subprocess_run': command})('conv', 'run', cfg)
def test_auth_failure_never_exposes_secrets(env, capsys):
    def fail(request): raise httpx.ReadTimeout('synthetic-secret synthetic-ticket Bearer synthetic-token')
    env.client.http = httpx.Client(transport=httpx.MockTransport(fail))
    with pytest.raises(RuntimeError) as error: env.client.pico_billing('run')
    assert not any(v in str(error.value) + str(capsys.readouterr()) for v in (
        'synthetic-secret', 'synthetic-ticket', 'synthetic-token'))
    env.client.http.close()
def test_settlement_waits_and_preserves_run_cache(env):
    env.client.grace_s = 1; env.rows = []
    def settle(_): env.rows = [{'pico_event_id': e['id'], 'points': e['points']} for e in env.events]
    env.client.sleep = settle
    assert env.client.edu_ledger('run')['points'] == '0.3'
    env.events = [{**env.events[0], 'id': 'event-other', 'points': '0.3'}]
    env.client.pico_billing('other')
    assert [e['id'] for e in env.client.raw_events['run']] == ['event-a', 'event-b']
    assert [e['id'] for e in env.client.raw_events['other']] == ['event-other']
def test_401_retries_only_once(env):
    env.client.pico_billing('run'); transport = env.client.http._transport; calls = []
    def http(request):
        if request.url.path.endswith('/points'):
            calls.append(request); return httpx.Response(401)
        return transport.handle_request(request)
    env.client.http = httpx.Client(transport=httpx.MockTransport(http))
    with pytest.raises(RuntimeError, match='unauthorized'): env.client.pico_billing('run')
    assert len(calls) == 2
    env.client.http.close()
def test_pico_waits_for_settlement(env):
    env.phase = 'pending'; env.client.grace_s = 1
    env.client.sleep = lambda _: setattr(env, 'phase', 'settled')
    assert env.client.pico_billing('run')['points'] == '0.3'
def test_lifecycle_probe_fields(env, cfg):
    adapter = env.client.lifecycle('conv', cfg); env.fail = 'missing'
    with pytest.raises(ValueError): adapter.container_runs('conv')
    with pytest.raises(ValueError): adapter.close_sandbox(['session'], time.monotonic() + 1)
def test_review_remote_cancel_with_tasks_failure(env, cfg, monkeypatch):
    adapter = env.client.lifecycle('conv', cfg); original = adapter.monitor.tasks; calls = []; queries = []
    def tasks(conv):
        queries.append(conv)
        if len(queries) == 1: raise RuntimeError('drill HTTP status 502')
        return original(conv)
    monkeypatch.setattr(adapter.monitor, 'tasks', tasks)
    monkeypatch.setattr(stack.subprocess, 'check_output', lambda args, **kw: calls.append(args))
    env.status = 'running'; env.boxes = {'synthetic-box': 'run'}; env.idle = False
    state = {'run_ids': ['run'], 'error_message': '', 'crashes': 1}
    with stack.execution_guard(adapter, 'conv', state, time.monotonic() + 10, threading.Event()): pass
    assert not calls
    assert state['lock_leaks'] == state['hung_or_zombies'] == 0 and not env.boxes
    assert any(r.url.path.endswith('/cancel') for r in env.calls)
@pytest.mark.parametrize('action', ['containers', 'workspace', 'close'])
@pytest.mark.parametrize('mode', ['expired', 'bounded', 'late', 'timeout'])
def test_review_probe_release_deadline(env, cfg, monkeypatch, action, mode):
    adapter = env.client.lifecycle('conv', cfg); now = [100.0]; calls = []
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    adapter.release_by = 99.0 if mode == 'expired' else 101.0
    def command(args, **kw):
        calls.append(kw['timeout'])
        if mode == 'late': now[0] = 102.0
        if mode == 'timeout': raise subprocess.TimeoutExpired(args, kw['timeout'])
        return NS(returncode=0, stdout=json.dumps({'session': {'absent': True}} if action == 'close'
            else {'containers': {}, 'workspace': {'idle': True}}))
    adapter.owner.run_command = command
    call = (lambda: adapter.close_sandbox(['session'], 100.5)) if action == 'close' else (
        lambda: adapter.container_runs('conv')) if action == 'containers' else lambda: adapter.workspace('conv')
    if mode == 'bounded': call()
    else:
        with pytest.raises((TimeoutError, RuntimeError)): call()
    assert calls == ([] if mode == 'expired' else [.5 if action == 'close' else 1.0])
def test_review_quiesce_rejects_late_close(env, cfg, monkeypatch):
    adapter = env.client.lifecycle('conv', cfg); now = [100.0]; adapter.release_by = 101.0
    monkeypatch.setattr(time, 'monotonic', lambda: now[0]); adapter.monitor.tasks = lambda conv: []
    def command(args, **kw):
        close = json.loads(kw['input'])['action'] == 'close_sandbox'
        if close: now[0] = 102.0
        return NS(returncode=0, stdout=json.dumps({'session': {'absent': True}} if close else {'containers': {}, 'workspace': {'idle': True}}))
    adapter.owner.run_command = command
    with pytest.raises(TimeoutError): stack._quiesce(adapter, 'conv', {'error_message': '', 'sandbox_session_ids': ['session']}, 101.0)
