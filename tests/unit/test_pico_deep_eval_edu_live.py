"""B2b-1: synthetic HTTP and no-shell probe contracts, never real services."""
import importlib
import json
import subprocess
import threading
import time
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS

import httpx
import pico_deep_eval_edu as edu
import pico_deep_eval_stack as stack
import pytest
import test_pico_deep_eval_adapters as adapters

pico_db = adapters.pico_db
failed_tool_probe = adapters.failed_tool_probe


@pytest.fixture
def live(): return importlib.import_module('pico_deep_eval_edu_live')
@pytest.fixture
def cfg(): return edu.EduConfig('https://edu.example', 'https://pico.example', edu.DRILL_SCHOOL_ID, 'drill.synthetic')
@pytest.fixture
def env(live, cfg, monkeypatch):
    monkeypatch.setenv(cfg.password_env, 'synthetic-secret'); now = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    def sleep(seconds): now[0] += seconds
    state = NS(events=[{'id': key, 'points': points, 'tokens_unknown': False, 'estimated': False} for key, points in [('event-a', '0.1'), ('event-b', '0.2')]],
               points='0.3', phase='settled', rows=None, calls=[], commands=[], fail=None,
               status='succeeded', boxes={}, idle=True, refresh=0, unauthorized=set())
    def http(request):
        path = request.url.path; state.calls.append(request)
        assert not path.endswith('/usage/events')
        if path in state.unauthorized:
            state.unauthorized.remove(path); return httpx.Response(401)
        if path.endswith('/login'):
            assert json.loads(request.content) == {'login_name': cfg.login_name, 'password': 'synthetic-secret'}
            body = {'access_token': 'synthetic-edu-token'}
        elif path.endswith('/web-ticket'):
            assert request.headers['authorization'] == 'Bearer synthetic-edu-token'; body = {'ticket': 'synthetic-ticket'}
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
        elif path.endswith('/cancel'): state.status = 'cancelled'; state.boxes = {}; state.idle = True; body = {}
        elif path.endswith('/events'): body = {'events': [{'type': 'sandbox.session', 'payload': {'session_id': 'session'}}]}
        else: body = {'run': {'id': 'run', 'status': state.status}}
        return httpx.Response(200, json=body)
    def command(args, **kw):
        assert isinstance(args, list) and args in (['synthetic-probe', '--readonly'], ['synthetic-ledger'])
        assert not kw.get('shell') and 0 < kw['timeout'] <= 30 and kw['capture_output'] and kw['text']
        payload = json.loads(kw['input']); state.commands.append(payload)
        if state.fail == 'exit': return NS(returncode=1, stdout='synthetic-secret', stderr='synthetic-secret')
        if state.fail == 'json': return NS(returncode=0, stdout='synthetic-secret')
        if state.fail == 'missing': return NS(returncode=0, stdout='{}')
        action = payload.get('action')
        if action == 'usage_events': body = {'events': state.events}
        elif action == 'lifecycle_state': body = {'containers': state.boxes, 'workspace': {'idle': state.idle}}
        elif action == 'close_sandbox': body = {sid: {'absent': True} for sid in payload['session_ids']}
        elif action == 'residuals': body = {'residual_containers_after_stop': 0, 'residual_locks_after_stop': 0, 'workspace_idle': True}
        else:
            assert payload == {'school_id': cfg.school_id, 'run_id': 'run', 'pico_event_ids': [e['id'] for e in state.events]}
            body = {'rows': state.rows if state.rows is not None else [ {'pico_event_id': e['id'], 'points': e['points']} for e in state.events]}
        return NS(returncode=0, stdout=json.dumps(body))
    client = httpx.Client(transport=httpx.MockTransport(http), follow_redirects=True)
    options = {'pico_probe_cmd': 'synthetic-probe --readonly', 'http_client': client, 'subprocess_run': command, 'grace_s': 1, 'sleep_fn': sleep}
    state.client = live.LiveEduLedgerClient(cfg, edu_ledger_cmd='synthetic-ledger', **options); state.options = options
    yield state; client.close()
@pytest.mark.parametrize('field,value', [('school_id', 'other'), ('login_name', 'other')])
def test_drill_only(live, cfg, field, value):
    with pytest.raises(ValueError): live.LiveEduLedgerClient(replace(cfg, **{field: value}), edu_ledger_cmd='x', pico_probe_cmd='x')
@pytest.mark.parametrize('ledger,probe', [(None, 'x'), ('x', None), (' ', 'x'), ('x', ' ')])
def test_commands_required(live, cfg, ledger, probe):
    with pytest.raises(ValueError): live.LiveEduLedgerClient(cfg, edu_ledger_cmd=ledger, pico_probe_cmd=probe)
def test_password_lazy_and_secret_safe(env, cfg, monkeypatch, capsys):
    monkeypatch.delenv(cfg.password_env)
    with pytest.raises(ValueError) as error: env.client.pico_billing('run')
    assert 'synthetic-secret' not in str(error.value) + str(capsys.readouterr())
@pytest.mark.parametrize('unauthorized', ['/api/pico/v1/usage/points', f'/api/v1/schools/{edu.DRILL_SCHOOL_ID}/ai/wallet'])
def test_decimal_wallet_refresh(env, unauthorized):
    env.unauthorized.add(unauthorized); assert env.client.pico_billing('run')['points'] == '0.3'
    assert env.client.edu_ledger('run') == {'points': '0.3', 'tokens_unknown': False}; assert env.refresh == 2
    assert {p.get('action') for p in env.commands} == {'usage_events', None}
@pytest.mark.parametrize('direct', [False, True])
@pytest.mark.parametrize('change', [{'tokens_unknown': True}, {'estimated': True}, {'points': None}])
def test_unknown_events(env, change, direct):
    env.events[0].update(change)
    if not direct: assert env.client.pico_billing('run')['tokens_unknown']
    assert env.client.edu_ledger('run') == {'points': None, 'tokens_unknown': True}
@pytest.mark.parametrize('points,phase,expected', [('0.4', 'settled', '0.3'), (None, 'pending', None), ('0.3', 'live', None)])
def test_unknown_points_view(env, points, phase, expected):
    env.points, env.phase = points, phase; assert env.client.pico_billing('run')['points'] == expected
@pytest.mark.parametrize('rows', [[], [{'pico_event_id': 'event-a', 'points': '0.1'}],
    [{'pico_event_id': 'event-a', 'points': None}, {'pico_event_id': 'event-b', 'points': '0.2'}]])
def test_missing_ledger_never_zero(env, rows):
    env.rows = rows; assert env.client.edu_ledger('run')['tokens_unknown']
@pytest.mark.parametrize('status', sorted(edu.STOPPED - {'failed'}))
def test_stopped_empty(env, status):
    env.events = []; env.points = None; env.phase = 'pending'
    assert env.client.pico_billing('run', status=status) == { 'points': '0', 'tokens_unknown': False, 'pico_events': env.events, 'pico_event_ids': []}
    assert env.client.edu_ledger('run')['points'] == '0'; assert env.client.edu_ledger('run', status=status)['points'] == '0'
def test_empty_success_and_unsettled_stop_unknown(env):
    env.events = []; env.points = None
    assert env.client.pico_billing('run')['points'] is None; assert env.client.edu_ledger('run')['points'] is None
    env.phase, env.points = 'pending', '1'
    assert env.client.pico_billing('run', status='cancelled')['points'] is None
@pytest.mark.parametrize('side', ['pico_billing', 'edu_ledger'])
@pytest.mark.parametrize('failure', ['exit', 'json', 'missing'])
def test_command_fail_closed(env, failure, capsys, side):
    if side == 'edu_ledger': env.client.pico_billing('run')
    env.fail = failure
    with pytest.raises((ValueError, RuntimeError)) as error: getattr(env.client, side)('run')
    assert 'synthetic-secret' not in str(error.value) + str(capsys.readouterr())
@pytest.mark.parametrize('cancel', [False, True])
def test_execution_guard(env, cfg, monkeypatch, cancel):
    monkeypatch.setattr(stack.subprocess, 'check_output', lambda *a, **kw: pytest.fail('local Docker forbidden')); adapter = env.client.lifecycle('conv', cfg)
    assert adapter.monitor.base == cfg.pico_ui_base + '/api/pico'; assert adapter.close_sandbox([], time.monotonic() + 1) == {}
    state = {'run_ids': ['run'], 'error_message': ''}
    if cancel: env.status = 'running'; env.boxes = {'synthetic-box': 'run'}; env.idle = False
    try:
        with stack.execution_guard(adapter, 'conv', state, time.monotonic() + 10, threading.Event()):
            if cancel: raise ValueError('synthetic browser failure')
    except ValueError:
        assert cancel
    assert state['lock_leaks'] == state['hung_or_zombies'] == 0; assert bool([r for r in env.calls if r.url.path.endswith('/cancel')]) is cancel
    assert any(p.get('action') == 'close_sandbox' for p in env.commands)
@pytest.mark.parametrize('failure', [None, 'running', 'exit', 'json', 'missing'])
def test_residuals(live, cfg, env, monkeypatch, failure):
    now = [100.0]; monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    def sleep(seconds): now[0] += seconds
    check = live.make_residual_checker(cfg, **{**env.options, 'grace_s': 1, 'sleep_fn': sleep})
    if failure == 'running': env.status = 'running'
    else: env.fail = failure
    if failure:
        with pytest.raises((ValueError, RuntimeError, TimeoutError)): check('conv', 'run', cfg)
    else:
        env.unauthorized.add('/api/pico/v1/runs/run')
        assert check('conv', 'run', cfg) == {'residual_containers_after_stop': 0, 'residual_locks_after_stop': 0, 'workspace_idle': True}
        with pytest.raises(ValueError): check('conv', 'run', replace(cfg, login_name='other'))
def test_residual_command_required(live, cfg):
    with pytest.raises(ValueError): live.make_residual_checker(cfg)
@pytest.mark.parametrize('bad', [{'id': 'event-a'}, {'id': None}, {'id': 'event-a', 'points': '1', 'tokens_unknown': 0, 'estimated': False}, {'kind': ''}, {'kind': None}, {'kind': 1}])
def test_raw_event_fields_required(env, bad):
    env.events = [{**env.events[0], **bad}] if 'kind' in bad else [bad]
    with pytest.raises(ValueError): env.client.pico_billing('run')
@pytest.mark.parametrize('key,value', [('residual_containers_after_stop', -1), ('residual_locks_after_stop', True), ('workspace_idle', 0)])
def test_residual_types(live, cfg, env, key, value):
    original = env.options['subprocess_run']
    def command(args, **kw):
        result = original(args, **kw); body = json.loads(result.stdout); body[key] = value
        return NS(returncode=0, stdout=json.dumps(body))
    with pytest.raises(ValueError): live.make_residual_checker(cfg, **{**env.options, 'grace_s': 1, 'subprocess_run': command})('conv', 'run', cfg)
@pytest.mark.parametrize('failure,expected', [
    (httpx.ReadTimeout, TimeoutError), (httpx.ConnectError, RuntimeError),
])
def test_auth_failure_never_exposes_secrets(env, capsys, failure, expected):
    def fail(request): raise failure('synthetic-secret synthetic-ticket Bearer synthetic-token')
    env.client.http = httpx.Client(transport=httpx.MockTransport(fail))
    with pytest.raises(expected) as error: env.client.pico_billing('run')
    assert not any(v in str(error.value) + str(capsys.readouterr()) for v in ( 'synthetic-secret', 'synthetic-ticket', 'synthetic-token'))
    env.client.http.close()
def test_settlement_waits_and_preserves_run_cache(env):
    env.client.grace_s = 1; env.rows = []
    def settle(_): env.rows = [{'pico_event_id': e['id'], 'points': e['points']} for e in env.events]
    env.client.sleep = settle; assert env.client.edu_ledger('run')['points'] == '0.3'
    env.events = [{**env.events[0], 'id': 'event-other', 'points': '0.3'}]; env.client.pico_billing('other')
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
    assert len(calls) == 2; env.client.http.close()
def test_pico_waits_for_settlement(env):
    env.phase = 'pending'; env.client.grace_s = 1
    env.client.sleep = lambda _: setattr(env, 'phase', 'settled'); assert env.client.pico_billing('run')['points'] == '0.3'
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
    monkeypatch.setattr(adapter.monitor, 'tasks', tasks); monkeypatch.setattr(stack.subprocess, 'check_output', lambda args, **kw: calls.append(args))
    env.status = 'running'; env.boxes = {'synthetic-box': 'run'}; env.idle = False
    state = {'run_ids': ['run'], 'error_message': '', 'crashes': 1}
    with stack.execution_guard(adapter, 'conv', state, time.monotonic() + 10, threading.Event()): pass
    assert not calls; assert state['lock_leaks'] == state['hung_or_zombies'] == 0 and not env.boxes
    assert any(r.url.path.endswith('/cancel') for r in env.calls)
@pytest.mark.parametrize('action', ['containers', 'workspace', 'close', 'pico_billing', 'edu_ledger', 'direct_edu'])
@pytest.mark.parametrize('grace', [.25, 2])
@pytest.mark.parametrize('mode', ['expired', 'bounded', 'late', 'timeout'])
def test_review_probe_release_deadline(env, cfg, monkeypatch, action, mode, grace):
    adapter = env.client.lifecycle('conv', cfg); now = [100.0]; calls = []; original = env.client.run_command; env.client.grace_s = grace
    if action == 'edu_ledger': env.client.raw_events['run'] = env.events
    monkeypatch.setattr(time, 'monotonic', lambda: now[0]); adapter.release_by = 99.0 if mode == 'expired' else 101.0
    def command(args, **kw):
        calls.append(kw['timeout'])
        if mode == 'late': now[0] = 102.0
        if mode == 'timeout': raise subprocess.TimeoutExpired(args, kw['timeout'])
        if action in {'pico_billing', 'edu_ledger', 'direct_edu'}: return original(args, **kw)
        return NS(returncode=0, stdout=json.dumps({'session': {'absent': True}} if action == 'close' else {'containers': {}, 'workspace': {'idle': True}}))
    adapter.owner.run_command = command
    call = (lambda: adapter.close_sandbox(['session'], 100.5)) if action == 'close' else (
        lambda: adapter.container_runs('conv')) if action == 'containers' else (lambda: adapter.workspace('conv')) if action == 'workspace' else lambda: getattr(env.client, 'edu_ledger' if action == 'direct_edu' else action)('run')
    if mode == 'bounded': call()
    else:
        with pytest.raises((TimeoutError, RuntimeError)): call()
    timeout = min(grace, 1.0) if action in {'pico_billing', 'edu_ledger', 'direct_edu'} else .5 if action == 'close' else 1.0
    count = {'edu_ledger': 2, 'direct_edu': 3}.get(action, 1) if mode == 'bounded' else 1
    assert calls == ([] if mode == 'expired' else [timeout] * count)
def test_review_quiesce_rejects_late_close(env, cfg, monkeypatch):
    adapter = env.client.lifecycle('conv', cfg); now = [100.0]; adapter.release_by = 101.0
    monkeypatch.setattr(time, 'monotonic', lambda: now[0]); adapter.monitor.tasks = lambda conv: []
    def command(args, **kw):
        close = json.loads(kw['input'])['action'] == 'close_sandbox'
        if close: now[0] = 102.0
        return NS(returncode=0, stdout=json.dumps({'session': {'absent': True}} if close else {'containers': {}, 'workspace': {'idle': True}}))
    adapter.owner.run_command = command
    with pytest.raises(TimeoutError): stack._quiesce(adapter, 'conv', {'error_message': '', 'sandbox_session_ids': ['session']}, 101.0)
@pytest.mark.parametrize('action', ['tasks', 'run', 'events', 'post', 'pico_billing', 'edu_ledger'])
@pytest.mark.parametrize('authenticated', [False, True])
@pytest.mark.parametrize('cut', [-1, 0, 1, 2, 3, 4, 5, None])
def test_review_http_deadline(env, cfg, monkeypatch, action, authenticated, cut):
    now = [100.0]; calls = []; adapter = env.client.lifecycle('conv', cfg)
    monkeypatch.setattr(time, 'monotonic', lambda: now[0]); adapter.release_by = 101.0
    env.client.grace_s = 2
    if authenticated: env.client.token = 'synthetic-token'
    bodies = {'login': {'access_token': 'synthetic-edu'}, 'web-ticket': {'ticket': 'synthetic-ticket'}, 'edu-sso': {}, 'refresh': {'token': 'synthetic-token'},
              'tasks': {'tasks': []}, 'run': {'run': {}}, 'events': {'events': []}, 'cancel': {}, 'points': {'points': '0.3', 'phase': 'settled'}, 'wallet': {'balance': '1'}}
    def request(method, url, **kw):
        remaining = 101.0 - now[0]; assert remaining > 0 and 0 < kw['timeout'] <= remaining
        calls.append(url.rsplit('/', 1)[-1]); index = len(calls) - 1
        now[0] = 101.0 if index == cut else now[0] + .1
        return httpx.Response(401 if authenticated and index == 0 else 200, json=bodies[calls[-1]], request=httpx.Request(method, url))
    monkeypatch.setattr(env.client.http, 'request', request)
    if cut == -1: now[0] = 101.0
    call = (lambda: adapter.monitor.post(adapter.monitor.base + '/v1/runs/run/cancel', timeout=5)) if action == 'post' else lambda: getattr(env.client if action in {'pico_billing', 'edu_ledger'} else adapter.monitor, action)('run')
    expected = 6 if authenticated else 5
    if cut is None or cut >= expected: call()
    else:
        with pytest.raises(TimeoutError): call()
    assert len(calls) == (expected if cut is None else min(expected, cut + 1))
@pytest.mark.parametrize('kind', ['search', 'api', 'image', 'llm', 'rerank', None])
@pytest.mark.parametrize('change', [{}, {'estimated': True}, {'points': None}])
@pytest.mark.parametrize('direct', [False, True])
def test_review_billing_kind(env, kind, change, direct):
    env.events[0].update(tokens_unknown=True, **change)
    if kind is not None: env.events[0]['kind'] = kind
    expected = {'points': '0.3', 'tokens_unknown': False} if kind in {'search', 'api', 'image'} and not change else {'points': None, 'tokens_unknown': True}
    if not direct: assert env.client.pico_billing('run') == {**expected, 'pico_events': env.events, 'pico_event_ids': ['event-a', 'event-b']}
    assert env.client.edu_ledger('run') == expected
@pytest.mark.parametrize('mode', ['clears', 'containers', 'locks', 'busy', 'late'])
def test_review_residual_grace(live, cfg, env, monkeypatch, mode):
    now = [100.0]; samples = []; queries = []; env.status = 'running'
    monkeypatch.setattr(time, 'monotonic', lambda: now[0]); original = env.client.http.request
    def request(method, url, **kw):
        assert 0 < kw['timeout'] <= 2.5 - (now[0] - 100)
        if '/v1/runs/' in url: queries.append(now[0])
        return original(method, url, **kw)
    monkeypatch.setattr(env.client.http, 'request', request)
    def sleep(seconds): now[0] += seconds; env.status = 'cancelled'
    def command(args, **kw):
        assert json.loads(kw['input'])['action'] == 'residuals'; assert kw['timeout'] == 102.5 - now[0]
        samples.append(now[0]); index = len(samples)
        if mode == 'late': now[0] = 103.0
        body = {'residual_containers_after_stop': int(mode == 'containers' or mode == 'clears' and index == 1),
                'residual_locks_after_stop': int(mode == 'locks' or mode == 'clears' and index == 2),
                'workspace_idle': not (mode == 'busy' or mode == 'clears' and index == 3)}
        return NS(returncode=0, stdout=json.dumps(body))
    check = live.make_residual_checker(cfg, **{**env.options, 'grace_s': 2.5, 'sleep_fn': sleep, 'subprocess_run': command})
    if mode == 'late':
        with pytest.raises(TimeoutError): check('conv', 'run', cfg)
    else:
        result = check('conv', 'run', cfg)
        assert result == {'residual_containers_after_stop': int(mode == 'containers'),
            'residual_locks_after_stop': int(mode == 'locks'), 'workspace_idle': mode != 'busy'}
        assert len(samples) == 4
    assert queries == [100.0, 100.5] and all(at < 102.5 for at in samples)


@pytest.mark.parametrize("mixed", [False, True])
def test_zero_export_events_need_no_debit(env, mixed):
    env.events[0].update(points="0.000", tokens_unknown=True)
    if not mixed: env.events[1].update(points="0.000", tokens_unknown=True)
    env.points = "0.2" if mixed else "0.000"
    env.rows = [{"pico_event_id": "event-b", "points": "0.2"}] if mixed else []
    assert Decimal(env.client.pico_billing("run", status="failed")["points"]) == Decimal(env.points)
    debit = env.client.edu_ledger("run")
    assert not debit["tokens_unknown"] and Decimal(debit["points"]) == Decimal(env.points)


def test_failed_export_zero_is_authoritative_over_teacher_view(env):
    env.events = [{**event, 'points': '0.000', 'tokens_unknown': True} for event in env.events]
    env.points, env.phase, env.rows = None, 'pending', []
    assert env.client.pico_billing('run', status='failed')['points'] == '0.000'
    assert env.client.edu_ledger('run') == {'points': '0', 'tokens_unknown': False}


def test_failed_tool_probe_needs_no_debit(failed_tool_probe, env):
    env.events, _ = failed_tool_probe
    env.points, env.rows = '0.000', []
    bill = env.client.pico_billing('run', status='failed')
    debit = env.client.edu_ledger('run')
    assert (bill['points'], debit['points']) == ('0.000', '0')
    assert [c.get('action') for c in env.commands] == ['usage_events', None, 'usage_events']


@pytest.mark.parametrize('direct', [False, True])
@pytest.mark.parametrize('sandbox_row', [
    None,
    {'pico_event_id': 'sb-free', 'points': None},
    {'pico_event_id': 'sb-free', 'points': '0'},
])
def test_free_sandbox_reconciles_as_zero_with_paid_llm(env, direct, sandbox_row):
    env.events = [
        {'id': 'llm-1', 'kind': 'llm', 'points': '0.3',
         'tokens_unknown': False, 'estimated': False},
        {'id': 'sb-free', 'kind': 'sandbox', 'points': None,
         'tokens_unknown': True, 'estimated': False},
    ]
    env.points = '0.3'
    env.phase = 'settled'
    env.rows = [{'pico_event_id': 'llm-1', 'points': '0.3'}] + (
        [sandbox_row] if sandbox_row is not None else []
    )
    if not direct:
        assert env.client.pico_billing('run') == {
            'pico_events': env.events,
            'points': '0.3', 'tokens_unknown': False, 'pico_event_ids': ['llm-1', 'sb-free'],
        }
    assert env.client.edu_ledger('run') == {'points': '0.3', 'tokens_unknown': False}


@pytest.mark.parametrize('direct', [False, True])
@pytest.mark.parametrize('tokens_unknown', [False, True])
def test_estimated_sandbox_stays_unknown(env, direct, tokens_unknown):
    env.events = [
        {'id': 'llm-1', 'kind': 'llm', 'points': '0.3',
         'tokens_unknown': False, 'estimated': False},
        {'id': 'sb-est', 'kind': 'sandbox', 'points': None,
         'tokens_unknown': tokens_unknown, 'estimated': True},
    ]
    env.points = '0.3'
    env.rows = [{'pico_event_id': 'llm-1', 'points': '0.3'}]
    if not direct:
        assert env.client.pico_billing('run') == {
            'pico_events': env.events,
            'points': None, 'tokens_unknown': True, 'pico_event_ids': ['llm-1', 'sb-est'],
        }
    assert env.client.edu_ledger('run') == {'points': None, 'tokens_unknown': True}


@pytest.mark.parametrize('rows,expected', [
    ([{'pico_event_id': 'llm-1', 'points': '0.2'}, {'pico_event_id': 'sb-paid', 'points': '0.1'}],
     {'points': '0.3', 'tokens_unknown': False}),
    ([{'pico_event_id': 'llm-1', 'points': '0.2'}],
     {'points': None, 'tokens_unknown': True}),
    ([{'pico_event_id': 'llm-1', 'points': '0.2'}, {'pico_event_id': 'sb-paid', 'points': None}],
     {'points': None, 'tokens_unknown': True}),
])
def test_paid_sandbox_must_be_billed_and_in_ledger(env, rows, expected):
    env.events = [
        {'id': 'llm-1', 'kind': 'llm', 'points': '0.2',
         'tokens_unknown': False, 'estimated': False},
        {'id': 'sb-paid', 'kind': 'sandbox', 'points': '0.1',
         'tokens_unknown': False, 'estimated': False},
    ]
    env.points = '0.3'
    env.rows = rows
    assert env.client.pico_billing('run') == {
        'pico_events': env.events,
        'points': '0.3', 'tokens_unknown': False, 'pico_event_ids': ['llm-1', 'sb-paid'],
    }
    if expected['tokens_unknown']:
        expected = {**expected, 'edu_rows': rows}
    assert env.client.edu_ledger('run') == expected


@pytest.mark.parametrize('points', ['0.1', '0'])
@pytest.mark.parametrize('direct', [False, True])
def test_priced_sandbox_with_tokens_unknown_stays_unknown(env, points, direct):
    env.events = [
        {'id': 'sb-paid', 'kind': 'sandbox', 'points': points,
         'tokens_unknown': True, 'estimated': False},
    ]
    env.points = points
    env.rows = [{'pico_event_id': 'sb-paid', 'points': points}]
    if not direct:
        assert env.client.pico_billing('run') == {
            'pico_events': env.events,
            'points': None, 'tokens_unknown': True, 'pico_event_ids': ['sb-paid'],
        }
    assert env.client.edu_ledger('run') == {'points': None, 'tokens_unknown': True}


def test_free_sandbox_unexpected_edu_debit_exposes_mismatch(env):
    env.events = [
        {'id': 'llm-1', 'kind': 'llm', 'points': '0.2',
         'tokens_unknown': False, 'estimated': False},
        {'id': 'sb-free', 'kind': 'sandbox', 'points': None,
         'tokens_unknown': True, 'estimated': False},
    ]
    env.points = '0.2'
    env.rows = [
        {'pico_event_id': 'llm-1', 'points': '0.2'},
        {'pico_event_id': 'sb-free', 'points': '0.1'},
    ]
    assert env.client.pico_billing('run')['points'] == '0.2'
    assert env.client.edu_ledger('run') == {'points': '0.3', 'tokens_unknown': False}


@pytest.mark.parametrize('rows', [
    [],
    [{'pico_event_id': 'sb-free', 'points': '0'}],
    [{'pico_event_id': 'llm-1', 'points': None}],
    [{'pico_event_id': 'llm-1', 'points': '0.2'}, {'pico_event_id': 'foreign', 'points': '0'}],
    [{'pico_event_id': 'llm-1', 'points': '0.2'}, {'pico_event_id': 'llm-1', 'points': None}],
])
def test_free_sandbox_still_rejects_missing_paid_null_or_foreign_rows(env, rows):
    env.events = [
        {'id': 'llm-1', 'kind': 'llm', 'points': '0.2',
         'tokens_unknown': False, 'estimated': False},
        {'id': 'sb-free', 'kind': 'sandbox', 'points': None,
         'tokens_unknown': True, 'estimated': False},
    ]
    env.points = '0.2'
    env.rows = rows
    assert env.client.pico_billing('run')['points'] == '0.2'
    assert env.client.edu_ledger('run') == {
        'points': None, 'tokens_unknown': True, 'edu_rows': env.rows,
    }


@pytest.mark.parametrize('kind', ['llm', 'search', 'api', 'image', 'rerank'])
def test_non_sandbox_none_points_stays_unknown(env, kind):
    env.events = [
        {'id': 'ev-1', 'kind': kind, 'points': None,
         'tokens_unknown': False, 'estimated': False},
    ]
    env.points = '0'
    env.rows = []
    assert env.client.pico_billing('run')['tokens_unknown']
    assert env.client.edu_ledger('run') == {'points': None, 'tokens_unknown': True}


@pytest.mark.parametrize('rows', [
    [],
    [{'pico_event_id': 'sb-free', 'points': None}],
    [{'pico_event_id': 'sb-free', 'points': '0'}],
])
def test_only_free_sandbox_settled_zero(env, rows):
    env.events = [
        {'id': 'sb-free', 'kind': 'sandbox', 'points': None,
         'tokens_unknown': True, 'estimated': False},
    ]
    env.points = '0'
    env.phase = 'settled'
    env.rows = rows
    assert env.client.pico_billing('run') == {
        'pico_events': env.events,
        'points': '0', 'tokens_unknown': False, 'pico_event_ids': ['sb-free'],
    }
    assert env.client.edu_ledger('run') == {'points': '0', 'tokens_unknown': False}


@pytest.mark.parametrize('points,phase', [('0.1', 'settled'), ('0', 'pending'), (None, 'settled')])
def test_only_free_sandbox_rejects_unsettled_or_nonzero_points_view(env, points, phase):
    env.events = [
        {'id': 'sb-free', 'kind': 'sandbox', 'points': None,
         'tokens_unknown': True, 'estimated': False},
    ]
    env.points, env.phase = points, phase
    if phase == 'settled' and points is not None:
        assert env.client.pico_billing('run') == {
            'pico_events': env.events,
            'points': '0', 'tokens_unknown': False, 'pico_event_ids': ['sb-free'],
        }
    else:
        assert env.client.pico_billing('run') == {
            'pico_events': env.events,
            'points': None, 'tokens_unknown': True, 'pico_event_ids': ['sb-free'],
        }


def test_duplicate_raw_event_id_and_ledger_row_fail_closed(env):
    env.events = [dict(env.events[0]), {**env.events[1], 'id': env.events[0]['id']}]
    with pytest.raises(ValueError, match='duplicate'):
        env.client.pico_billing('run')
    env.events = [
        {'id': 'event-a', 'points': '0.1', 'tokens_unknown': False, 'estimated': False},
        {'id': 'event-b', 'points': '0.2', 'tokens_unknown': False, 'estimated': False},
    ]
    env.rows = [
        {'pico_event_id': 'event-a', 'points': '0.1'},
        {'pico_event_id': 'event-a', 'points': '0.1'},
        {'pico_event_id': 'event-b', 'points': '0.2'},
    ]
    assert env.client.edu_ledger('run') == {
        'points': None, 'tokens_unknown': True, 'edu_rows': env.rows,
    }
    assert len(env.client.raw_rows['run']) == 3


def test_nonfinite_ledger_points_fail_closed(env):
    env.events = [{'id': 'event-a', 'points': '0.1', 'tokens_unknown': False, 'estimated': False}]
    env.rows = [{'pico_event_id': 'event-a', 'points': 'NaN'}]
    assert env.client.edu_ledger('run') == {
        'points': None, 'tokens_unknown': True, 'edu_rows': env.rows,
    }


def test_run_events_uses_shared_deadline_and_validates_shape(env):
    events = env.client.run_events('run')
    assert events == [{'type': 'sandbox.session', 'payload': {'session_id': 'session'}}]
    assert env.calls[-1].url.path.endswith('/v1/runs/run/events')
    env.client.release_by = 99.0
    with pytest.raises(TimeoutError):
        env.client.run_events('run')


def test_empty_stop_uses_both_probes(env):
    env.events, env.rows, env.points, env.phase = [], [], None, 'pending'
    assert env.client.pico_billing('run', status='cancelled')['points'] == '0'
    assert env.client.edu_ledger('run')['points'] == '0'
    assert env.commands[-2]['pico_event_ids'] == []


def test_empty_stop_ledger_failure_is_unknown(env):
    env.events, env.points, env.phase = [], None, 'pending'
    env.client.pico_billing('run', status='cancelled')
    env.fail = 'exit'
    with pytest.raises(RuntimeError):
        env.client.edu_ledger('run')
    assert 'run' not in env.client.raw_rows


@pytest.mark.parametrize('status', ['stopped', 'cancelled', 'paused', 'failed'])
@pytest.mark.parametrize('points', ['0', '1'])
def test_settled_requires_usage(env, status, points):
    env.events, env.points = [], points
    bill = env.client.pico_billing('run', status=status)
    assert bill['tokens_unknown']
    assert env.client.edu_ledger('run')['tokens_unknown']


@pytest.mark.parametrize('duplicate', [False, True])
def test_current_irregular_debits_are_archived(env, duplicate):
    first = {'pico_event_id': 'event-a', 'points': '0.1'}
    env.rows = [first, first, {'pico_event_id': 'event-b', 'points': '0.2'}] if duplicate else [first]
    client = env.client
    row = edu.collect_case_billing(
        {'id': 'E5'}, ['run'], {'run': 'cancelled'}, pico_billing_fn=client.pico_billing,
        edu_ledger_fn=client.edu_ledger, raw_events_fn=client.raw_events.get,
        raw_rows_fn=client.raw_rows.get)['runs'][0]
    assert row['edu_points'] == 'unknown' and row['edu_rows'] == env.rows
    assert not row['raw_reconciliation']['ok']
    assert ('duplicate' if duplicate else 'missing edu row') in row['raw_reconciliation']['error']


@pytest.mark.parametrize('last', ['missing', 'duplicate', 'empty', 'no_read'])
@pytest.mark.parametrize('failure,reason', [
    ('timeout', 'TimeoutError'), ('late', 'TimeoutError'),
    ('exit', 'RuntimeError'), ('missing_fields', 'ValueError'),
])
def test_ledger_poll_failure_retains_only_this_attempt(env, last, failure, reason):
    client = env.client
    client.edu_ledger('run')  # A previous invocation has a complete matching ledger.
    first = {'pico_event_id': 'event-a', 'points': '0.1'}
    expected = {'missing': [first], 'duplicate': [first, first], 'empty': [], 'no_read': None}[last]
    replies = [] if expected is None else [[{'pico_event_id': 'event-b', 'points': '0.2'}], expected]
    original = client.run_command
    client.poll_interval_s = 0.4

    def command(args, **kw):
        if args != client.ledger_cmd:
            return original(args, **kw)
        if replies:
            env.rows = replies.pop(0)
        elif failure == 'timeout':
            raise subprocess.TimeoutExpired('synthetic-secret', kw['timeout'])
        elif failure == 'late':
            client.sleep(kw['timeout'])
            env.rows = None  # A matching response arriving at the deadline must be rejected.
        elif failure == 'missing_fields':
            env.rows = [{}]
        else:
            env.fail = 'exit'
        return original(args, **kw)

    client.run_command = command
    errors = []
    row, = edu.collect_case_billing(
        {'id': 'E5'}, ['run'], {'run': 'cancelled'}, pico_billing_fn=client.pico_billing,
        edu_ledger_fn=client.edu_ledger, raw_events_fn=client.raw_events.get,
        raw_rows_fn=client.raw_rows.get, errors=errors)['runs']
    assert row['edu_rows'] == expected
    assert row['edu_points'] == 'unknown' and not row['raw_reconciliation']['ok']
    if last == 'duplicate':
        assert 'duplicate edu row event-a' in row['raw_reconciliation']['error']
        assert not errors  # A duplicate is conclusive even while another debit is missing.
    else:
        assert errors == [f'run:edu:{reason}']


def stopped_bill(client):
    return edu.collect_case_billing(
        {'id': 'E5'}, ['run'], {'run': 'cancelled'}, pico_billing_fn=client.pico_billing,
        edu_ledger_fn=client.edu_ledger, raw_events_fn=client.raw_events.get,
        raw_rows_fn=client.raw_rows.get)['runs'][0]


@pytest.mark.parametrize('initial', [0, 1])
@pytest.mark.parametrize('paid', [False, True])
def test_late_event_recollects_both_ledgers(env, monkeypatch, initial, paid):
    import sys

    import pico_deep_eval_adapters as adapter

    events = env.events
    env.events = events[:initial]
    if not initial:
        env.points, env.phase = None, 'pending'
    queried = []

    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, sql, params):
            queried.append(params[1])
            return self
        def fetchall(self):
            return [(e['id'], e['points']) for e in (events if paid else events[:initial])
                    if e['id'] in queried[-1]]

    monkeypatch.setitem(sys.modules, 'psycopg', NS(connect=lambda *a, **kw: Connection()))
    monkeypatch.setenv('PICO_DEEP_EVAL_EDU_DSN', 'synthetic-dsn')
    monkeypatch.setattr(adapter, 'probe', lambda r: {'events': env.events})
    original = env.client.run_command

    def command(args, **kw):
        if args != env.client.ledger_cmd:
            return original(args, **kw)
        env.events, env.points, env.phase = events, '0.3', 'settled'
        return NS(returncode=0, stdout=json.dumps(adapter.ledger(json.loads(kw['input']))))

    env.client.run_command = command
    row = stopped_bill(env.client)
    assert row['raw_reconciliation']['ok'] is (True if paid else None)
    assert row['pico_events'] == events and row['pico_points'] == '0.3'
    assert row['edu_points'] == ('0.3' if paid else 'unchecked')
    assert queried == [[e['id'] for e in events[:initial]], ['event-a', 'event-b']]


def test_unknown_usage_keeps_this_poll_events(env):
    env.events[0]['tokens_unknown'] = True
    row = stopped_bill(env.client)
    assert row['pico_points'] == 'unknown' and not row['raw_reconciliation']['ok']
    assert row['pico_events'] == env.events


def test_changing_events_do_not_reset_ledger_deadline(env):
    original = env.client.run_command
    attempts = []

    def command(args, **kw):
        if args != env.client.ledger_cmd:
            return original(args, **kw)
        attempts.append(kw['timeout'])
        env.events.append(dict(env.events[0], id=f'new-{len(attempts)}'))
        return NS(returncode=0, stdout='{"rows": []}')

    env.client.run_command = command
    row = stopped_bill(env.client)
    assert row['edu_points'] == 'unchecked' and row['raw_reconciliation']['ok'] is None
    assert attempts == [1, .5]


def test_late_event_retained_if_new_ledger_query_times_out(env):
    original = env.client.run_command
    events, env.events = env.events, []
    env.phase, env.points = 'pending', None

    def command(args, **kw):
        if args != env.client.ledger_cmd:
            return original(args, **kw)
        if not env.events:
            env.events, env.points, env.phase = events, '0.3', 'settled'
            return NS(returncode=0, stdout='{"rows": []}')
        raise subprocess.TimeoutExpired('synthetic-secret', kw['timeout'])

    env.client.run_command = command
    row = stopped_bill(env.client)
    assert row['edu_points'] == 'unchecked' and row['raw_reconciliation']['ok'] is None
    assert row['pico_events'] == events and row['pico_points'] == '0.3'


@pytest.mark.parametrize('phase,points', [('pending', None), ('settled', '1.2')])
def test_failed_empty_usage_is_unknown(env, phase, points):
    env.events, env.phase, env.points = [], phase, points
    client = env.client
    row, = edu.collect_case_billing(
        {'id': 'E5'}, ['run'], {'run': 'failed'}, pico_billing_fn=client.pico_billing,
        edu_ledger_fn=client.edu_ledger, raw_rows_fn=client.raw_rows.get)['runs']
    assert row['pico_points'] == 'unknown' and row['pico_events'] == []
    assert not row['raw_reconciliation']['ok']


@pytest.mark.parametrize('outcome', ['paid', 'partial', 'timeout', 'unsettled'])
def test_poll_keeps_rows_across_new_usage(env, outcome):
    client = env.client
    client.poll_interval_s = .25
    events, env.events = env.events, env.events[:1]
    first, second = [{'pico_event_id': e['id'], 'points': e['points']} for e in events]
    original = client.run_command
    queries = []

    def command(args, **kw):
        if args != client.ledger_cmd:
            return original(args, **kw)
        ids = json.loads(kw['input'])['pico_event_ids']
        queries.append(ids)
        # main's ledger returns rows for the requested IDs even if usage has grown.
        env.events = events
        if outcome == 'unsettled':
            env.phase, env.points = 'pending', None
        if len(queries) > 1 and outcome == 'timeout':
            raise subprocess.TimeoutExpired('synthetic-secret', kw['timeout'])
        rows = [first, second] if outcome == 'paid' and len(queries) > 2 else [first]
        return NS(returncode=0, stdout=json.dumps({'rows': rows}))

    client.run_command = command
    row = stopped_bill(client)
    assert row['pico_events'] == events
    assert queries[0] == ['event-a']
    if outcome != 'unsettled':
        assert queries[1:] and all(q == ['event-a', 'event-b'] for q in queries[1:])
    if outcome == 'paid':
        assert row['edu_rows'] == [first, second] and row['raw_reconciliation']['ok']
        assert row['pico_points'] == row['edu_points'] == '0.3'
    else:
        assert row['edu_rows'] == [first] and row['edu_points'] == 'unchecked'
        assert row['raw_reconciliation']['ok'] is None
        assert '超时' in row['raw_reconciliation']['reason']


@pytest.mark.parametrize('outcome,match,unchecked', [
    ('duplicate', 'false', 0), ('http_timeout', 'unchecked', 1),
])
def test_new_usage_e8_and_report(env, tmp_path, outcome, match, unchecked):
    import csv

    import pico_deep_eval_report as report
    from test_pico_deep_eval_edu import rows
    from test_pico_deep_eval_report import add

    client = env.client
    events, env.events = env.events, env.events[:1]
    first, second = [{'pico_event_id': e['id'], 'points': e['points']} for e in events]
    original = client.run_command

    def command(args, **kw):
        result = original(args, **kw)
        if args == client.ledger_cmd and env.events != events:
            env.events = events
            if outcome == 'duplicate':
                env.rows = [first, first, second]
        return result

    def on_request(request):
        if (outcome == 'http_timeout' and env.events == events
                and request.url.path.endswith('/v1/usage/points')):
            raise httpx.ReadTimeout('synthetic-secret')

    client.run_command = command
    client.http.event_hooks['request'].append(on_request)
    row = stopped_bill(client)
    assert row['pico_events'] == events
    folder = add(tmp_path, 'E5', 'E', bills={'runs': [row]}, run_ids=['run'])
    evidence = {}
    edu.reconcile_e_batch(folder.parents[2], rows()[:-1], tmp_path, evidence)
    with (tmp_path / 'reconciliation.csv').open() as stream:
        stopped, = [r for r in csv.DictReader(stream) if r['run_id'] == 'run']
    assert evidence['reconciliation_error'] == 1
    assert (stopped['match'], report.summarize_archive(tmp_path)['unchecked_count']) == (
        match, unchecked)
    if outcome == 'duplicate':
        assert row['edu_rows'] == [first, first, second]
        assert 'duplicate edu row event-a' in row['raw_reconciliation']['error']
    else:
        assert row['edu_rows'] == [first] and row['edu_points'] == 'unchecked'
        assert row['raw_reconciliation']['ok'] is None


def test_usage_recheck_timeout_cannot_confirm_previous_snapshot(env):
    original = env.client.run_command
    def command(args, **kw):
        if args == env.client.probe_cmd and any('pico_event_ids' in item for item in env.commands):
            raise subprocess.TimeoutExpired('synthetic-secret', kw['timeout'])
        return original(args, **kw)
    env.client.run_command = command
    row = stopped_bill(env.client)
    assert len(row['edu_rows']) == 2
    assert row['edu_points'] == 'unknown' and not row['raw_reconciliation']['ok']
