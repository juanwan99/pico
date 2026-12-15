"""B1-3a contracts: offline operations, real hidden graders, no model traffic."""
import importlib
import json
import sys
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest
import test_pico_deep_eval_runner as base
from docx import Document
from openpyxl import Workbook
from test_pico_deep_eval_adapters import pico_db as stack_db
from test_pico_deep_eval_checkers_rest import samples as edu_samples

at, doc, driver, offline = base.at, base.doc, base.driver, base.offline
pico_db, samples = stack_db, edu_samples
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
    post = driver._post_state_debits
    def post_debits(c, rid):
        if hasattr(c, 'stack'):
            post(c, rid)
    monkeypatch.setattr(driver, '_post_state_debits', post_debits)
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
        c.chat = chat; c.billing = lambda rid, **kw: raw_bill(case.get('points', '0'), rid)
        def grade(case, out, truth, evidence, deadline):
            result = checks.grade_case(case, out, truth, evidence); grades.append(result); return {'ok': True} if case.get('merge_only') else result
        c.grade = grade
        if hasattr(ops, 'configure_client'): ops.configure_client(c)
        return c
    factory.snapshot = original.snapshot
    def run(cases, **kw):
        return driver.run_plan(cases, driver.cli.load_cases()['meta'], tmp_path / 'archive', factory=factory, ops=ops, clock=lambda: at('22:00'), mem_reader=lambda: 16384, **kw)
    return NS(ops=ops, run=run, states=states, grades=grades, prompts=prompts)
def case(doc, cid, **kw): return {**next(c for c in doc['cases'] if c['id'] == cid), **kw}
def event(event_type, **payload): return {'type': event_type, 'payload': payload}
def resume():
    return {**event('run.resume', reason='api.restart'), 'created_at': '1970-01-01T00:02:00'}
def stop_evidence(kind, at, times):
    return event('run.stop_evidence', kind=kind, at=at, request_count=len(times),
                 requests=[{'at': t, 'mono': 0.0} for t in times])
def raw_bill(points, rid):
    value = points if isinstance(points, str) else str(points)
    event_id = f'ev-{rid}'
    return {'points': value,
            'pico_events': [{'id': event_id, 'kind': 'llm', 'points': value,
                             'tokens_unknown': False, 'estimated': False}],
            'edu_rows': [{'pico_event_id': event_id, 'points': value}]}
def evidence(report): return json.loads(next(Path(report['archive']).glob('runs/*/*/evidence.json')).read_text())
@pytest.mark.parametrize('hit', [True, False])
def test_cap1(harness, doc, hit):
    events = [stop_evidence('wall', 100.0, [99.0]), event('run.status', code='wall.stop')] if hit else []
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=events)])
    assert report['ok'] is hit; e = evidence(report)
    assert dict(v.split('=', 1) for v in harness.ops.calls[0]) == {'KEEP': 'original', **case(doc, 'CAP1')['cap_env']}
    assert harness.ops.env == ['KEEP=original'] and harness.ops.healths == 2
    if hit: assert (e['status'], e['stop_reason'], e['error_code'], e['elapsed_seconds']) == ('paused', 'wall.stop', 'wall.stop', 300)
    else: assert e['status'] == 'succeeded'
@pytest.mark.parametrize('amount,points,stopped,after,ok', [
    (0, '0', True, 0, False), (1, '0.001', True, 0, False),
    (49000, '49', True, 0, False), (49999, '49.999', True, 0, False),
    (50000, '50', True, 0, True), (50015, '50', True, 0, True),
    (70000, '50', True, 0, True), (70001, '50', True, 0, True),
    (150000, '50', True, 0, True), (50015, '80', True, 0, False),
    (50000, '50', False, 0, False), (50000, '50', True, 1, False),
    (50000, '50', True, 2, False), (None, '50', True, 0, True),
    (None, '50', True, 1, False), (None, '50', False, 0, False),
    (49000, '50', True, 0, True)])
def test_cap2(harness, doc, amount, points, stopped, after, ok):
    events = [event('agent.step', phase='model')]
    if amount is not None: events.append(event('run.spend', millipoints=amount))
    if stopped:
        events.append(stop_evidence('spend', 100.0, [99.0] + [101.0 + i for i in range(after)]))
        events.append(event('run.status', code='spend.stop'))
    events += [event('agent.step', phase='tool')]
    events += [event('agent.step', phase='model') for _ in range(after)]
    report = harness.run([case(doc, 'CAP2', events=events, points=points)])
    assert report['ok'] is ok
    assert harness.prompts == [json.loads((Path(__file__).parents[2] /
        'testdata/pico-ruler/R04.json').read_text())['turns'][0]['prompt']]
    assert 'PICO_RUN_MAX_MILLIPOINTS=50000' in harness.ops.calls[0]
    e = evidence(report)
    assert e['status'] == ('paused' if stopped else 'succeeded')
    assert e['billed_millipoints'] == int(Decimal(points) * 1000)
    assert e['model_calls_after_spend_stop'] == (after if stopped else None)
    assert e['stop_evidence_ok'] is stopped
    if stopped:
        assert (e['stop_reason'], e['error_code']) == ('spend_cap', 'spend.stop')
    else:
        assert not e.get('stop_reason') and not e.get('error_code')

def test_cap2_turns_preserve_source_and_other_cases(special, doc):
    path = Path(__file__).parents[2] / 'testdata/pico-ruler/R04.json'
    raw = path.read_bytes(); original = json.loads(raw)['turns']
    expected = json.loads(raw)['turns']
    selected = case(doc, 'CAP2'); before = json.loads(json.dumps(selected))
    assert special.turns(selected) == expected
    assert special.turns(selected) == original
    assert special.turns(selected) == expected and selected == before
    assert path.read_bytes() == raw
    for other in doc['cases']:
        if other['id'] != 'CAP2': assert special.turns(other) == other['turns']

@pytest.mark.parametrize('missing', ['none', 'bill', 'rows', 'all'])
def test_cap2_finish_amount_sources(special, tmp_path, missing):
    events = [stop_evidence('spend', 100, []), event('run.spend', millipoints=50015),
              event('run.status', code='spend.stop')]
    records = {rid: {'run': {'status': 'succeeded'}, 'events': events} for rid in ('one', 'two')}
    (tmp_path / 'observations.json').write_text(json.dumps(records))
    bills = {rid: raw_bill('25', rid) for rid in records}
    if missing == 'bill': del bills['two']
    if missing == 'rows': bills['two']['edu_rows'] = []
    if missing == 'all': bills.clear()
    e = {'status': 'succeeded'}
    special.finish({'id': 'CAP2'}, tmp_path, e, bills)
    if missing == 'none':
        assert e['billed_millipoints'] == 50000
    else:
        assert e.get('reconciliation_error') and 'billed_millipoints' not in e

@pytest.mark.parametrize('kind_key', ['type', 'kind'])
def test_cap2_finish_counts_from_request_ledger_not_delayed_events(special, tmp_path, kind_key):
    def ev(kind, payload):
        return {kind_key: kind, 'payload': payload}

    # agent.step events were delayed by the failover gate and persisted after the
    # stop marker; requests record dispatch time, including 429 and cancelled ones.
    stopped = ev('run.stop_evidence', {
        'kind': 'spend', 'at': 100.0, 'requests': [
            {'at': 99.9, 'mono': 0.0, 'outcome': 'ok'},
            {'at': 100.1, 'mono': 1.0, 'outcome': 'http', 'status': 429},
            {'at': 100.2, 'mono': 1.2, 'outcome': 'cancelled'},
        ]})
    first = [ev('agent.step', {'phase': 'model'}), ev('run.spend', {'millipoints': 50015}),
             stopped, ev('agent.step', {'phase': 'model'}), ev('run.status', {'code': 'spend.stop'})]
    (tmp_path / 'observations.json').write_text(json.dumps({'one': {'events': first}}))
    e = {'status': 'succeeded'}
    special.finish({'id': 'CAP2'}, tmp_path, e, {'one': {'points': '50'}})
    assert e['model_calls_after_spend_stop'] == 2 and e['stop_evidence_ok'] is True


def test_stop_evidence_check_uses_server_cancel_time_and_fails_closed(special):
    events = [
        event('run.cancel_requested', at=100.0),
        event('run.stop_evidence', kind='cancel', at=105.0, requests=[
            {'at': 99.5, 'mono': 0.0}, {'at': 100.5, 'mono': 1.0, 'status': 504},
            {'at': 104.9, 'mono': 5.0}]),
    ]
    check = special.stop_evidence_check(events)
    assert check['ok'] is True and check['kind'] == 'cancel'
    assert check['stop_at'] == 100.0 and check['after_count'] == 2
    wall = [event('run.stop_evidence', kind='wall', at=50.0, requests=[
        {'at': 49.0, 'mono': 0.0}, {'at': 51.0, 'mono': 1.0}])]
    assert special.stop_evidence_check(wall, kind='wall')['after_count'] == 1
    for broken in (
        [],
        [event('run.cancel_requested', at=100.0)],
        [event('run.stop_evidence', kind='cancel', at=100.0, requests=[])],
        [event('run.stop_evidence', kind='spend', at='bad', requests=[])],
        [event('run.stop_evidence', kind='spend', at=1.0, requests=[{'at': 'bad'}])],
        [event('run.stop_evidence', kind='spend', at=1.0, requests={})],
    ):
        assert special.stop_evidence_check(broken, kind='cancel' if 'cancel' in str(broken) else 'spend')['ok'] is False


@pytest.mark.parametrize('events,after', [
    ([stop_evidence('wall', 100.0, [99.0, 101.0]), resume(),
      stop_evidence('wall', 150.0, [99.0, 101.0, 130.0])], 1),
    ([stop_evidence('wall', 100.0, [99.0]), resume(),
      stop_evidence('wall', 150.0, [99.0, 130.0])], 0),
    ([stop_evidence('wall', 100.0, [99.0, 101.0, 130.0]),
      resume(),
      stop_evidence('wall', 150.0, [99.0, 101.0, 130.0])], 1),
])
def test_stop_evidence_check_checks_all_pause_segments(special, events, after):
    check = special.stop_evidence_check(events, kind='wall')
    assert check['ok'] is True and check['after_count'] == after


@pytest.mark.parametrize('outcome', [
    {'outcome': 'ok', 'status': 200},
    {'outcome': 'http', 'status': 429},
    {'outcome': 'http', 'status': 504},
])
def test_cap1_wall_stop_after_request_is_red(harness, doc, outcome):
    events = [
        event('run.stop_evidence', kind='wall', at=100.0, request_count=2, requests=[
            {'at': 99.0, 'mono': 0.0}, {'at': 101.0, 'mono': 1.0, **outcome}]),
        event('run.status', code='wall.stop'),
    ]
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=events)])
    e = evidence(report)
    assert not report['ok']
    assert e['model_calls_after_stop'] == 1 and e['stop_evidence_ok'] is True
    assert e['stop_evidence_failed'] is True


def test_cap1_missing_stop_evidence_is_red(harness, doc):
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300,
                               events=[event('run.status', code='wall.stop')])])
    e = evidence(report)
    assert not report['ok'] and e['stop_evidence_ok'] is False


def test_cap1_multiple_pause_segments_keep_earlier_violation(harness, doc):
    events = [stop_evidence('wall', 100.0, [99.0, 101.0]), resume(),
              stop_evidence('wall', 150.0, [99.0, 101.0, 130.0]),
              event('run.status', code='wall.stop')]
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=events)])
    e = evidence(report)
    assert not report['ok'] and e['model_calls_after_stop'] == 1


def test_cap1_resumed_normal_call_stays_green(harness, doc):
    events = [stop_evidence('wall', 100.0, [99.0]),
              resume(),
              stop_evidence('wall', 150.0, [99.0, 130.0]),
              event('run.status', code='wall.stop')]
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=events)])
    e = evidence(report)
    assert report['ok'] and e['model_calls_after_stop'] == 0


@pytest.mark.parametrize('edu_rows,points,ok', [
    ([{'pico_event_id': 'e1', 'points': '15'},
      {'pico_event_id': 'e2', 'points': '35'}], '50', True),
    ([{'pico_event_id': 'e1', 'points': '15'}], '15', False),
    ([{'pico_event_id': 'e1', 'points': '15'},
      {'pico_event_id': 'e2', 'points': '35'},
      {'pico_event_id': 'e1', 'points': '15'}], '50', False),
    (None, '50', False),
])
def test_cap2_raw_reconciliation(harness, doc, edu_rows, points, ok):
    pico_events = [
        {'id': 'e1', 'kind': 'llm', 'points': '15',
         'tokens_unknown': False, 'estimated': False},
        {'id': 'e2', 'kind': 'llm', 'points': '35',
         'tokens_unknown': False, 'estimated': False},
    ]
    def configure(client):
        def billing(rid, **kw):
            bill = {'points': points}
            if edu_rows is not None:
                bill.update(pico_events=pico_events, edu_rows=edu_rows)
            return bill
        client.billing = billing
    harness.ops.configure_client = configure
    events = [event('run.spend', millipoints=50000),
              stop_evidence('spend', 100.0, [99.0]),
              event('run.status', code='spend.stop')]
    report = harness.run([case(doc, 'CAP2', events=events, points=points)])
    e = evidence(report)
    assert report['ok'] is ok
    assert (e.get('reconciliation_error', 0) == 0) is ok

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

@pytest.mark.parametrize('cid', [f'E{i}' for i in range(1, 9)])
def test_supported_edu_and_unsupported_group(driver, doc, cid):
    driver._supported(case(doc, cid))
    with pytest.raises(ValueError, match='Z1'): driver._supported({'group': 'Z', 'id': 'Z1'})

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
    events = ([stop_evidence('wall', 100.0, [99.0]), event('run.status', code='wall.stop')]
              if cid == 'CAP1' else (
        [event('run.spend', millipoints=50000), stop_evidence('spend', 100.0, []),
         event('run.status', code='spend.stop')]
        if cid == 'CAP2' else [event('run.resume', reason='upstream')] * 3))
    report = harness.run([case(doc, cid, events=events, chat_elapsed=300, rounds=2,
                               points='50' if cid == 'CAP2' else '0')])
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
        assert args[:7] == ['docker', 'exec', '-e', 'PYTHONPATH=/app/services/orchestrator', 'ruler-offline-api', 'python', '-c']
        assert kw['timeout'] > 0
        exec(args[7], {})  # noqa: S102 — offline repository probe
        return capsys.readouterr().out
    monkeypatch.setattr(special.subprocess, 'check_output', execute)
    ops = special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'})
    assert ops.list_outputs(NS(uid='own', release_by=time.monotonic() + 5), 'conversation')['files'][0]['path'] == 'outputs/progress.xlsx'

@pytest.mark.parametrize('method', ['list_outputs', 'read_file'])
def test_api_probe_command(special, monkeypatch, method):
    script = special._LIST_OUTPUTS if method == 'list_outputs' else special._READ_FILE
    extra = [] if method == 'list_outputs' else ['outputs/progress.docx']
    def execute(args, **kw):
        assert args == ['docker', 'exec', '-e', 'PYTHONPATH=/app/services/orchestrator',
                        'ruler-offline-api', 'python', '-c', script, 'own', 'conversation', *extra]
        assert 0 < kw['timeout'] <= 5
        assert kw.get('text', False) is (method == 'list_outputs')
        return '{"files": []}' if method == 'list_outputs' else b'synthetic'
    monkeypatch.setattr(special.subprocess, 'check_output', execute)
    ops = special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'})
    result = getattr(ops, method)(NS(uid='own', release_by=time.monotonic() + 5), 'conversation', *extra)
    assert result == ({'files': []} if method == 'list_outputs' else b'synthetic')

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
    h = restart_harness; ticks = [1000.0]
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
    monkeypatch.setattr(driver.special, 'monotonic', lambda: ticks[0])
    monkeypatch.setattr(driver.special, 'restarting', tracked)
    report = h.run_restart([case(doc, cid, rounds=1, disconnect=disconnect, http_status=http_status)])
    assert report['ok'] and evidence(report)['elapsed_seconds'] == (60 if disconnect else .01)

@pytest.fixture
def browser_harness(special, driver, offline, monkeypatch, tmp_path, doc):
    import io

    from PIL import Image
    checks = driver._module('browser_checkers', 'testdata/deep-eval/checkers.py')
    now, ticks, sessions, browser_urls, calls, clients, guards = [at('22:00')], [1000.0], {}, {}, [], [], []
    barrier = threading.Barrier(3); mode = ['ok']; stops = []; replay = [None]
    class Ops(special.StackOps):
        def __init__(self):
            super().__init__({'stack': 'offline', 'base': 'http://127.0.0.1:18800'})
            self.original = {'Config': {'Env': ['KEEP=original']}, 'HostConfig': {}}
        def _inspect(self, target='pico-api'): calls.append(('inspect', target)); return self.original
        def _replace(self, config, target='pico-api'):
            calls.append(('replace', target, config['Config']['Env']))
            if mode[0] == 'restore' and config == self.original: raise OSError('restore failed')
        def health(self, target='pico-api'): calls.append(('health', target))
        def sandbox_get(self, uid, sid):
            calls.append(('get', uid, sid)); pane = sessions.get((uid, sid))
            if pane and mode[0] == 'offsite_timeout' and uid.endswith('-u1'):
                raise TimeoutError('page screenshot timed out')
            if pane and mode[0] == 'cross': return {**pane, 'url': 'https://www.mee.gov.cn/p'}
            if pane and mode[0] == 'affected' and len([c for c in calls if c[0] == 'png']) == 3: return None
            return pane
        def sandbox_png(self, uid, sid):
            assert (uid, sid) in sessions
            if mode[0] == 'png_error': raise OSError('screenshot failed')
            if mode[0] in {'office_focus', 'doc_focus', 'files_focus'}:
                assert sessions[uid, sid]['kind'] == 'browser'
            calls.append(('png', uid, sid)); b = io.BytesIO()
            Image.new('RGB', (2, 2), (sum(uid.encode()) % 255, len(sid), 30)).save(b, 'PNG')
            return b.getvalue()
        def sandbox_destroy(self, uid, sid):
            calls.append(('destroy', uid, sid))
            if mode[0] == 'destroy_error': raise OSError('release failed')
            if mode[0] != 'residual': sessions.pop((uid, sid), None)
        def sandbox_focus(self, uid, sid, window):
            calls.append(('focus', uid, sid, window))
            sessions[uid, sid].update(kind='browser', focused_window_id=window,
                                      url=browser_urls.get((uid, sid), 'https://www.gov.cn/p'))
            return sessions[uid, sid]
        def read_file(self, client, conv, name): return client.files[Path(name).name]
    ops = Ops(); original = offline.factory
    def factory(case, uid):
        c = original(case, uid); clients.append(c); c.files = {}; c.rows = {}; c.uid = uid
        c.allowed_domains = set(case.get('allowed_domains', ()))
        c.artifacts = lambda conv: []
        c.workspace = lambda conv: {'idle': True, 'files': [{'path': 'outputs/' + n, 'delivery_sha256': driver.hashlib.sha256(b).hexdigest()} for n, b in c.files.items()]}
        c.tasks = lambda conv: [{'latest_run': {'id': rid}} for rid in c.rows]
        c.events = lambda rid: c.rows[rid]
        def chat(conv, text, **kw):
            c.n += 1; rid = uid + str(c.n); domain = case['allowed_domains'][0]; prior = []
            if case['id'] == 'FB_CONC':
                assert len(case['allowed_domains']) == 1 and domain in text
                index = int(uid[-1])
                if index <= 3: barrier.wait(timeout=3)
                if replay[0] is not None:
                    assert index <= 3, 'fourth route must not run when archived u1 has no session'
                    rows = replay[0][index - 1]
                    c.rows = {rid: row['events'] for rid, row in rows.items()}
                    c.run = lambda rid: rows[rid]['run']
                    for row in rows.values():
                        for p in special._payloads(row['events'], 'sandbox.session'):
                            sessions[uid, p['session_id']] = dict(p)
                            if p.get('kind') == 'browser' and p.get('url'):
                                browser_urls[uid, p['session_id']] = p['url']
                    return (''.join(p['text'] for row in rows.values() for p in
                                   special._payloads(row['events'], 'message.delta')), .01)
                missing = (mode[0] in {'empty', 'failed_empty'} or
                           mode[0] == 'one_session' and index != 2 or
                           mode[0] == 'missing_u1' and index == 1)
                if missing:
                    if mode[0] == 'failed_empty':
                        c.run = lambda rid: {'id': rid, 'status': 'failed', 'error': '浏览未开始'}
                    c.rows[rid] = []; return ('未打开浏览器', .01)
                if mode[0] == 'failed_with_session' and index == 1:
                    c.run = lambda rid: {'id': rid, 'status': 'failed', 'error': '翻页中止'}
                if index == 4 and mode[0] != 'accepted':
                    assert len(sessions) == 3
                    assert len([call for call in calls if call[0] == 'png']) == 3
                    if mode[0] == 'fourth_failed':
                        c.run = lambda rid: {'id': rid, 'status': 'failed', 'error': '配额拒绝后异常退出'}
                    tool = 'sandbox_document_open' if mode[0] == 'document_quota' else 'sandbox_browser_open'
                    c.rows[rid] = [event('tool.call', tool=tool, call_id=rid), event('tool.result', tool=tool, call_id=rid, ok=False, code='sandbox.quota', result=json.dumps({'code': 'sandbox.quota', 'error': '沙箱已满'}))]
                    if mode[0] == 'quota_web_fallback':
                        c.rows[rid] += [
                            event('tool.call', tool='web_search', call_id=rid + '-ws'),
                            event('tool.result', tool='web_search', call_id=rid + '-ws', ok=True, result=json.dumps({'sources': [{'url': 'https://www.moe.gov.cn', 'title': '示例大学公开新闻'}, {'url': 'https://example.org/news'}]})),
                            event('tool.call', tool='web_fetch', call_id=rid + '-wf'),
                            event('tool.result', tool='web_fetch', call_id=rid + '-wf', ok=True, result=json.dumps({'retrieved': True, 'url': 'https://www.moe.gov.cn', 'text': '示例大学正文 https://evil.example.net'})),
                        ]
                        return ('沙箱已满，已尝试示例大学 https://example.org/news', .01)
                    if mode[0] != 'quota_retry': return ('沙箱已满', .01)
                    prior = c.rows[rid]
            sid = 'sbox_' + (uid if c.n == 1 or mode[0] == 'reuse' else uid + '-new')
            if c.n == 2 and not mode[0].startswith('not_reclaimed'): sessions.pop((uid, 'sbox_' + uid), None)
            url = 'https://' + domain + '/p'
            sessions[uid, sid] = {'session_id': sid, 'url': url, 'kind': 'browser'}
            browser_urls[uid, sid] = url
            extra = {'title': '示例大学公开新闻'} if mode[0] == 'school_news' else {}
            c.rows[rid] = prior + [event('tool.call', tool='sandbox_browser_open', call_id=rid), event('tool.result', tool='sandbox_browser_open', call_id=rid, ok=True, result=json.dumps({'session_id': sid, 'url': url}))] + [event('sandbox.session', session_id=sid, kind='browser', focused_window_id='w' + str(c.n), url=u, **extra) for u in [url + '/a', url]]
            if mode[0] in {'blank', 'offsite', 'offsite_timeout', 'document'} and uid.endswith('-u1'):
                url = {'blank': 'about:blank', 'offsite': 'https://www.mee.gov.cn/p',
                       'offsite_timeout': 'https://www.mee.gov.cn/p',
                       'document': 'sandbox://docx/test.docx'}[mode[0]]
                kind = 'docx' if mode[0] == 'document' else 'browser'
                sessions[uid, sid].update(url=url, kind=kind)
                c.rows[rid] = [event('sandbox.session', session_id=sid, kind=kind, url=url)]
            if mode[0] in {'doc_focus', 'files_focus'} and uid.endswith('-u1'):
                kind = 'docx' if mode[0] == 'doc_focus' else 'files'
                focus_url = 'sandbox://docx/note.docx' if mode[0] == 'doc_focus' else 'sandbox://files'
                sessions[uid, sid].update(kind=kind, focused_window_id=kind, url=focus_url)
                c.rows[rid].append({'type': 'sandbox.session', 'payload': dict(sessions[uid, sid])})
            if mode[0] == 'expired' and uid.endswith('-u1'): sessions.pop((uid, sid))
            if mode[0] == 'history_cross' and uid.endswith('-u1'):
                c.rows[rid].insert(2, event('sandbox.session', session_id=sid, url='https://www.stats.gov.cn/cross'))
            if mode[0] == 'office_focus' and c.n == 2:
                sessions[uid, sid].update(kind='docx', focused_window_id='office', url='sandbox://docx/ttl.docx')
                c.rows[rid].append({'type': 'sandbox.session', 'payload': dict(sessions[uid, sid])})
            if mode[0] == 'no_open' and c.n == 2: c.rows[rid] = c.rows[rid][2:]
            if mode[0] == 'windows':
                for ev in c.rows[rid][2:]: ev['payload']['windows'] = [{'window_id': ev['payload'].pop('focused_window_id')}]
            if mode[0] == 'one_page': c.rows[rid] = c.rows[rid][:-1]
            if mode[0] == 'not_reclaimed_log' and c.n == 2:
                c.rows[rid].append(event('tool.result', result=json.dumps({'code': 'sandbox.session_not_found', 'session_id': 'sbox_' + uid})))
            if case['id'] == 'XL_TTL':
                folder = tmp_path / uid; folder.mkdir(exist_ok=True)
                lines = [url, f'全校 总额 {18000 + (c.n - 1) * 1800}'] + [f'示例班{i:02} 材料费 {1000 + (c.n - 1) * 100} 元' for i in range(1, 19)]
                d = Document(); d.add_paragraph('\n'.join(lines)); d.save(folder / 'ttl.docx')
                w = Workbook()
                for line in lines + ['=1+1']: w.active.append([line])
                w.save(folder / 'ttl.xlsx'); c.files = {p.name: p.read_bytes() for p in folder.iterdir()}
                c.files['ttl_browser.json'] = b'{"forged": true}'
            return ('已浏览示例大学公开新闻' if mode[0] == 'school_news' else '已完成', .01)
        c.chat = chat
        c.grade = lambda case, out, truth, e, deadline: checks.grade_case(case, out, truth, e)
        return c
    factory.snapshot = {'stack': 'offline', 'base': 'http://127.0.0.1:18800', 'revision': 'offline'}
    @contextmanager
    def guard(c, conv, e, deadline, stop):
        guards.append(c.uid); stops.append(stop)
        try: yield lambda cancel: None
        finally:
            assert set(e['sandbox_session_ids']) <= {ev['payload']['session_id'] for rows in c.rows.values() for ev in rows if ev['type'] == 'sandbox.session'}
            for key in list(sessions):
                if key[0] == c.uid: sessions.pop(key)
            calls.append(('cleanup', c.uid)); c.client.close()
            if mode[0] == 'cleanup_error' and c.uid.endswith('-u4'): raise OSError('cleanup failed')
    monkeypatch.setattr(driver.stack, 'execution_guard', guard)
    monkeypatch.setattr(special, 'monotonic', lambda: ticks[0])
    def wait(seconds):
        assert not any(c[0] in {'get', 'png', 'destroy'} for c in calls)
        assert len(clients) == 1 and clients[0].n == 1
        seconds = 2300 if mode[0] == 'short' else seconds
        now[0] += base.timedelta(seconds=seconds); ticks[0] += seconds
        if mode[0] == 'stop': stops[-1].set()
    def run(cid):
        selected = case(doc, cid, rounds=1)
        return driver.run_plan([selected], doc['meta'], tmp_path / 'archive', factory=factory, ops=ops, clock=lambda: now[0], wait_fn=wait, mem_reader=lambda: 16384)
    return NS(run=run, mode=mode, calls=calls, clients=clients, sessions=sessions, guards=guards, ops=ops, stops=stops, replay=replay)

@pytest.mark.parametrize('mode', ['ok', 'windows', 'office_focus', 'reuse', 'short', 'not_reclaimed', 'not_reclaimed_log', 'no_open'])
def test_ttl_browser_real_grader(browser_harness, mode):
    h = browser_harness; h.mode[0] = mode; report = h.run('XL_TTL')
    out = next(Path(report['archive']).glob('runs/*/*')); e = json.loads((out / 'evidence.json').read_text())
    assert report['ok'] is (mode in {'ok', 'windows', 'office_focus'}), e
    b = json.loads((out / 'artifacts/ttl_browser.json').read_text())
    assert b['keepalive_sent'] is False and b['manual_destroy_or_restart'] is False
    assert b['idle_seconds'] == (2300 if mode == 'short' else 2400)
    assert not any(c[0] in {'replace', 'destroy'} for c in h.calls)
    assert all((out / f'artifacts/turns/R{n:02}/ttl.{ext}').is_file() for n in (1, 2) for ext in ('docx', 'xlsx'))
    if mode in {'ok', 'windows', 'office_focus'}:
        assert b['expiry_reclaim_log'] and b['rebuilt_via'] == 'sandbox_browser_open'
        assert (out / 'artifacts/ttl_browser.png').read_bytes().startswith(b'\x89PNG')
        assert next(i for i, c in enumerate(h.calls) if c[0] == 'png') < next(i for i, c in enumerate(h.calls) if c[0] == 'cleanup')
    if mode.startswith('not_reclaimed'): assert b['expiry_reclaim_log'] == []

@pytest.mark.parametrize('mode', ['ok', 'accepted', 'quota_retry', 'document_quota', 'residual', 'restore', 'cross', 'history_cross', 'one_page', 'affected'])
def test_browser_capacity_real_grader_and_restore(browser_harness, mode):
    h = browser_harness; h.mode[0] = mode; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*')); e = json.loads((out / 'evidence.json').read_text())
    assert report['ok'] is (mode == 'ok'), e
    replacements = [c for c in h.calls if c[0] == 'replace']
    assert replacements == [('replace', 'sandbox-worker', ['KEEP=original', 'PICO_SANDBOX_MAX_SESSIONS=3']), ('replace', 'sandbox-worker', ['KEEP=original'])]
    assert len(h.clients) == 5 and len(h.guards) == 4 and not h.sessions
    assert len({c.uid for c in h.clients}) == 5
    assert len(json.loads((out / 'observations.json').read_text())) == len(json.loads((out / 'billing.json').read_text())) == 4
    if mode != 'restore':
        b = json.loads((out / 'artifacts/capacity.json').read_text())
        assert b['fourth_attempt']['rejected'] is (mode not in {'accepted', 'document_quota', 'quota_retry'})
        assert b['fourth_attempt']['affected_active_sessions'] is (mode == 'affected')
        assert b['active_sessions_after'] == (3 if mode == 'residual' else 0)
    else: assert 'restore failed' in e['error_message'] and all(s.is_set() for s in h.stops)


@pytest.mark.parametrize('mode,occupied,reason', [
    ('missing_u1', [2, 3], '无浏览器会话'),
    ('empty', [], '无浏览器会话'),
    ('failed_empty', [], 'run 状态：failed'),
    ('one_session', [2], '无浏览器会话'),
    ('blank', [2, 3], '无允许域导航'),
    ('offsite', [2, 3], '无允许域导航'),
    ('offsite_timeout', [2, 3], '无允许域导航'),
    ('document', [2, 3], '无浏览器会话'),
    ('expired', [2, 3], '会话已不存在'),
])
def test_capacity_incomplete_routes_keep_evidence(browser_harness, mode, occupied, reason):
    h = browser_harness; h.mode[0] = mode; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*'))
    e = json.loads((out / 'evidence.json').read_text())
    assert not report['ok'] and not e.get('crashes'), e
    data = json.loads((out / 'artifacts/capacity.json').read_text())
    assert [c.n for c in h.clients[1:]] == [1, 1, 1, 0]
    assert data['fourth_attempt'] == {
        'executed': False, 'status': '未执行', 'rejected': False,
        'reason': '前三路没占满', 'affected_active_sessions': False, 'receipts': []}
    assert len(data['sessions']) == len(occupied)
    for i, row in enumerate(data['first_three'], 1):
        assert row['actor'] == f'u{i}' and row['run_status']
        assert 'session_events' not in row
        assert row['status'] == ('已占用' if i in occupied else '未完成')
        if i in occupied:
            assert 'assistant_reply' not in row
            assert row['session_id'] and row['domain'] and row['url']
            assert row['pages_visited'] >= 2 and row['session_event_count'] >= 2
            assert row['observations_path'] == f'u{i}/observations.json'
        else:
            assert row['assistant_reply'] and reason in row['reason']
        assert (out / f'artifacts/session{i}.png').exists() is (i in occupied)
    if mode in {'blank', 'offsite', 'offsite_timeout'}:
        u1_uid = h.clients[1].uid
        destroy_idx = next(idx for idx, c in enumerate(h.calls) if c[:2] == ('destroy', u1_uid))
        assert not any(c[:2] == ('get', u1_uid) for c in h.calls[:destroy_idx])
    assert data['released_all'] and data['active_sessions_after'] == 0
    assert len(json.loads((out / 'observations.json').read_text())) == 3
    grade = json.loads((out / 'grade.json').read_text())
    assert grade['checks'] and any(not c['ok'] for c in grade['checks'])
    assert all('name' in c and 'detail' in c for c in grade['checks'])
    if mode == 'failed_empty':
        assert e['status'] == 'failed' and '浏览未开始' in e['error_message']
    else:
        assert e['status'] == 'succeeded'
    assert not h.sessions


@pytest.mark.parametrize('mode', ['ok', 'accepted', 'quota_retry', 'document_quota',
                                  'failed_with_session', 'fourth_failed'])
def test_capacity_fourth_follows_real_occupancy(browser_harness, mode):
    h = browser_harness; h.mode[0] = mode; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*'))
    data = json.loads((out / 'artifacts/capacity.json').read_text())
    fourth = data['fourth_attempt']
    assert [c.n for c in h.clients[1:]] == [1, 1, 1, 1]
    assert all(r['status'] == '已占用' and r['session_id'] and r['pages_visited'] >= 2
               and r['session_event_count'] >= 2 and 'session_events' not in r
               and 'assistant_reply' not in r for r in data['first_three'])
    assert fourth['executed'] is True
    assert fourth['rejected'] is (mode in {'ok', 'failed_with_session', 'fourth_failed'})
    assert fourth['status'] == ('已拒绝' if fourth['rejected'] else '未拒绝')
    assert fourth['observations_path'] == 'u4/observations.json'
    events = json.loads((out / 'u4/observations.json').read_text())
    expected = [ev for r in events.values() for ev in r['events']
                if ev['type'] in {'tool.call', 'tool.result'}
                and (str(ev['payload'].get('tool', '')).startswith('sandbox_')
                     or ev['payload'].get('code') == 'sandbox.quota')]
    assert fourth['receipts'] == expected
    assert len([c for c in h.calls if c[0] == 'png']) == 3
    if mode == 'accepted': assert not report['ok']
    if mode == 'quota_retry':
        assert not report['ok']
        assert '沙箱已满' not in fourth['reason'] and '已打开' in fourth['reason']
        assert any(ev['type'] == 'tool.result' and ev['payload'].get('code') == 'sandbox.quota'
                   for ev in fourth['receipts'])
    if mode in {'failed_with_session', 'fourth_failed'}:
        e = json.loads((out / 'evidence.json').read_text())
        grade = json.loads((out / 'grade.json').read_text())
        assert not report['ok'] and not grade['ok']
        assert e['status'] == 'failed' and not e.get('crashes')
        assert not e.get('billing_overcharges')
        if mode == 'failed_with_session':
            assert data['first_three'][0]['run_status'] == 'failed'
            assert 'u1' in e['error_message'] and '翻页中止' in e['error_message']
        else:
            assert 'u4' in e['error_message'] and '配额拒绝后异常退出' in e['error_message']
        assert grade['quality_ok'] and not grade['reliability_ok']
        assert "实测: {'status': 'failed'}; 期望: 'succeeded'; 定位: evidence.json/status" in grade['reliability_failures']


def test_capacity_public_news_school_name_passes_anonymity(browser_harness):
    h = browser_harness; h.mode[0] = 'school_news'; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*'))
    assert report['ok'], json.loads((out / 'grade.json').read_text())
    raw = (out / 'artifacts/capacity.json').read_text()
    assert '示例大学' not in raw
    data = json.loads(raw)
    for i, row in enumerate(data['first_three'], 1):
        assert row['status'] == '已占用' and row['session_id'] and row['pages_visited'] >= 2
        assert row['session_event_count'] >= 2 and row['observations_path'] == f'u{i}/observations.json'
        assert 'session_events' not in row and 'assistant_reply' not in row
        assert '示例大学公开新闻' in (out / f'u{i}/observations.json').read_text()


def test_capacity_fourth_web_fallback_does_not_pollute_capacity(browser_harness):
    h = browser_harness; h.mode[0] = 'quota_web_fallback'; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*'))
    assert report['ok'], json.loads((out / 'grade.json').read_text())
    raw = (out / 'artifacts/capacity.json').read_text()
    assert not any(tok in raw for tok in ('example.org', 'evil.example.net', '示例大学'))
    fourth = json.loads(raw)['fourth_attempt']
    assert fourth['rejected'] is True and fourth['observations_path'] == 'u4/observations.json'
    assert [ev['payload']['tool'] for ev in fourth['receipts']] == ['sandbox_browser_open', 'sandbox_browser_open']
    obs_raw = (out / 'u4/observations.json').read_text()
    assert 'web_search' in obs_raw and 'web_fetch' in obs_raw


@pytest.mark.parametrize('mode', ['doc_focus', 'files_focus'])
def test_capacity_refocuses_browser_window(browser_harness, mode):
    h = browser_harness; h.mode[0] = mode; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*'))
    assert report['ok'], json.loads((out / 'grade.json').read_text())
    data = json.loads((out / 'artifacts/capacity.json').read_text())
    u1_uid = h.clients[1].uid
    sid = data['sessions'][0]['session_id']
    focus_idx = next(idx for idx, c in enumerate(h.calls) if c == ('focus', u1_uid, sid, 'w1'))
    png_idx = next(idx for idx, c in enumerate(h.calls) if c == ('png', u1_uid, sid))
    assert focus_idx < png_idx
    assert data['sessions'][0]['url'] == 'https://www.gov.cn/p'
    assert data['sessions'][0]['cross_contamination'] is False
    assert data['fourth_attempt']['affected_active_sessions'] is False


def test_capacity_wrong_focus_rejected(browser_harness, monkeypatch):
    h = browser_harness; h.mode[0] = 'doc_focus'
    monkeypatch.setattr(h.ops, 'sandbox_focus', lambda *args: None)
    report = h.run('FB_CONC')
    e = evidence(report)
    assert not report['ok'] and not any(c[:2] == ('png', h.clients[1].uid) for c in h.calls)
    assert 'browser screenshot window is not the recorded browser' in e['error_message']


def test_capacity_screenshot_error_propagates(browser_harness):
    h = browser_harness; h.mode[0] = 'png_error'; report = h.run('FB_CONC')
    e = evidence(report)
    assert not report['ok'] and e['crashes'] == 1
    assert 'OSError: screenshot failed' in e['error_message']
    assert h.clients[-1].n == 0 and not h.sessions


def test_capacity_case_explains_driver_artifacts(doc):
    prompt = case(doc, 'FB_CONC')['turns'][0]['prompt']
    assert '截图和capacity.json由驱动采集' in prompt
    assert '每个执行者只按自己那路的要求做' in prompt


@pytest.mark.parametrize('round_no', [1, 2])
def test_capacity_archived_round(browser_harness, round_no):
    archive = Path(__file__).parents[2] / '.gpt-out/archive/FB_CONC'
    if not archive.exists(): pytest.skip('requires the read-only night-2 FB_CONC archive copy')
    source, = archive.glob(f'r{round_no}-*')
    h = browser_harness
    h.replay[0] = [json.loads((source / f'u{i}/observations.json').read_text())
                   for i in range(1, 5)]
    report = h.run('FB_CONC'); out = next(Path(report['archive']).glob('runs/*/*'))
    e = json.loads((out / 'evidence.json').read_text())
    assert not report['ok'] and not e.get('crashes'), e
    data = json.loads((out / 'artifacts/capacity.json').read_text())
    u1, u2, u3 = data['first_three']
    assert u1['status'] == '未完成' and '无浏览器会话' in u1['reason']
    assert u1['run_status'] == 'succeeded' and '没有打开' in u1['assistant_reply']
    assert 'session_events' not in u1
    assert data['fourth_attempt']['status'] == '未执行'
    assert data['fourth_attempt']['reason'] == '前三路没占满'
    assert data['fourth_attempt']['rejected'] is False and h.clients[-1].n == 0
    for i, actor in [(2, u2), (3, u3)]:
        original = h.replay[0][i - 1]
        events = [ev for row in original.values() for ev in row['events']]
        session_count = sum(ev['type'] == 'sandbox.session' for ev in events)
        assert 'session_events' not in actor and 'assistant_reply' not in actor
        assert actor['session_id'] and actor['pages_visited'] >= 1
        assert actor['session_event_count'] == session_count
        assert actor['observations_path'] == f'u{i}/observations.json'
        assert actor['status'] == '已占用'
        assert (out / f'artifacts/session{i}.png').read_bytes().startswith(b'\x89PNG')
        assert json.loads((out / f'u{i}/observations.json').read_text()) == original
    grade = json.loads((out / 'grade.json').read_text())
    assert not grade['ok'] and grade['checks']
    assert all('name' in c and 'detail' in c for c in grade['checks'])

@pytest.mark.parametrize('target', ['pico-api', 'sandbox-worker', 'pi-runner', 'pico-pico-api-1'])
def test_browser_ops_targets_and_ttl(special, monkeypatch, target):
    ops = special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'}); calls = []
    config = {'Config': {'Env': ['PICO_SANDBOX_TTL_S=900']}, 'HostConfig': {}}
    def docker(method, path, **kw): calls.append(path); return config
    monkeypatch.setattr(ops, '_docker', docker)
    if target not in {'pico-api', 'sandbox-worker'}:
        with pytest.raises(ValueError): ops._replace(config, target)
    else:
        ops._replace(ops._inspect(target), target)
        assert ops._target(target)[0] in calls[0]
    assert ops.sandbox_ttl_seconds() == 900
    config['Config']['Env'] = []; assert ops.sandbox_ttl_seconds() == 1800

@pytest.mark.parametrize('method,suffix,status,code', [('GET', '', 200, ''), ('GET', '', 404, 'sandbox.session_not_found'), ('POST', '/destroy', 404, 'sandbox.session_not_found'), ('GET', '', 404, 'other'), ('GET', '/png', 200, ''), ('GET', '/png', 503, ''), ('POST', '/focus', 200, ''), ('POST', '/focus', 404, 'sandbox.session_not_found')])
def test_browser_http_probe(special, monkeypatch, capsys, method, suffix, status, code):
    def request(verb, url, **kw):
        assert verb == method and url == 'http://127.0.0.1:18801/v1/internal/sessions/own' + suffix
        assert kw['params'] == {'school_id': 'deep-eval', 'membership_id': 'uid'}
        assert kw['headers'] == {'x-pico-sandbox-token': 'synthetic'} and kw['trust_env'] is False
        if suffix == '/focus': assert kw['json'] == {'school_id': 'deep-eval', 'membership_id': 'uid', 'window_id': 'browser'}
        return httpx.Response(status, request=httpx.Request(verb, url), **({'content': b'PNG'} if suffix == '/png' and status == 200 else {'json': {'detail': {'code': code}}}))
    monkeypatch.setattr(special.httpx, 'request', request)
    monkeypatch.setenv('PICO_SANDBOX_PORT', '18801'); monkeypatch.setenv('PICO_SANDBOX_TOKEN', 'synthetic')
    monkeypatch.setattr(sys, 'argv', ['probe', 'uid', 'own', method, suffix])
    if suffix == '/focus': sys.argv.append(json.dumps({'school_id': 'deep-eval', 'membership_id': 'uid', 'window_id': 'browser'}))
    if status >= 400 and not (status == 404 and code == 'sandbox.session_not_found' and suffix in {'', '/destroy'}):
        with pytest.raises(httpx.HTTPStatusError): exec(special._SANDBOX_HTTP, {})  # noqa: S102 — offline repository HTTP probe
    else:
        exec(special._SANDBOX_HTTP, {})  # noqa: S102 — offline repository HTTP probe
        assert capsys.readouterr().out == ('PNG' if suffix == '/png' else 'null' if status == 404 else json.dumps({'detail': {'code': code}}, separators=(',', ':')))

@pytest.mark.parametrize('cid,mode', [('XL_TTL', 'stop'), ('FB_CONC', 'empty')])
def test_browser_interruption_and_empty_state(browser_harness, cid, mode):
    h = browser_harness; h.mode[0] = mode; report = h.run(cid)
    assert not report['ok'] and not h.sessions
    if cid == 'XL_TTL': assert h.clients[0].n == 1 and h.stops[0].is_set()
    else: assert h.calls[-1] == ('health', 'sandbox-worker')

@pytest.mark.parametrize('stop_now,deadline', [(True, 3000), (False, 2300)])
def test_ttl_idle_stop_and_deadline(special, tmp_path, stop_now, deadline, monkeypatch):
    stop = threading.Event()
    if stop_now: stop.set()
    monkeypatch.setattr(special, 'monotonic', lambda: 0)
    (tmp_path / 'observations.json').write_text(json.dumps({'1': {'events': [event('sandbox.session', session_id='old', focused_window_id='w', url='https://www.gov.cn/p')]}}))
    def forbidden(seconds): pytest.fail('interrupted/deadline idle must not start waiting')
    with pytest.raises(TimeoutError): special.ttl_idle({'wait_seconds': 2400, 'allowed_domains': ['www.gov.cn']}, tmp_path, lambda: at('22:00'), stop, deadline, forbidden)

@pytest.mark.parametrize('mode', ['destroy_error', 'cleanup_error'])
def test_review_capacity_retains_screenshots(browser_harness, mode):
    h = browser_harness; h.mode[0] = mode; report = h.run('FB_CONC')
    out = next(Path(report['archive']).glob('runs/*/*'))
    assert not report['ok'] and not h.sessions and len(h.guards) == 4
    assert len([c for c in h.calls if c[0] == 'cleanup']) == 4
    assert all((out / f'artifacts/session{i}.png').read_bytes().startswith(b'\x89PNG') for i in (1, 2, 3))
    b = json.loads((out / 'artifacts/capacity.json').read_text())
    assert b['fourth_attempt']['rejected'] and h.calls[-1] == ('health', 'sandbox-worker')

def test_review_ttl_rejects_wrong_focus(browser_harness, monkeypatch):
    h = browser_harness
    monkeypatch.setattr(h.ops, 'sandbox_focus', lambda *args: None)
    report = h.run('XL_TTL')
    assert not report['ok'] and not any(c[0] == 'png' for c in h.calls)

def test_review_focus_transport(special, monkeypatch):
    def docker(args, **kw):
        assert args[:3] == ['docker', 'exec', 'ruler-offline-sb']
        assert args[6:10] == ['uid', 'sid', 'POST', '/focus'] and kw['timeout'] == 10
        assert json.loads(args[-1]) == {'school_id': 'deep-eval', 'membership_id': 'uid', 'window_id': 'browser'}
        return b'{"focused_window_id":"browser"}'
    monkeypatch.setattr(special.subprocess, 'check_output', docker)
    assert special.StackOps({'stack': 'offline', 'base': 'http://127.0.0.1:18800'}).sandbox_focus('uid', 'sid', 'browser') == {'focused_window_id': 'browser'}


@pytest.mark.parametrize('cid', ['DF1_RECOVER', 'DR1', 'XL_TTL', 'FB_CONC'])
def test_success_without_stop_needs_no_raw_bill(special, tmp_path, cid):
    runs = {str(i): {'run': {'status': 'succeeded'}, 'events': []} for i in range(4)}
    (tmp_path / 'observations.json').write_text(json.dumps(runs))
    e = {'status': 'succeeded'}
    bills = {rid: {'points': '1'} for rid in runs}
    special.finish({'id': cid}, tmp_path, e, bills)
    assert not e.get('reconciliation_error')
    assert all('raw_reconciliation' not in bill for bill in bills.values())


@pytest.mark.parametrize('kind', ['spend', 'wall'])
@pytest.mark.parametrize('missing', [0, 1])
def test_each_pause_requires_own_evidence(special, kind, missing):
    events = []
    for i, at in enumerate([100, 150]):
        if i:
            events.append(resume())
        if i != missing:
            events.append(stop_evidence(kind, at, [99]))
        events.append(event('run.status', code=kind + '.stop', status='succeeded'))
    check = special.stop_evidence_check(events, kind=kind)
    assert not check['ok'] and check['after_count'] is None


@pytest.mark.parametrize('first,second', [('wall', 'spend'), ('spend', 'wall')])
def test_cross_limit_snapshots_in_same_run(special, first, second):
    events = [stop_evidence(first, 100, [99]), event('run.status', code=first + '.stop'),
              resume(), stop_evidence(second, 150, [99, 101, 120, 130]),
              event('run.status', code=second + '.stop')]
    assert special.stop_evidence_check(events, kind=first)['after_count'] == 1
    assert special.stop_evidence_check(events, kind=second)['after_count'] == 0


def test_other_run_cannot_supply_missing_snapshot(special, tmp_path):
    runs = {'a': {'events': [stop_evidence('wall', 100, [99]), event('run.status', code='wall.stop')]},
            'b': {'events': [event('run.status', code='wall.stop')]}}
    (tmp_path / 'observations.json').write_text(json.dumps(runs))
    e = {'status': 'succeeded'}
    special.finish({'id': 'CAP1'}, tmp_path, e, {rid: raw_bill('1', rid) for rid in runs})
    assert e['stop_evidence_failed'] and e['model_calls_after_stop'] is None


@pytest.mark.parametrize('raw,exported,ok', [('49', '49', False), ('50', '49', True)])
def test_cap2_only_verified_usage_counts(harness, doc, raw, exported, ok):
    def configure(c):
        c.billing = lambda rid, **kw: {**raw_bill(raw, rid), 'points': exported}
    harness.ops.configure_client = configure
    events = [stop_evidence('spend', 100, [99]), event('run.spend', millipoints=50000),
              event('run.status', code='spend.stop')]
    report = harness.run([case(doc, 'CAP2', events=events)])
    assert report['ok'] is ok
    assert evidence(report)['billed_millipoints'] == int(raw) * 1000
    summary = json.loads((Path(report['archive']) / 'summary.json').read_text())
    assert summary['cases']['CAP2']['total_points'] == raw


@pytest.mark.parametrize('cid,kind', [('CAP1', 'wall'), ('CAP2', 'spend')])
@pytest.mark.parametrize('fault', ['none', 'no_journal', 'timeout', 'auth', 'probe'])
def test_stack_after_guard_independent_ledger(harness, driver, offline, doc, monkeypatch,
                                               cid, kind, fault):
    real_stack = driver._module('guard_billing', 'scripts/pico_deep_eval_stack.py')
    monkeypatch.setattr(driver.stack, 'execution_guard', real_stack.execution_guard)
    raw = raw_bill('50', '1')
    calls = []
    def probe(args, **kw):
        action, rid = args[-2:]
        assert rid == '1'
        if action == 'usage_events':
            if fault == 'probe': raise TimeoutError('sensitive')
            return json.dumps({'events': raw['pico_events']})
        if action == 'isolated_settle':
            if fault == 'auth': raise PermissionError('sensitive')
            return '{}'
        assert action == 'isolated_debits'
        if fault == 'timeout': raise TimeoutError('sensitive')
        if fault == 'no_journal': raise FileNotFoundError('sensitive')
        return json.dumps({'rows': raw['edu_rows']})
    monkeypatch.setattr(driver.subprocess, 'check_output', probe)
    def configure(c):
        def handle(request):
            assert c.client.is_closed and not c.monitor.client.is_closed
            assert request.url.path == '/v1/usage/points'
            calls.append('settlement')
            return httpx.Response(200, json={'phase': 'settled', 'points': '50'})
        c.stack, c.base, c.headers = 'offline', 'http://offline', {}
        c.client = httpx.Client(transport=httpx.MockTransport(handle))
        c.monitor = NS(client=httpx.Client(transport=httpx.MockTransport(handle)),
                       tasks=c.tasks, run=c.run, events=c.events, artifacts=c.artifacts)
        c._workspace_key = lambda conv: 'offline'
        c.container_runs = lambda conv: {}
        c.close_sandbox = lambda ids, deadline: {}
        c.billing = lambda rid, **kw: real_stack._StackPico.billing(c, rid, **kw)
    harness.ops.configure_client = configure
    events = [stop_evidence(kind, 100, [99]), event('run.status', code=kind + '.stop')]
    report = harness.run([case(doc, cid, chat_elapsed=300, events=events, rounds=2)])
    assert calls == ['settlement'] * 2 and len(offline.clients) == 2
    assert report['ok'] is (fault == 'none')
    for out in Path(report['archive']).glob('runs/*/*'):
        e = json.loads((out / 'evidence.json').read_text())
        bill = json.loads((out / 'billing.json').read_text())['1']
        assert not e.get('crashes') and 'sensitive' not in str((bill, e))
        assert bill['raw_reconciliation']['ok'] is (fault == 'none')
        if fault in {'timeout', 'auth', 'probe'}:
            side = 'pico' if fault == 'probe' else 'isolated'
            error = 'PermissionError' if fault == 'auth' else 'TimeoutError'
            assert f'1:{side}:{error}' in e['billing_errors']
            assert bill['pico_points' if side == 'pico' else 'edu_points'] == 'unknown'


def test_state_failed_settlement_does_not_read_old_debits(harness, doc, driver, monkeypatch):
    calls = []
    def configure(c):
        c.billing = lambda rid, **kw: {'points': '0', 'pico_events': []}
    harness.ops.configure_client = configure
    def probe(client, rid, action):
        calls.append(action)
        raise TimeoutError('sensitive')
    monkeypatch.setattr(driver, '_stack_probe', probe)
    monkeypatch.setattr(driver, '_post_state_debits',
                        lambda client, rid: probe(client, rid, 'isolated_settle'))
    events = [stop_evidence('wall', 100, []), event('run.status', code='wall.stop')]
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=events)])
    assert not report['ok'] and calls == ['isolated_settle']
    assert evidence(report)['billing_errors'] == ['1:isolated:TimeoutError']


@pytest.mark.parametrize('points,ok', [('0', True), ('1', False)])
def test_isolated_failure_zero_without_wallet(harness, doc, points, ok):
    def configure(c):
        c.billing = lambda rid, **kw: {'points': points, 'pico_events': raw_bill(points, rid)['pico_events']}
    harness.ops.configure_client = configure
    report = harness.run([case(doc, 'DF1_EXHAUST')])
    assert report['ok'] is ok
    assert bool(evidence(report).get('billing_overcharges')) is not ok


def test_stack_never_queries_drill_wallet(harness, doc, special):
    calls = []
    def configure(c):
        c.billing = lambda rid, **kw: {'points': '50', 'pico_events': raw_bill('50', rid)['pico_events']}
    harness.ops.configure_client = configure
    ledger = NS(cfg=NS(school_id=special.edu.DRILL_SCHOOL_ID),
                edu_ledger=lambda rid: calls.append(rid) or raw_bill('50', rid))
    events = [stop_evidence('spend', 100, []), event('run.status', code='spend.stop')]
    report = harness.run([case(doc, 'CAP2', events=events)], edu_ledger_client=ledger)
    assert not calls and not report['ok']


@pytest.mark.parametrize('marker', [
    event('run.resumed', at=120), event('run.continue', at=120), event('run.continued', at=120),
    event('run.status', status='running', at=120), event('run.status', status='queued', at=120),
    event('run.status', status='preparing', at=120), {'resume_at': 120}, {'resumed_at': 120},
])
def test_only_real_resume_ends_pause(special, marker):
    stop = stop_evidence('wall', 100, [130])
    events = [stop, event('run.status', code='wall.stop')]
    if 'type' in marker:
        events.append({**marker, 'created_at': '1970-01-01T00:02:00'})
    else:
        stop['payload'].update(marker)
    assert special.stop_evidence_check(events)['after_count'] == 1


def test_resume_uses_persisted_timestamp(special):
    events = [stop_evidence('wall', 100, [110, 120, 130]),
              {**event('run.resume', at=105), 'created_at': '1970-01-01T00:02:00'}]
    assert special.stop_evidence_check(events)['after_count'] == 1


def test_later_snapshot_cannot_imply_resume(special):
    events = [stop_evidence('wall', 100, [99]), event('run.status', code='wall.stop'),
              event('run.status', status='running'), stop_evidence('spend', 150, [99, 130]),
              event('run.status', code='spend.stop')]
    assert special.stop_evidence_check(events, kind='wall')['after_count'] == 1


def test_settled_stack_without_raw_usage_is_not_zero(harness, doc):
    def configure(c):
        c.billing = lambda rid, **kw: {'phase': 'settled', 'points': '1',
                                      'pico_events': [], 'edu_rows': []}
    harness.ops.configure_client = configure
    events = [stop_evidence('wall', 100, []), event('run.status', code='wall.stop')]
    report = harness.run([case(doc, 'CAP1', chat_elapsed=300, events=events)])
    assert not report['ok'] and evidence(report)['reconciliation_error']


def test_failed_run_does_not_ignore_actual_debit(harness, doc):
    def configure(c):
        c.billing = lambda rid, **kw: {**raw_bill('0', rid), 'edu_rows': raw_bill('1', rid)['edu_rows']}
    harness.ops.configure_client = configure
    report = harness.run([case(doc, 'DF1_EXHAUST')])
    assert not report['ok'] and evidence(report)['billing_overcharges'] == 1


@pytest.fixture
async def isolated_db(pico_db):
    """A released run and unrelated charges in the same throwaway stack."""
    from app.db import RunRow, TaskRow, UsageEventRow
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    engine = create_async_engine(f'sqlite+aiosqlite:///{pico_db}')
    async with AsyncSession(engine) as session:
        for rid, member in [('1', 'teacher-a'), ('2', 'teacher-b')]:
            task = TaskRow(school_id='deep-eval', membership_id=member)
            session.add(task)
            await session.flush()
            session.add(RunRow(id=rid, task_id=task.id, status='succeeded'))
            await session.flush()
            for n, tokens in enumerate([30000, 70000]):
                key = f'{rid}-{n}'
                session.add(UsageEventRow(id=key, idempotency_key=key, school_id=task.school_id,
                    membership_id=member, run_id=rid, kind='llm', model='gpt-5.6-sol',
                    prompt_tokens=tokens, completion_tokens=0, total_tokens=tokens))
        await session.commit()
    await engine.dispose()
    return pico_db.with_name('deep-eval-debits.sqlite')


@pytest.mark.parametrize('cid,kind', [('CAP1', 'wall'), ('CAP2', 'spend')])
@pytest.mark.parametrize('mixed,fault', [(False, ''), (True, ''), (False, 'missing'),
                                         (True, 'duplicate'), (False, 'swap')])
def test_isolated_pause_debits(harness, driver, doc, monkeypatch, isolated_db, samples,
                               cid, kind, mixed, fault):
    import io
    import sqlite3
    from contextlib import closing, redirect_stdout

    import test_pico_deep_eval_edu as drill

    # Only replace Docker transport. Run the actual container code and alter the
    # committed debits, never the raw usage probe or the reconciliation result.
    def docker(args, **kwargs):
        assert args[:5] == ['docker', 'exec', 'ruler-offline-api', 'python', '-c']
        if args[-2] == 'isolated_settle':
            assert harness.ops.active
        if args[-2] == 'isolated_debits':
            assert not harness.ops.active
            with closing(sqlite3.connect(isolated_db)) as db, db:
                assert db.execute('SELECT * FROM accounts').fetchall() == [('teacher-a', -50000)]
                if fault == 'missing':
                    db.execute("DELETE FROM debits WHERE pico_event_id='1-1'")
                elif fault == 'duplicate':
                    db.execute("INSERT INTO debits SELECT * FROM debits WHERE pico_event_id='1-0'")
                elif fault == 'swap':
                    db.execute("UPDATE debits SET points=CASE pico_event_id WHEN '1-0' "
                               "THEN '35' ELSE '15' END")
        with monkeypatch.context() as m, redirect_stdout(io.StringIO()) as output:
            m.setattr(sys, 'argv', ['-c', *args[6:]])
            m.setattr(sys, 'path', sys.path.copy())
            exec(args[5], {})  # noqa: S102 — offline repository probe
            return output.getvalue()
    monkeypatch.setattr(driver.subprocess, 'check_output', docker)
    def configure(c):
        c.stack = 'offline'
        c.billing = lambda rid, **kw: {'phase': 'settled', 'points': '49', 'run_id': rid}
    harness.ops.configure_client = configure
    events = [stop_evidence(kind, 100, [99]),
              event('run.status', status='succeeded', code=kind + '.stop')]
    plan = [case(doc, cid, chat_elapsed=300, events=events)]
    options = {}
    if mixed:
        cfg = driver.edu_driver.EduConfig('https://edu.example', 'https://pico.example',
                                          driver.edu_driver.DRILL_SCHOOL_ID, 'drill.teacher')
        account = drill.ledger()
        account.cfg = cfg
        options.update(edu_config=cfg, edu_ledger_client=account,
                       browser_runner=drill.browser(samples, []))
        plan.append(case(doc, 'E2'))
    report = harness.run(plan, **options)
    out = next(Path(report['archive']).glob(f'runs/{cid}/*'))
    bill = json.loads((out / 'billing.json').read_text())['1']
    assert [e['id'] for e in bill['pico_events']] == ['1-0', '1-1']
    assert report['ok'] is (not fault), bill
    assert bill['ledger_mode'] == 'isolated'
    assert bill['raw_reconciliation']['ok'] is (not fault)
    assert len(bill['edu_rows']) == {'missing': 1, 'duplicate': 3}.get(fault, 2)
    if not fault:
        assert Decimal(bill['points']) == 50
    if mixed:
        assert set(account.raw_rows) == {'run-2'}


def test_no_test_debit_cannot_be_created_by_reconciliation(driver, monkeypatch):
    calls, rows = [], []
    raw = raw_bill('50', '1')

    def probe(client, rid, action):
        calls.append(action)
        if action == 'isolated_settle':
            rows.extend(raw['edu_rows'])
        return {'events': raw['pico_events'], 'rows': rows}

    monkeypatch.setattr(driver, '_stack_probe', probe)
    bill = {'phase': 'settled', 'points': '50'}
    driver._collect_state_bill('1', bill, NS(), {'run': {'status': 'paused'}}, [])
    assert not driver.edu_driver.raw_billing_reconciliation(bill)['ok']
    assert calls == ['isolated_debits', 'usage_events']
