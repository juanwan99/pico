"""B1-3a contracts: offline operations, real hidden graders, no model traffic."""
import importlib
import json
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest
import test_pico_deep_eval_runner as base
from docx import Document
from openpyxl import Workbook

at, doc, driver, offline = base.at, base.doc, base.driver, base.offline
@pytest.fixture
def special(): return importlib.import_module('pico_deep_eval_special')
@pytest.fixture
def harness(special, driver, offline, monkeypatch, tmp_path):
    checks = driver._module('special_checkers', 'testdata/deep-eval/checkers.py')
    class Ops(special.StackOps):
        def __init__(self):
            super().__init__({'stack': 'offline', 'base': 'http://127.0.0.1:18800'})
            self.original = {'Config': {'Env': ['KEEP=original']}, 'HostConfig': {'NetworkMode': 'host'}}
            self.env, self.calls, self.healths, self.fail_restore = ['KEEP=original'], [], 0, False
            self.active = False
        def _inspect(self): return self.original
        def _replace(self, config):
            assert not self.active or config['Config']['Env'] == ['KEEP=original']
            self.active = config['Config']['Env'] != ['KEEP=original']
            self.calls.append(config['Config']['Env']); self.env = config['Config']['Env']
            if self.fail_restore and self.env == ['KEEP=original']: raise OSError('restore failed')
        def health(self): self.healths += 1
        def read_file(self, client, conv, name): return self.files[Path(name).name]
    ops = Ops(); ops.files = {}
    d = Document(); d.add_paragraph('匿名中间成果'); d.save(tmp_path / 'progress.docx')
    w = Workbook(); w.active.append(['匿名预算', 100]); w.active['B2'] = '=B1+1'; w.save(tmp_path / 'progress.xlsx')
    ops.files = {p.name: p.read_bytes() for p in tmp_path.glob('progress.*')}
    original = offline.factory; grades, prompts, states = [], [], []
    class Server:
        server_address = ('127.0.0.1', 18807)
        def serve_forever(self): pass
        def shutdown(self): pass
        def server_close(self): pass
    def relay(host, port, target, state, log):
        assert host == '127.0.0.1' and port == 0 and target == 'http://127.0.0.1:3000'
        ops.state, ops.log = Path(state), Path(log); return Server()
    monkeypatch.setattr(special.fault, 'make_server', relay)
    def factory(case, uid):
        c = original(case, uid); c.status = 'succeeded' if case['id'].endswith('RECOVER') or case['id'] in {'CAP1', 'CAP2'} else 'failed'
        c.status = case.get('run_status', c.status)
        c.events_list = list(case.get('events', [])); c.run = lambda rid: {'id': rid, 'status': c.status, 'error': '请稍后续做' if c.status == 'failed' else ''}
        c.events = lambda rid: c.events_list
        c.artifacts = lambda conv: []  # Intermediate files have never been delivered.
        c.workspace = lambda conv: {'idle': True, 'files': [{'path': 'outputs/' + n, 'delivery_sha256': driver.hashlib.sha256(raw).hexdigest()} for n, raw in ops.files.items()]}
        def chat(conv, text, **kw):
            c.n += 1; prompts.append(text)
            if case.get('fault_config'):
                state = json.loads(ops.state.read_text()); states.append(state)
                rows = [{'action': 'forward'}, *[{'action': 'inject_' + state['mode']} for _ in range(case.get('injections', 2))], {'action': 'inject_other'}]
                ops.log.write_text('\n'.join(json.dumps(r) for r in rows) + '\n')
            if case.get('stream_error'): raise httpx.ReadError('stream interrupted')
            return ('请稍后续做', case.get('chat_elapsed', .01))
        c.chat = chat; c.billing = lambda rid, **kw: {'points': case.get('points', '0')}
        def grade(case, out, truth, evidence, deadline):
            result = checks.grade_case(case, out, truth, evidence); grades.append(result); return {'ok': True} if case.get('merge_only') else result
        c.grade = grade
        if hasattr(ops, 'configure_client'): ops.configure_client(c)
        return c
    factory.snapshot = original.snapshot
    def run(cases):
        return driver.run_plan(cases, driver.cli.load_cases()['meta'], tmp_path / 'archive', factory=factory, ops=ops, clock=lambda: at('22:00'), mem_reader=lambda: 16384)
    return NS(ops=ops, run=run, states=states, grades=grades, prompts=prompts)
def case(doc, cid, **kw): return {**next(c for c in doc['cases'] if c['id'] == cid), **kw}
def event(kind, **payload): return {'type': kind, 'payload': payload}
def evidence(report): return json.loads(next(Path(report['archive']).glob('runs/*/*/evidence.json')).read_text())
@pytest.mark.parametrize('hit', [True, False])
def test_cap1(harness, doc, hit):
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=[event('run.status', code='wall.stop')] if hit else [])])
    assert report['ok'] is hit; e = evidence(report)
    assert dict(v.split('=', 1) for v in harness.ops.calls[0]) == {'KEEP': 'original', **case(doc, 'CAP1')['cap_env']}
    assert harness.ops.env == ['KEEP=original'] and harness.ops.healths == 2
    if hit: assert (e['status'], e['stop_reason'], e['error_code'], e['elapsed_seconds']) == ('paused', 'wall.stop', 'wall.stop', 300)
    else: assert e['status'] == 'succeeded'
@pytest.mark.parametrize('events', [[event('run.status', code='spend.stop'), event('run.spend', millipoints=49000)], [event('run.spend', millipoints=50000)], [event('run.status', code='spend.stop')]])
def test_cap2(harness, doc, events):
    report = harness.run([case(doc, 'CAP2', events=events, points='50')]); assert report['ok']
    assert harness.prompts == [json.loads((Path(__file__).parents[2] / 'testdata/pico-ruler/R04.json').read_text())['turns'][0]['prompt']]
    assert 'PICO_RUN_MAX_MILLIPOINTS=50000' in harness.ops.calls[0]
    e = evidence(report); assert e['status'] == 'paused' and 0 < e['billed_millipoints'] <= 50000
@pytest.mark.parametrize('points,count,ok', [('0', 3, True), ('1', 3, False), ('0', 2, False)])
def test_cap3(harness, doc, points, count, ok):
    events = [event('run.resume', reason='upstream') for _ in range(count)] + [event('run.resume', reason='api.restart')]
    report = harness.run([case(doc, 'CAP3', events=events, points=points)])
    assert report['ok'] is ok; assert evidence(report)['auto_continue_count'] == count
    assert harness.states[0]['reset_token'].startswith('CAP3-')
    assert harness.states[0] == {**case(doc, 'CAP3')['fault_config'], 'reset_token': harness.states[0]['reset_token']}
@pytest.mark.parametrize('number', [1, 2, 3])
@pytest.mark.parametrize('outcome', ['RECOVER', 'EXHAUST'])
@pytest.mark.parametrize('injections', [0, 1, 2])
def test_faults(harness, doc, number, outcome, injections):
    cid = f'DF{number}_{outcome}'; report = harness.run([case(doc, cid, injections=injections)])
    assert report['ok'] is (injections >= (2 if outcome == 'RECOVER' else 1))
    e = evidence(report); assert e['fault_injected_count'] == injections and e['fault_mode'] == case(doc, cid)['fault_config']['mode']
    if outcome == 'RECOVER': assert e['recovered'] is (injections >= 2)
    assert harness.states[0]['skip_first'] == 5 and harness.states[0]['match_any_model'] is True
    assert harness.states[0] == {**case(doc, cid)['fault_config'], 'reset_token': harness.states[0]['reset_token']}
    assert json.loads(harness.ops.state.read_text()) == {'mode': 'off', 'reset_token': 'off-' + harness.states[0]['reset_token'].removeprefix(cid + '-')}
    assert harness.ops.env == ['KEEP=original'] and harness.ops.healths == 2

def test_serial_unique_tokens_restore_and_stop(harness, doc, offline):
    selected = case(doc, 'DF1_EXHAUST', rounds=3, group='N', concurrency=99)
    assert harness.run([selected])['ok']; assert len({s['reset_token'] for s in harness.states}) == 3
    assert all(s['reset_token'].startswith('DF1_EXHAUST-') for s in harness.states)
    assert len(harness.ops.calls) == 6 and harness.ops.healths == 6
    harness.ops.fail_restore = True; before = len(offline.clients)
    assert not harness.run([selected, case(doc, 'CAP1')])['ok']; assert len(offline.clients) == before + 1

@pytest.mark.parametrize('outcome,statuses', [('pass', {'succeeded'}), ('pause_or_fail_clean', {'paused', 'failed'}), ('fail_clean', {'failed'}), ('pass_or_fail_clean', {'succeeded', 'failed'})])
@pytest.mark.parametrize('status', ['succeeded', 'paused', 'failed'])
def test_outcome_merge(harness, doc, outcome, statuses, status):
    report = harness.run([case(doc, 'CAP1', expected_outcome=outcome, run_status=status, merge_only=True)])
    assert report['ok'] is (status in statuses)

@pytest.mark.parametrize('cid', ['XL_TTL', 'FB_CONC', *[f'E{i}' for i in range(1, 9)]])
def test_unsupported(driver, doc, cid):
    with pytest.raises(ValueError, match=cid): driver._supported(case(doc, cid))

def test_empty_fault_and_missing_progress(harness, doc):
    harness.ops.files.clear(); report = harness.run([case(doc, 'CAP3')]); assert not report['ok']
    assert harness.ops.env == ['KEEP=original'] and json.loads(harness.ops.state.read_text())['mode'] == 'off'

def test_ops_docker_scope_restore_and_health(special, monkeypatch):
    calls = []; config = {'Config': {'Env': ['KEEP=original']}, 'HostConfig': {'NetworkMode': 'host'}}
    def docker(method, path, **kw):
        calls.append((method, path, kw)); return config if path.endswith('/json') else {}
    ops = special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'}); monkeypatch.setattr(ops, '_docker', docker)
    original = ops._inspect(); ops._replace(original)
    assert all('ruler-offline-api' in p for _, p, _ in calls if not p.endswith('/create'))
    assert next(k['json'] for _, p, k in calls if p.endswith('/create')) == {**config['Config'], 'HostConfig': config['HostConfig']}
    monkeypatch.setattr(special.httpx, 'get', lambda url, **kw: httpx.Response(200, request=httpx.Request('GET', url)))
    ops.health()
    with pytest.raises(ValueError): special.StackOps({'stack': '../pico-api', 'base': 'http://127.0.0.1:18765'})

@pytest.mark.parametrize('failure', ['apply', 'restore_health', 'stream'])
def test_failure_restores_and_preserves(harness, doc, offline, monkeypatch, failure):
    original = harness.ops._replace
    if failure == 'apply':
        def replace(config):
            if config['Config']['Env'] != ['KEEP=original']: raise OSError('apply failed')
            original(config)
        monkeypatch.setattr(harness.ops, '_replace', replace)
    if failure == 'restore_health':
        def health():
            if harness.ops.env == ['KEEP=original']: raise OSError('restore health failed')
        monkeypatch.setattr(harness.ops, 'health', health)
    report = harness.run([case(doc, 'DF1_EXHAUST', stream_error=failure == 'stream'), case(doc, 'CAP1')])
    assert not report['ok'] and harness.ops.env == ['KEEP=original']
    if failure == 'restore_health': assert len(offline.clients) == 1
    if failure == 'stream':
        out = next(Path(report['archive']).glob('runs/DF1_EXHAUST/*'))
        assert (out / 'artifacts/progress.docx').read_bytes() == harness.ops.files['progress.docx']
    assert json.loads(harness.ops.state.read_text())['mode'] == 'off'

@pytest.mark.parametrize('cid,status', [('CAP2', 'succeeded'), ('DF1_RECOVER', 'failed'), ('DF2_EXHAUST', 'succeeded')])
def test_wrong_terminal_never_passes(harness, doc, cid, status):
    report = harness.run([case(doc, cid, run_status=status)])
    assert not report['ok']
    if cid.endswith('RECOVER'): assert evidence(report)['recovered'] is False

def test_workspace_file_probe(special, monkeypatch, capsys):
    from pico_orchestrator.true_pi import runner
    def get(url, **kw):
        assert url.endswith('/file') and kw['params'] == {'path': 'outputs/progress.docx'}
        assert kw['headers'] == {'x-pico-runner-token': 'synthetic'} and kw['trust_env'] is False
        return httpx.Response(200, request=httpx.Request('GET', url), content=b'synthetic')
    monkeypatch.setattr(special.httpx, 'get', get); monkeypatch.setattr(runner, 'runner_token', lambda: 'synthetic')
    monkeypatch.setattr(sys, 'argv', ['probe', 'own', 'conversation', 'outputs/progress.docx'])
    exec(special._READ_FILE, {})  # noqa: S102 — repository probe with offline HTTP
    assert capsys.readouterr().out == 'synthetic'

@pytest.mark.parametrize('status', [200, 204, 503])
def test_health_exact_200(special, monkeypatch, status):
    ticks = iter([0, 61]); monkeypatch.setattr(special, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(special.httpx, 'get', lambda url, **kw: httpx.Response(status, request=httpx.Request('GET', url)))
    ops = special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'})
    if status == 200: ops.health()
    else:
        with pytest.raises((RuntimeError, httpx.HTTPStatusError)): ops.health()

@pytest.mark.parametrize('cid', ['CAP1', 'CAP2', 'CAP3', *[f'DF{i}_{end}' for i in range(1, 4) for end in ('RECOVER', 'EXHAUST')]])
@pytest.mark.parametrize('delivery', [False, True])
def test_real_guard_final_snapshot(harness, driver, offline, doc, monkeypatch, cid, delivery):
    real_stack = driver._module('special_real_guard', 'scripts/pico_deep_eval_stack.py')
    monkeypatch.setattr(driver.stack, 'execution_guard', real_stack.execution_guard)
    requests = []
    def configure(c):
        def handle(request):
            requests.append((c.client.is_closed, request.url.path))
            if request.url.path == '/v1/artifacts':
                return httpx.Response(200, json={'artifacts': [{'id': 'doc', 'kind': 'docx'}] if delivery else []})
            assert request.url.path == '/v1/artifacts/doc/content'
            return httpx.Response(200, content=harness.ops.files['progress.docx'])
        c.base, c.headers = 'http://offline', {}
        c.client = httpx.Client(transport=httpx.MockTransport(handle))
        monitor = NS(base=c.base, headers=c.headers, client=httpx.Client(transport=httpx.MockTransport(handle)), tasks=c.tasks, run=c.run, events=c.events)
        for target in (c, monitor):
            target.artifacts = lambda conv, target=target: driver.lte.Pico.artifacts(target, conv)
            target.download = lambda aid, target=target: driver.lte.Pico.download(target, aid)
        c.monitor = monitor; c._workspace_key = lambda conv: 'offline'
        c.container_runs = lambda conv: {}; c.close_sandbox = lambda ids, deadline: {}
        billing, grade = c.billing, c.grade
        def bill(rid, **kw):
            assert c.client.is_closed and not monitor.client.is_closed
            c.bills.append((rid, kw['status'])); return billing(rid, **kw)
        def graded(*args):
            assert c.client.is_closed and not monitor.client.is_closed
            return grade(*args)
        c.billing, c.grade = bill, graded
    harness.ops.configure_client = configure
    events = [event('run.status', code='wall.stop')] if cid == 'CAP1' else [event('run.spend', millipoints=50000)] if cid == 'CAP2' else [event('run.resume', reason='upstream')] * 3
    report = harness.run([case(doc, cid, events=events, chat_elapsed=300, rounds=2)])
    assert report['ok'], evidence(report)['error_message']
    assert len(offline.clients) == len(harness.grades) == 2
    assert all(c.bills and c.client.is_closed and c.monitor.client.is_closed for c in offline.clients)
    assert (True, '/v1/artifacts') in requests
    assert ((True, '/v1/artifacts/doc/content') in requests) is delivery
    for out in Path(report['archive']).glob('runs/*/*'):
        assert json.loads((out / 'billing.json').read_text())
        assert (out / 'artifacts/progress.docx').read_bytes() == harness.ops.files['progress.docx']
        assert (out / 'artifacts/progress.xlsx').read_bytes() == harness.ops.files['progress.xlsx']

@pytest.fixture
def restart_harness(harness, tmp_path):
    ops = harness.ops; ops.restarts = []; ops.controls = NS()
    def configure(c):
        ctl = ops.controls = NS(client=c, first=threading.Event(), finished=threading.Event(), polls=0, count=0)
        c.status = 'running'; c.release_by = time.monotonic() + 5
        c.timeout_s = 5
        c.client.close = ctl.finished.set
        def tasks(conv):
            ctl.polls += 1
            return [{'latest_run': {'id': '1', 'status': c.status}}] if c.n else []
        c.tasks = tasks
        def chat(conv, text, **kw):
            c.n = 1
            assert (ctl.first if c.case.get('disconnect', True) else ctl.finished).wait(3)
            if c.case.get('disconnect', True):
                if c.case.get('http_status'):
                    raise httpx.HTTPStatusError('restart stream', request=httpx.Request('GET', 'http://offline'), response=httpx.Response(503))
                raise httpx.ReadError('restart stream')
            return ('已完成', .01)
        c.chat = chat
        c.workspace = lambda conv: {'idle': c.status != 'running', 'files': []}
    def restart(target):
        ctl = ops.controls; c = ctl.client
        assert target == c.case['restart_target'] and c.status == 'running'
        root = next(Path(ctl.archive).glob('*/runs/*/*'))
        for name, raw in ops.files.items():
            assert (root / 'artifacts' / name).read_bytes() == raw
        n = ctl.count + 1
        if n > 1: assert sum(e['payload'].get('reason') == 'api.restart' for e in c.events_list) >= n - 1
        ops.restarts.append(target); ctl.count = n; ctl.first.set()
    def health(target='pico-api'):
        ctl = ops.controls; c = ctl.client
        assert target == c.case['restart_target']
        if c.case.get('health_failure'): raise httpx.ConnectError('unhealthy restart')
        count = ctl.count
        if count >= c.case.get('end_after', c.case.get('restart_count', 1)):
            c.status = c.case.get('outcome', 'failed'); ctl.finished.set()
        else:
            if not c.case.get('no_resume'): c.events_list.append(event('run.resume', reason='api.restart'))
            c.events_list.append(event('run.resume', reason='api_restart'))
    def listing(client, conv):
        ctl = ops.controls
        ctl.archive = harness.archive
        return {'files': [{'path': 'outputs/' + n} for n in ops.files]}
    ops.configure_client = configure; ops.restart = restart; ops.health = health; ops.list_outputs = listing
    original = harness.run
    def run(cases):
        harness.archive = harness.root / 'archive'
        return original(cases)
    harness.root = tmp_path
    harness.run_restart = run
    return harness

@pytest.mark.parametrize('port', [18800, 18810, 18820])
@pytest.mark.parametrize('target,suffix,offset', [('pico-api', 'api', 0), ('pi-runner', 'runner', 2), ('sandbox-worker', 'sb', 1)])
def test_restart_ops_mapping(special, monkeypatch, port, target, suffix, offset):
    ops = special.StackOps({'stack': 'offline', 'base': f'http://127.0.0.1:{port}'})
    calls = []; urls = []
    monkeypatch.setattr(ops, '_docker', lambda *a, **kw: calls.append((a, kw)))
    def get(url, **kw):
        urls.append(url); return httpx.Response(503 if len(urls) == 1 else 200, request=httpx.Request('GET', url))
    monkeypatch.setattr(special.httpx, 'get', get)
    ops.restart(target); ops.health(target)
    assert calls == [(('POST', f'/containers/ruler-offline-{suffix}/restart'), {'params': {'t': 10}})]
    assert urls == [f'http://127.0.0.1:{port + offset}/health'] * 2
    for invalid in ('pico-pico-api-1', 'other', '../api'):
        with pytest.raises(ValueError): ops.restart(invalid)
        with pytest.raises(ValueError): ops.health(invalid)
    assert len(calls) == 1

def test_live_outputs_probe(special, monkeypatch, capsys):
    from pico_orchestrator.true_pi import runner
    def get(url, **kw):
        assert url.endswith('/outputs') and 'idle_only' not in kw.get('params', {})
        assert kw['headers'] == {'x-pico-runner-token': 'synthetic'}
        return httpx.Response(200, request=httpx.Request('GET', url), json={'files': [{'path': 'outputs/progress.xlsx'}]})
    monkeypatch.setattr(special.httpx, 'get', get); monkeypatch.setattr(runner, 'runner_token', lambda: 'synthetic')
    monkeypatch.setattr(sys, 'argv', ['probe', 'own', 'conversation'])
    def execute(args, **kw):
        assert args[:4] == ['docker', 'exec', 'ruler-offline-api', 'python']
        assert kw['timeout'] > 0
        exec(args[5], {})  # noqa: S102 — offline repository probe
        return capsys.readouterr().out
    monkeypatch.setattr(special.subprocess, 'check_output', execute)
    ops = special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'})
    assert ops.list_outputs(NS(uid='own', release_by=time.monotonic() + 5), 'conversation')['files'][0]['path'] == 'outputs/progress.xlsx'

@pytest.mark.parametrize('cid,outcome', [('CAP4', 'failed'), ('DR1', 'succeeded'), ('DR1', 'failed'), ('DR2', 'succeeded'), ('DR2', 'failed'), ('DR3', 'succeeded'), ('DR3', 'failed')])
@pytest.mark.parametrize('disconnect', [False, True])
def test_restart_real_grader(restart_harness, doc, tmp_path, cid, outcome, disconnect):
    h = restart_harness; h.root = tmp_path
    report = h.run_restart([case(doc, cid, rounds=1, outcome=outcome, disconnect=disconnect)])
    e = evidence(report)
    assert report['ok'], e
    assert e['restart_count'] == (3 if cid == 'CAP4' else 1)
    assert e['restart_performed'] and e['service_healthy_after_restart']
    assert not e.get('crashes') and h.grades[-1]['ok']
    if cid == 'CAP4': assert e['auto_resume_count'] == 2
    for name, raw in h.ops.files.items():
        assert next(Path(report['archive']).glob('runs/*/*/artifacts/' + name)).read_bytes() == raw
    assert h.ops.controls.polls >= 2
    assert not any(t.name.startswith('deep-restart-') for t in threading.enumerate())

@pytest.mark.parametrize('mode', ['early', 'overcharge', 'health', 'status_error', 'no_files', 'no_run'])
def test_restart_counterexamples(restart_harness, doc, tmp_path, mode):
    h = restart_harness; h.root = tmp_path
    kw = {'rounds': 1}
    if mode == 'early': kw['end_after'] = 1
    if mode == 'overcharge': kw['points'] = '1'
    if mode == 'health': kw['health_failure'] = True
    if mode == 'status_error': kw['http_status'] = True
    if mode in {'no_files', 'no_run'}:
        configure = h.ops.configure_client
        def setup(c):
            configure(c)
            if mode == 'no_files': h.ops.files.clear()
            else: c.status = 'failed'; h.ops.controls.first.set()
        h.ops.configure_client = setup
    report = h.run_restart([case(doc, 'CAP4', **kw), case(doc, 'CAP1')]) if mode == 'health' else h.run_restart([case(doc, 'CAP4', **kw)])
    e = evidence(report)
    assert report['ok'] is (mode == 'status_error')
    if mode == 'early': assert e['restart_count'] == 1 and e['auto_resume_count'] == 0
    if mode == 'overcharge': assert e['billing_overcharges'] == 1
    if mode == 'health':
        assert e['service_healthy_after_restart'] is False and len(h.grades) == 1
        assert len(h.ops.restarts) == 1
    if mode in {'no_files', 'no_run'}: assert not h.ops.restarts
    assert not any(t.name.startswith('deep-restart-') for t in threading.enumerate())

@pytest.mark.parametrize('mode', ['no_resume', 'before_restart', 'missing_one', 'terminal_before_restart', 'no_error'])
def test_restart_deadline_and_active_guard(restart_harness, driver, doc, monkeypatch, mode):
    h = restart_harness; configure = h.ops.configure_client
    def setup(c):
        configure(c)
        if mode == 'no_error': c.run = lambda rid: {'id': rid, 'status': c.status, 'error': ''}
        if mode == 'missing_one': h.ops.files.pop('progress.xlsx')
        if mode == 'terminal_before_restart':
            read = h.ops.read_file
            def read_and_end(*a):
                raw = read(*a); c.status = 'failed'; h.ops.controls.first.set(); return raw
            h.ops.read_file = read_and_end
        monkeypatch.setattr(driver.cli, '_night_bounds', short)
    h.ops.configure_client = setup
    bounds = driver.cli._night_bounds
    def short(now, meta):
        start, cutoff, _end = bounds(now, meta)
        return start, cutoff, now + base.timedelta(seconds=.6)
    if mode == 'before_restart': h.ops.files.clear()
    report = h.run_restart([case(doc, 'CAP4', rounds=1, no_resume=mode == 'no_resume')])
    e = evidence(report)
    assert not report['ok'] and not h.grades[-1]['ok']
    assert e['restart_count'] == (1 if mode == 'no_resume' else 3 if mode == 'no_error' else 0)
    if mode == 'no_resume': assert e['auto_resume_count'] == 0
    assert not any(t.name.startswith('deep-restart-') for t in threading.enumerate())

def test_restart_independent_rounds(restart_harness, doc):
    h = restart_harness
    report = h.run_restart([case(doc, 'DR1')])
    assert report['ok'] and h.ops.restarts == ['pico-api'] * 2
    rows = list(Path(report['archive']).glob('runs/*/*/evidence.json'))
    assert len(rows) == 2 and all(json.loads(p.read_text())['restart_count'] == 1 for p in rows)

@pytest.fixture
def restart_timing_events():
    from pico_orchestrator.true_pi.timing import TurnTiming
    def build(timed):
        events = []
        def emit(kind, seconds, **payload):
            events.append({**event(kind, **payload), 'created_at': (at('22:00') + base.timedelta(seconds=seconds)).isoformat()})
        for n, complete in enumerate(timed):
            start = n * 100
            if n: emit('run.resume', start, reason='api.restart')
            timing = TurnTiming(start); timing.see('turn_start', {}, start)
            emit('agent.step', start + 3, phase='model')
            emit('agent.settled', start + 10)
            if complete: emit('run.timing', start + 10, **timing.payload(start + 10))
        return events
    return build

@pytest.mark.parametrize('timed,expected', [([False, True], None), ([True, True], 20), ([True, False], None), ([False, False, True], None), ([True], 10), ([True, True, True], 30), ([False], None), ([], None)])
def test_review_restart_timing_segments(driver, restart_timing_events, timed, expected):
    assert driver.stack._active_seconds(restart_timing_events(timed)) == expected

@pytest.mark.parametrize('timed,expected', [([False, True], None), ([True, True], 20), ([True, False], None), ([False, False, True], None)])
def test_review_restart_timing_keeps_queue(restart_harness, doc, restart_timing_events, timed, expected):
    h = restart_harness; configure = h.ops.configure_client
    def setup(c):
        configure(c)
        if c.case['id'] == 'DR1': c.events_list = restart_timing_events(timed)
    h.ops.configure_client = setup
    report = h.run_restart([case(doc, 'DR1', rounds=2, outcome='succeeded')])
    e = evidence(report)
    assert report['ok'], e
    rows = [json.loads(p.read_text()) for p in Path(report['archive']).glob('runs/*/*/evidence.json')]
    assert len(rows) == 2 and all(not row.get('crashes') and row['active_work_seconds'] == expected for row in rows)
    out = next(Path(report['archive']).glob('runs/DR1/*/observations.json'))
    assert json.loads(out.read_text())['1']['events'] == restart_timing_events(timed)

@pytest.mark.parametrize('cid', ['DR1', 'CAP4'])
@pytest.mark.parametrize('disconnect,http_status', [(True, False), (True, True), (False, False)])
def test_review_restart_elapsed(restart_harness, driver, doc, monkeypatch, cid, disconnect, http_status):
    h = restart_harness; ticks = [time.monotonic()]
    configure, restarting = h.ops.configure_client, driver.special.restarting
    def setup(c):
        configure(c); chat = c.chat
        def ask(*a, **kw):
            ticks[0] += 40; return chat(*a, **kw)
        c.chat = ask
    @contextmanager
    def tracked(*a, **kw):
        with restarting(*a, **kw) as follow:
            def finish():
                answer = follow(); ticks[0] += 20; return answer
            yield finish
    h.ops.configure_client = setup
    monkeypatch.setattr(driver, 'time', NS(monotonic=lambda: ticks[0]))
    monkeypatch.setattr(driver.special, 'restarting', tracked)
    report = h.run_restart([case(doc, cid, rounds=1, disconnect=disconnect, http_status=http_status)])
    assert report['ok'] and evidence(report)['elapsed_seconds'] == (60 if disconnect else .01)
