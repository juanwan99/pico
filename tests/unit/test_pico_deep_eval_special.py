"""B1-3a contracts: offline operations, real hidden graders, no model traffic."""
import importlib
import json
import sys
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
    events = [event('run.resume', reason='upstream') for _ in range(count)] + [event('run.resume', reason='api_restart')]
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

@pytest.mark.parametrize('cid', ['CAP4', 'DR1', 'DR2', 'DR3', 'XL_TTL', 'FB_CONC', *[f'E{i}' for i in range(1, 9)]])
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
