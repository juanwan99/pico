"""B2a offline contracts: real graders, synthetic deliveries, no browser/network/Docker."""
import csv
import importlib
import json
import shutil
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pico_deep_eval_runner as runner
import pytest
from test_pico_deep_eval_checkers_rest import samples as synthetic_samples
from test_pico_deep_eval_stack import client as synthetic_client

samples = synthetic_samples
@pytest.fixture
def edu(): return importlib.import_module('pico_deep_eval_edu')
@pytest.fixture
def cfg(edu): return edu.EduConfig('https://edu.example', 'https://pico.example', edu.DRILL_SCHOOL_ID, 'drill.teacher')
def read(path): return json.loads(path.read_text())
def rows(): return [{'case_id': f'E{i}', 'run_id': f'run-{i}', 'status': 'succeeded', 'pico_points': '0.100000000000000001', 'edu_points': '0.100000000000000001'} for i in range(1, 9)] + [{'case_id': 'E5', 'run_id': 'stopped', 'status': 'stopped', 'pico_points': '0', 'edu_points': '0', 'model_calls_after_stop': 0}]
def ledger():
    client = synthetic_client.__wrapped__(); client.tasks = lambda conv: []; post = client.client.post
    def cancel(*a, **kw): response = post(*a, **kw); response.request = runner.httpx.Request('POST', a[0]); return response
    original_run = client.run
    client.run = lambda rid: {'id': rid, 'status': 'cancelled'} if rid == 'stopped' else original_run(rid)
    client.events = lambda rid: [{'type': 'run.status', 'payload': {'status': 'cancelled'}}] if rid == 'stopped' else []
    client.client.post = cancel; return NS(pico_billing=lambda rid, **kw: {'points': '0' if rid == 'stopped' else '0.100000000000000001'}, edu_ledger=lambda rid: {'points': '0' if rid == 'stopped' else '0.100000000000000001'}, lifecycle=lambda *a: client)
def browser(samples, seen, **changes):
    def call(spec, *, checkpoint, stop):
        seen.append(spec); cid = spec['case_id']; source, _, evidence, _ = samples[cid]
        checkpoint({'type': 'session', 'conversation_id': cid})
        if cid == 'E5':
            checkpoint({'type': 'run', 'run_id': 'stopped', 'status': 'running'})
            assert checkpoint({'type': 'stopped', 'run_id': 'stopped'})['continue']
        out = Path(spec['out_dir']); shutil.copytree(source, out / 'artifacts', dirs_exist_ok=True)
        (out / 'screen.png').write_bytes(b'\x89PNG\r\n\x1a\n'); (out / 'trace.har').write_text('{}')
        result = {**evidence, 'conversation_id': cid, 'run_ids': [f'run-{cid[1:]}'],
                  'run_statuses': {f'run-{cid[1:]}': 'succeeded'}, 'completed_turns': len(spec['turns'])}
        if cid == 'E5': result['run_ids'].insert(0, 'stopped'); result['run_statuses']['stopped'] = 'stopped'; result['stopped_run_id'] = 'stopped'
        for rid, status in result['run_statuses'].items(): checkpoint({'type': 'run', 'run_id': rid, 'status': status})
        return {**result, **changes}
    return call
def execute(edu, cfg, tmp_path, cases, browser_runner, **kw):
    result = runner._execute(cases[0], 1, tmp_path, None, runner.generators.load_cases()['meta'], kw.pop('clock', lambda: datetime(2026, 12, 4, 22, tzinfo=runner.cli.BJ)), threading.Event(), 20261203, edu_config=cfg, browser_runner=browser_runner, edu_ledger_client=kw.pop('edu_ledger_client', ledger()), residual_checker=kw.pop('residual_checker', lambda *args: {'workspace_idle': True, 'residual_locks_after_stop': 0, 'residual_containers_after_stop': 0}), **kw)
    return {'archive': str(tmp_path), **result}
@pytest.mark.parametrize('field,value', [('school_id', 'other'), ('login_name', 'teacher'), ('edu_base', ''), ('pico_ui_base', '')])
def test_guard(edu, cfg, field, value):
    from dataclasses import replace
    with pytest.raises(ValueError): edu.validate_edu_config(replace(cfg, **{field: value}))
    edu.validate_edu_config(cfg)
@pytest.mark.parametrize('cid', [f'E{i}' for i in range(1, 9)])
def test_real_grader_and_secret_free_archive(edu, cfg, samples, tmp_path, monkeypatch, cid):
    monkeypatch.setenv('EDU_ACCEPT_PASSWORD', 'secret-offline-password'); seen = []
    result = execute(edu, cfg, tmp_path, [samples[cid][3]], browser(samples, seen))
    out = next(Path(result['archive']).glob(f'runs/{cid}/*')); e = read(out / 'evidence.json')
    assert result['ok'] is (cid != 'E8'), read(out / 'grade.json'); assert e['evidence_artifacts_present'] and e['run_ids']
    if cid == 'E5': assert e['workspace_idle'] is True and e['stop_checkpoint_verified']
    for name in ('meta', 'evidence', 'billing'):
        assert 'secret-offline-password' not in (out / f'{name}.json').read_text()
    assert read(out / 'billing.json')['case_id'] == cid
    for spec in seen:
        assert all(Path(p).name != 'truth.json' and Path(p).is_file() for p in spec['attachments'])
        assert len(spec['attachments']) == (1 if cid == 'E1' else 3 if cid == 'E6' else 0)
        assert spec['school_id'] == edu.DRILL_SCHOOL_ID and spec['timeout_s'] > 0
    if cid == 'E8': assert '禁止登录' in seen[0]['turns'][0]['prompt'] and 'www.gov.cn' in seen[0]['turns'][0]['prompt']
@pytest.mark.parametrize('cid,change', [('E2', {'sse_disconnects': 1}), ('E2', {'proxy_errors': 1}),
    ('E3', {'same_session_reconnected': False}), ('E4', {'context_b_isolated': False}),
    ('E7', {'versions_verified': ['v1']}), ('E1', {'crashes': 1}), ('E1', {'billing_overcharges': 1}),
    ('E1', {'reconciliation_error': 1})])
def test_reliability_negative(edu, cfg, samples, tmp_path, cid, change):
    result = execute(edu, cfg, tmp_path, [samples[cid][3]], browser(samples, [], **change))
    assert not result['ok']; assert not read(next(Path(result['archive']).glob('runs/*/*/grade.json')))['ok']
@pytest.mark.parametrize('missing', ['screen.png', 'trace.har', 'artifacts/versions/v2/plan.xlsx', 'artifacts/plan.docx'])
def test_missing_independent_artifacts(edu, cfg, samples, tmp_path, missing):
    fake = browser(samples, [])
    def call(spec, **kw):
        receipt = fake(spec, **kw); (Path(spec['out_dir']) / missing).unlink(); return receipt
    result = execute(edu, cfg, tmp_path, [samples['E7'][3]], call)
    e = read(next(Path(result['archive']).glob('runs/*/*/evidence.json')))
    assert not e['evidence_artifacts_present'] and not result['ok']
    assert read(next(tmp_path.glob('runs/*/*/grade.json')))['reliability_failures']
def test_model_files_cannot_supply_browser_evidence(edu, cfg, samples, tmp_path):
    fake = browser(samples, [])
    def call(spec, **kw):
        receipt = fake(spec, **kw); out = Path(spec['out_dir'])
        for name in ('screen.png', 'trace.har'): (out / name).rename(out / 'artifacts' / name)
        return receipt
    assert not execute(edu, cfg, tmp_path, [samples['E1'][3]], call)['ok']
@pytest.mark.parametrize('residual', [None, {'workspace_idle': True, 'residual_locks_after_stop': 1, 'residual_containers_after_stop': 0},
    {'workspace_idle': True, 'residual_locks_after_stop': 0, 'residual_containers_after_stop': 1}, {'workspace_idle': False, 'residual_locks_after_stop': 0, 'residual_containers_after_stop': 0}])
def test_stop_residuals(edu, cfg, samples, tmp_path, residual):
    calls = []
    def check(*args): calls.append(args); return residual
    result = execute(edu, cfg, tmp_path, [samples['E5'][3]], browser(samples, []), residual_checker=check if residual else None)
    assert not result['ok'] and not next(tmp_path.glob('runs/*/*')).joinpath('artifacts').exists()
    if residual: assert calls[0] == ('E5', 'stopped', cfg)
def test_stop_run_must_be_in_billing(edu, cfg, samples, tmp_path):
    fake = browser(samples, [])
    def call(spec, **kw):
        receipt = fake(spec, **kw); receipt['run_ids'].remove('stopped'); return receipt
    assert not execute(edu, cfg, tmp_path, [samples['E5'][3]], call)['ok']
@pytest.mark.parametrize('attachment', ['truth.json', '../truth.json', 'link.xlsx'])
def test_truth_blocked(edu, cfg, samples, tmp_path, attachment):
    root = tmp_path / 'inputs'; root.mkdir(); (root / 'link.xlsx').symlink_to(tmp_path / 'truth.json')
    (tmp_path / 'truth.json').write_text('{}')
    case = {**samples['E1'][3], 'turns': [{'prompt': 'synthetic', 'attachments': [attachment]}]}
    with pytest.raises(ValueError):
        edu.run_browser_case({**case, **cfg.__dict__, 'inputs_dir': root}, tmp_path, time.monotonic() + 10,
                             browser_runner=lambda spec: pytest.fail('truth reached browser'))
@pytest.mark.parametrize('mode', ['result', 'timeout', 'exit'])
def test_browser_process_protocol(edu, cfg, samples, tmp_path, monkeypatch, mode):
    import sys
    from contextlib import nullcontext
    script = tmp_path / 'scripts/pico_deep_eval_browser.mjs'; spec = {**samples['E2'][3], **cfg.__dict__}
    monkeypatch.setattr(edu, 'ROOT', tmp_path)
    with pytest.raises(FileNotFoundError): edu.run_browser_case(spec, tmp_path, time.monotonic() + 5)
    script.parent.mkdir(); script.write_text('// protocol fixture')
    processes = []; launch = edu.subprocess.Popen
    def popen(args, **kw):
        assert args == ['node', str(script)] and kw['start_new_session']
        code = "import sys,json,time; p=json.loads(sys.stdin.readline()); assert 'password' not in p; " + ("print(json.dumps({'type':'result','evidence':{'status':'succeeded'}}),flush=True); time.sleep(30)" if mode == 'result' else "time.sleep(30)" if mode == 'timeout' else "sys.exit(1)")
        p = launch([sys.executable, '-c', code], **kw); processes.append(p); return p
    monkeypatch.setattr(edu.subprocess, 'Popen', popen)
    with nullcontext() if mode == 'result' else pytest.raises((TimeoutError, edu.subprocess.CalledProcessError)):
        assert edu.run_browser_case(spec, tmp_path, time.monotonic() + (.15 if mode == 'timeout' else 5))['status'] == 'succeeded'
    assert processes[0].poll() is not None
def test_wallet_and_collection(edu, cfg):
    def get(url, **kw):
        assert url == f'{cfg.edu_base}/api/v1/schools/{cfg.school_id}/ai/wallet'
        assert kw['headers']['Authorization'] == 'Bearer offline-token'
        return NS(raise_for_status=lambda: None, json=lambda: {'balance': '1.000'})
    assert edu.fetch_wallet_snapshot(cfg, 'offline-token', http_get=get) == {'balance': '1.000'}
    bill = edu.collect_case_billing({'id': 'E5'}, ['stopped', 'run-5'], {'stopped': 'stopped', 'run-5': 'succeeded'}, pico_billing_fn=ledger().pico_billing, edu_ledger_fn=ledger().edu_ledger)
    assert [r['status'] for r in bill['runs']] == ['stopped', 'succeeded']; assert bill['runs'][1]['pico_points'] == '0.100000000000000001'
@pytest.mark.parametrize('value', [None, '', 'unknown', {'points': '0', 'tokens_unknown': True}])
def test_collection_missing_points(edu, value):
    bill = edu.collect_case_billing({'id': 'E1'}, ['run'], {'run': 'succeeded'}, pico_billing_fn=lambda *a, **kw: value, edu_ledger_fn=lambda *a: value)
    assert bill['runs'][0]['pico_points'] == bill['runs'][0]['edu_points'] == 'unknown'
@pytest.mark.parametrize('change', [{}, {'edu_points': 'unknown'}, {'pico_points': None}, {'edu_points': ''},
    {'tokens_unknown': True}, {'edu_points': '0.2'}, {'status': 'failed'}, {'status': 'paused'},
    {'status': 'cancelled'}, {'status': 'canceled'}, {'status': 'stopped'}, {'status': 'aborted'}, {'status': 'interrupted'}])
def test_reconciliation_exact_and_unknown(edu, tmp_path, change):
    records = rows(); records[0].update(change); e = {}; target = tmp_path / 'artifacts'; target.mkdir()
    (target / 'reconciliation.csv').write_text('model forged pass')
    edu.reconcile_e_batch(tmp_path, records, target, e)
    output = list(csv.DictReader((target / 'reconciliation.csv').open()))
    assert len(output) == 9 and output == sorted(output, key=lambda r: (r['case_id'], r['run_id']))
    assert (e['reconciliation_error'] > 0) is bool(change)
    assert bool(e.get('billing_overcharges')) is ('status' in change)
    if change.get('tokens_unknown') or any(v in (None, '', 'unknown') for v in change.values()):
        assert 'unknown' in (output[0]['pico_points'], output[0]['edu_points'])
@pytest.mark.parametrize('missing', range(1, 9))
def test_missing_case_and_empty_batch(edu, tmp_path, missing):
    e = {}; edu.reconcile_e_batch(tmp_path, [r for r in rows() if r['case_id'] != f'E{missing}'], tmp_path, e)
    assert e['reconciliation_error'] > 0
    edu.reconcile_e_batch(tmp_path, [], tmp_path, e); assert e['reconciliation_error'] >= 8
def test_archive_merge_keeps_repeated_rows(edu, tmp_path):
    path = tmp_path / 'runs/E1/r1-old/billing.json'; path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'case_id': 'E1', 'runs': [rows()[0]]}))
    e = {}; edu.reconcile_e_batch(tmp_path, rows(), tmp_path, e)
    assert e['reconciliation_error'] == 0; assert len(list(csv.DictReader((tmp_path / 'reconciliation.csv').open()))) == 10
def test_all_cases_reconcile_after_e8_download_and_settlement(edu, cfg, samples, tmp_path):
    for i in range(1, 9):
        assert execute(edu, cfg, tmp_path, [samples[f'E{i}'][3]], browser(samples, []))['ok']
    path = next(tmp_path.glob('runs/E8/*/artifacts/reconciliation.csv'))
    records = list(csv.DictReader(path.open()))
    assert len(records) == 9 and {r['case_id'] for r in records} == {f'E{i}' for i in range(1, 9)}
    assert all(r['match'] == 'true' for r in records)
def test_edu_window_overlap(edu, cfg, samples, tmp_path):
    times = iter([datetime(2026, 12, 4, 22, tzinfo=runner.cli.BJ)] + [datetime(2026, 12, 5, 4, tzinfo=runner.cli.BJ)] * 2)
    assert not execute(edu, cfg, tmp_path, [samples['E1'][3]], browser(samples, []), clock=lambda: next(times))['ok']
    assert read(next(tmp_path.glob('runs/*/*/evidence.json')))['window_overlap']
def test_full_group_report(edu, cfg, samples, tmp_path):
    result = runner.run_plan([samples[f'E{i}'][3] for i in range(1, 9)], runner.generators.load_cases()['meta'], tmp_path, edu_config=cfg, browser_runner=browser(samples, []), edu_ledger_client=ledger(),
        residual_checker=lambda *args: {'workspace_idle': True, 'residual_locks_after_stop': 0, 'residual_containers_after_stop': 0}, clock=lambda: datetime(2026, 12, 4, 22, tzinfo=runner.cli.BJ), gate=lambda *args: (True, 'offline'))
    root = Path(result['archive']); summary = read(root / 'summary.json')
    assert result['ok'] and summary['ok'] and summary['delivery_groups']['E']['pass_rate'] == 1
    assert summary['valid_runs'] == 8 and not summary['reliability_incidents']; assert len(list(csv.DictReader((root / 'runs.csv').open()))) == 8 and 'E8' in (root / 'report.md').read_text()
    epath = next(root.glob('runs/E8/*/evidence.json')); evidence = read(epath); evidence['reconciliation_error'] = 1
    epath.write_text(json.dumps(evidence)); assert not runner.report_mod.write_report(root)['delivery_groups']['E']['ok']
def test_cli_config_only_for_live_edu(edu, cfg, monkeypatch, tmp_path):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None): return cls(2026, 12, 4, 22, tzinfo=runner.cli.BJ)
    monkeypatch.setattr(runner.cli, 'datetime', Frozen); monkeypatch.setattr(runner.cli, 'read_mem_available_mb', lambda: 16384)
    seen = []
    monkeypatch.setattr(runner, 'run_plan', lambda *a, **kw: seen.append(kw) or {'ok': True, 'archive': str(tmp_path)})
    assert runner.cli.main(['--cases', 'E1', '--dry-run']) == 0 and not seen
    with pytest.raises(SystemExit): runner.cli.main(['--cases', 'E1'])
    args = ['--cases', 'E1', '--edu-base', cfg.edu_base, '--pico-ui-base', cfg.pico_ui_base, '--edu-login', cfg.login_name]
    for extra in ([], ['--edu-ledger-cmd', 'synthetic-ledger'], ['--pico-probe-cmd', 'synthetic-probe']):
        with pytest.raises(SystemExit): runner.cli.main(args + extra)
    assert runner.cli.main(args + ['--edu-ledger-cmd', 'synthetic-ledger', '--pico-probe-cmd', 'synthetic-probe']) == 0
    assert seen[0]['edu_config'] == cfg
    assert seen[0]['edu_ledger_client'] and callable(seen[0]['residual_checker'])
    seen.clear()
    monkeypatch.setenv('PICO_DEEP_EVAL_EDU_LEDGER_CMD', 'synthetic-ledger')
    monkeypatch.setenv('PICO_DEEP_EVAL_PICO_PROBE_CMD', 'synthetic-probe')
    assert runner.cli.main(args) == 0 and seen[0]['edu_ledger_client']
    assert runner.cli.main(['--cases', 'E1', '--dry-run']) == 0
    seen.clear()
    assert runner.cli.main(['--cases', 'FB1', '--stack', 'synthetic']) == 0
    assert seen[0]['edu_config'] is None
def test_failure_does_not_archive_secret_exception(edu, cfg, samples, tmp_path):
    def fail(spec, **kw): raise RuntimeError('secret-password Bearer secret-token private ledger')
    result = execute(edu, cfg, tmp_path, [samples['E1'][3]], fail)
    e = read(next(tmp_path.glob('runs/*/*/evidence.json')))
    assert not result['ok'] and e['crashes'] == 1 and e['error_message'] == 'RuntimeError'
@pytest.mark.parametrize('mode', ['crash', 'deadline', 'memory'])
def test_review_cleanup(edu, cfg, samples, tmp_path, monkeypatch, mode):
    from datetime import timedelta
    account = ledger(); client = account.lifecycle(); started = datetime(2026, 12, 4, 22, tzinfo=runner.cli.BJ); monkeypatch.setattr(runner.stack.subprocess, 'check_output', lambda *a, **kw: pytest.fail('Docker forbidden'))
    if mode == 'deadline': monkeypatch.setattr(runner.cli, '_night_bounds', lambda *a: (started, started, started + timedelta(seconds=.1)))
    def call(spec, *, checkpoint, stop):
        checkpoint({'type': 'session', 'conversation_id': 'conv'}); checkpoint({'type': 'run', 'run_id': 'live', 'status': 'running'}); client.running = True
        if mode == 'crash': raise RuntimeError('browser exited')
        assert stop.wait(2); raise TimeoutError('cancelled')
    result = execute(edu, cfg, tmp_path, [samples['E2'][3]], call, edu_ledger_client=account, mem_reader=lambda: 0 if mode == 'memory' and client.running else 16384)
    e = read(next(tmp_path.glob('runs/*/*/evidence.json')))
    assert not result['ok'] and client.cancelled and client.closed and not client.running
    assert e['lock_leaks'] == e['hung_or_zombies'] == 0; assert mode != 'memory' or 'MemAvailable' in e['error_message']
@pytest.mark.parametrize('fault', ['residual', 'pico', 'edu'])
def test_review_partial_billing(edu, cfg, samples, tmp_path, fault):
    account = ledger()
    def fail(*a, **kw): raise RuntimeError('secret billing failure')
    if fault != 'residual':
        key = 'pico_billing' if fault == 'pico' else 'edu_ledger'; original = getattr(account, key)
        setattr(account, key, lambda rid, **kw: fail() if rid == 'run-5' else original(rid, **kw))
    result = execute(edu, cfg, tmp_path, [samples['E5'][3]], browser(samples, []), edu_ledger_client=account, residual_checker=fail if fault == 'residual' else lambda *a: {'workspace_idle': True, 'residual_locks_after_stop': 0, 'residual_containers_after_stop': 0})
    out = Path(result['out']); bill = read(out / 'billing.json'); e = read(out / 'evidence.json')
    assert not result['ok'] and bill['runs'] and bill['runs'][0]['run_id'] == 'stopped'
    if fault != 'residual': assert len(bill['runs']) == 2 and [r[f'{fault}_points'] for r in bill['runs']] == ['0', 'unknown'] and e['billing_errors']
    if fault == 'pico': assert runner.report_mod.write_report(tmp_path)['cases']['E5']['total_points'] == 'unknown'
@pytest.mark.parametrize('change', [{'status': 'failed', 'sse_disconnects': 1},
    {'status': 'pending'}, {'sse_disconnects': 1}, {'proxy_errors': 1},
    {'run_statuses': {'run-2': 'succeeded', 'live': 'running'}},
    {'run_statuses': {'run-2': 'succeeded'}}, {}])
def test_review_receipt_and_cleanup_timeout_cancel(edu, cfg, samples, tmp_path, monkeypatch, change):
    account = ledger(); client = account.lifecycle(); calls = []; quiesce = runner.stack._quiesce
    client.container_runs = lambda conv: {}  # Only the receipt knows the active run ID.
    client.run = lambda rid: {'id': rid, 'status': ('running' if client.running else 'cancelled') if rid == 'live' else 'succeeded'}
    def bounded(client, conv, state, release_by, cancel=False, **kw):
        calls.append(cancel)
        if not cancel: raise TimeoutError('background run/resources did not terminate')
        return quiesce(client, conv, state, release_by, cancel=cancel, **kw)
    monkeypatch.setattr(runner.stack, '_quiesce', bounded); fake = browser(samples, [])
    def call(spec, **kw):
        receipt = fake(spec, **kw); client.running = True
        return {**receipt, 'run_ids': ['run-2', 'live'], 'run_statuses': {'run-2': 'succeeded', 'live': 'succeeded'}, **change}
    result = execute(edu, cfg, tmp_path, [samples['E2'][3]], call, edu_ledger_client=account)
    e = read(Path(result['out']) / 'evidence.json')
    assert not result['ok'] and client.cancelled and client.closed and not client.running
    assert calls[0] is bool(change) and calls[-1] is True
    assert e['lock_leaks'] == e['hung_or_zombies'] == 0 and 'live' in e['run_ids']
    assert 'live' in {r['run_id'] for r in read(Path(result['out']) / 'billing.json')['runs']}
@pytest.mark.parametrize('cid,rid,status,ok', [('E2', 'run-2', 'failed', False), ('E2', 'run-2', 'cancelled', False),
    ('E5', 'run-5', 'failed', False), ('E5', 'run-5', 'cancelled', False),
    ('E5', 'stopped', 'cancelled', True), ('E5', 'stopped', 'canceled', True), ('E5', 'stopped', 'failed', False)])
def test_review_server_terminal_authority(edu, cfg, samples, tmp_path, cid, rid, status, ok):
    account = ledger(); account.lifecycle().run = lambda key: {'id': key, 'status': status if key == rid else 'succeeded'}
    account.pico_billing = lambda *a, **kw: {'points': '0'}; account.edu_ledger = lambda *a: {'points': '0'}
    result = execute(edu, cfg, tmp_path, [samples[cid][3]], browser(samples, []), edu_ledger_client=account, mem_reader=lambda: 16384)
    e = read(Path(result['out']) / 'evidence.json'); assert result['ok'] is ok
    assert e['status'] == ('succeeded' if ok else status) and not e.get('crashes')
    assert read(Path(result['out']) / 'billing.json')['runs']
@pytest.mark.parametrize('cid', ['E2', 'E5'])
def test_review_receipt_without_optional_statuses(edu, cfg, samples, tmp_path, cid):
    fake = browser(samples, [])
    def call(spec, **kw):
        receipt = fake(spec, **kw); receipt.pop('run_statuses'); return receipt
    result = execute(edu, cfg, tmp_path, [samples[cid][3]], call, mem_reader=lambda: 16384)
    assert result['ok'] and not read(Path(result['out']) / 'evidence.json').get('crashes')


@pytest.mark.parametrize("status,paid,late,bad", [
    ("failed", "1", False, True), ("failed", "0", False, False),
    ("cancelled", "1", False, False), ("paused", "1", False, False),
    ("cancelled", "2", False, True), ("paused", "2", False, True),
    ("cancelled", "1", True, True), ("paused", "1", True, True)])
def test_stopped_usage_reconciliation(edu, status, paid, late, bad):
    record = {"run": {"status": status}, "events": [
        {"type": "run.status", "payload": {"status": status}},
        *([{"type": "agent.step", "payload": {"phase": "model"}}] if late else [])]}
    assert edu.billing_violation(record, "1" if status != "failed" else paid, paid) is bad


@pytest.mark.parametrize("status,paid,late,bad", [
    ("cancelled", "1", False, False), ("cancelled", "2", False, True),
    ("cancelled", "1", True, True)])
def test_e5_settles_spent_points_and_checks_stop_events(edu, cfg, samples, tmp_path, status, paid, late, bad):
    account = ledger()
    account.pico_billing = lambda rid, **kw: {"points": "1" if rid == "stopped" else "0"}
    account.edu_ledger = lambda rid: {"points": paid if rid == "stopped" else "0"}
    account.lifecycle().run = lambda rid: {"id": rid, "status": status if rid == "stopped" else "succeeded"}
    account.lifecycle().events = lambda rid: ([
        {"type": "run.status", "payload": {"status": status}},
        *([{"type": "agent.step", "payload": {"phase": "model"}}] if late else [])] if rid == "stopped" else [])
    result = execute(edu, cfg, tmp_path, [samples['E5'][3]], browser(samples, []), edu_ledger_client=account)
    assert result['ok'] is not bad
    e = read(Path(result['out']) / 'evidence.json')
    assert bool(e.get('billing_overcharges')) is bad


@pytest.mark.parametrize("late", [False, True])
def test_pause_resume_only_counts_calls_while_stopped(edu, late):
    record = {'run': {'status': 'paused'}, 'events': [
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:01',
         'payload': {'status': 'paused'}},
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:02',
         'payload': {'status': 'running'}},
        {'type': 'agent.step', 'created_at': '2026-12-11T10:00:03',
         'payload': {'phase': 'model'}},
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:04',
         'payload': {'status': 'paused'}},
        {'type': 'run.timing', 'created_at': '2026-12-11T10:00:06', 'payload': {
            'started_at': '2026-12-11T10:00:00',
            'ms': {'done': 6000}, 'llm_ms': [[3000, 3500], *([[5000, None]] if late else [])]}}]}
    assert edu.billing_violation(record, '1', '1') is late


@pytest.mark.parametrize("events,bad", [([], False),
    ([{"type": "agent.step", "payload": {"phase": "model"}}], True)])
def test_empty_stop_and_missing_stop_boundary(edu, events, bad):
    assert edu.billing_violation({'run': {'status': 'paused'}, 'events': events}, '0', '0') is bad


@pytest.mark.parametrize("status", ['cancelled', 'paused'])
@pytest.mark.parametrize("request_ms,bad", [(1000, False), (6000, True)])
def test_review4_buffered_step_uses_real_request_start(edu, status, request_ms, bad):
    record = {'run': {'status': status, 'ended_at': '2026-12-11T10:00:05'}, 'events': [
        {'type': 'run.cancel_requested', 'created_at': '2026-12-11T10:00:05', 'payload': {}},
        {'type': 'agent.step', 'created_at': '2026-12-11T10:00:09', 'payload': {'phase': 'model'}},
        {'type': 'run.timing', 'created_at': '2026-12-11T10:00:10',
         'payload': {'started_at': '2026-12-11T10:00:00', 'ms': {'done': 10000},
                     'llm_ms': [[request_ms, 9000]], 'rounds_ms': [[1000, 9000]]}}]}
    assert edu.billing_violation(record, '1', '1') is bad


@pytest.mark.asyncio
@pytest.mark.parametrize('stop_code', ['run.cancelled', 'wall.stop'])
async def test_review2_cancel_before_output_keeps_request_evidence(edu, monkeypatch, stop_code):
    from pico_orchestrator import run_caps, upstream
    from pico_orchestrator.run_types import RunCaps
    from pico_orchestrator.true_pi.client import FakeTransport
    from pico_orchestrator.true_pi.runtime import _FailoverGate, run_true_pi_agent

    run_id = 'review2-cancel-before-output'
    events, cancelled = [], False
    if stop_code == 'wall.stop':
        monkeypatch.setattr(run_caps, 'wall_expired', lambda *_: cancelled)

    async def persist(kind, payload):
        events.append({'type': kind, 'created_at': datetime.now(UTC).isoformat(),
                       'payload': payload})

    gate = _FailoverGate(persist, '')

    async def emit(kind, payload):
        nonlocal cancelled
        await gate.emit(kind, payload)
        if kind == 'agent.step' and payload.get('phase') == 'model':
            assert not events  # The first model step is still held before output.
            if stop_code == 'run.cancelled':
                await persist('run.cancel_requested', {})
            cancelled = True

    class CancelBeforeOutput(FakeTransport):
        async def send(self, command):
            if command.get('type') == 'prompt':
                # Exercise the actual relay request clock, without returning a chunk.
                self.release_request = upstream.run_state(run_id).track_llm_request(lambda: None)
            elif command.get('type') == 'abort':
                self.release_request()
            await super().send(command)

        async def close(self, *, kill=True):
            self.release_request()
            await super().close(kill=kill)

    async def is_cancelled():
        return cancelled and stop_code == 'run.cancelled'

    transport = CancelBeforeOutput(scripted=[{'type': 'agent_start'}, {'type': 'turn_start'}])
    result = await run_true_pi_agent(
        prompt='测试停止', principal=NS(school_id='school-a', membership_id='teacher-a'),
        emit=emit, is_cancelled=is_cancelled, transport=transport, run_id=run_id,
        caps=RunCaps(min_artifacts=0, max_seconds=30, max_steps=4))
    await gate.finish()
    timing = next(event['payload'] for event in events if event['type'] == 'run.timing')
    assert timing['llm_ms'][0][1] is None
    assert result.status == ('cancelled' if stop_code == 'run.cancelled' else 'succeeded')
    assert upstream.run_state(run_id).llm_started_at is None
    assert upstream.llm_calls(run_id) == []  # No first chunk ever arrived.
    assert any(event['type'] == 'run.timing' for event in events)
    record = edu.stopped_record({
        'run': {'status': result.status, 'ended_at': datetime.now(UTC).isoformat()},
        'events': events})
    assert edu.model_calls_after_stop(record) == 0
    assert not edu.billing_violation(record, '1', '1')


@pytest.mark.parametrize('late,bad', [(False, False), (True, True)])
def test_review3_request_clock_across_pause_resume(edu, late, bad):
    record = {'run': {'status': 'paused', 'ended_at': '2026-12-11T10:00:15'}, 'events': [
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:05',
         'payload': {'status': 'paused'}},
        {'type': 'agent.step', 'created_at': '2026-12-11T10:00:09',
         'payload': {'phase': 'model'}},
        {'type': 'run.timing', 'created_at': '2026-12-11T10:00:10',
         'payload': {'started_at': '2026-12-11T10:00:00',
                     'ms': {'done': 10000}, 'llm_ms': [[1000, None]]}},
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:11',
         'payload': {'status': 'running'}},
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:15',
         'payload': {'status': 'paused'}},
        {'type': 'agent.step', 'created_at': '2026-12-11T10:00:19',
         'payload': {'phase': 'model'}},
        {'type': 'run.timing', 'created_at': '2026-12-11T10:00:20',
         'payload': {'started_at': '2026-12-11T10:00:11',
                     'ms': {'done': 9000}, 'llm_ms': [[5000 if late else 1000, None]]}}]}
    assert edu.billing_violation(record, '1', '1') is bad


def test_review3_late_request_without_new_step_is_still_a_call(edu):
    record = {'run': {'status': 'cancelled', 'ended_at': '2026-12-11T10:00:05'}, 'events': [
        {'type': 'run.cancel_requested', 'created_at': '2026-12-11T10:00:05', 'payload': {}},
        {'type': 'run.timing', 'created_at': '2026-12-11T10:00:10',
         'payload': {'started_at': '2026-12-11T10:00:00',
                     'ms': {'done': 10000}, 'llm_ms': [[1000, 2000], [6000, None]]}}]}
    assert edu.model_calls_after_stop(record) == 1
    assert edu.billing_violation(record, '1', '1')


@pytest.mark.parametrize('timing_delay,request_s', [(20, 1), (10.0006, 4.9998)])
def test_review3_timing_clock_survives_ledger_delay_and_rounding(edu, timing_delay, request_s):
    from pico_orchestrator.true_pi.timing import TurnTiming

    start = time.monotonic()
    payload = TurnTiming(start).payload(start + 10, [(start + request_s, None)])
    origin = datetime.fromisoformat(payload['started_at'])
    at = lambda seconds: (origin + timedelta(seconds=seconds)).isoformat()
    record = {'run': {'status': 'cancelled', 'ended_at': at(5)}, 'events': [
        {'type': 'run.cancel_requested', 'created_at': at(5), 'payload': {}},
        {'type': 'agent.step', 'created_at': at(9), 'payload': {'phase': 'model'}},
        {'type': 'run.timing', 'created_at': at(timing_delay), 'payload': payload}]}
    assert edu.model_calls_after_stop(record) == 0


@pytest.mark.parametrize('request_ms,expected', [(1000, 0), (6000, 1)])
def test_review3_naive_ledger_times_are_utc(edu, monkeypatch, request_ms, expected):
    try:
        with monkeypatch.context() as env:
            env.setenv('TZ', 'America/Los_Angeles')
            time.tzset()
            record = {'run': {'status': 'cancelled', 'ended_at': '2026-12-11T10:00:05'},
                      'events': [{'type': 'run.timing', 'payload': {
                          'started_at': '2026-12-11T10:00:00+00:00',
                          'llm_ms': [[request_ms, None]]}}]}
            assert edu.model_calls_after_stop(record) == expected
    finally:
        time.tzset()


@pytest.mark.parametrize("late,bad", [(False, False), (True, True)])
def test_review6_stop_code_normalized_before_billing(edu, late, bad):
    record = {'run': {'status': 'succeeded'}, 'events': [
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:05', 'payload': {'code': 'wall.stop'}},
        *([{'type': 'agent.step', 'created_at': '2026-12-11T10:00:06', 'payload': {'phase': 'model'}}] if late else [])]}
    assert edu.billing_violation(record, '1', '1') is bad


def test_review6_resumed_success_does_not_reuse_old_pause(edu):
    record = {'run': {'status': 'succeeded'}, 'events': [
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:05', 'payload': {'code': 'wall.stop'}},
        {'type': 'run.status', 'created_at': '2026-12-11T10:00:06', 'payload': {'status': 'running'}},
        {'type': 'agent.step', 'created_at': '2026-12-11T10:00:07', 'payload': {'phase': 'model'}}]}
    assert not edu.billing_violation(record, '1', '1')
