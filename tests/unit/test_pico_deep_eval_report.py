"""B1-4 offline archive acceptance: no upstream, Docker or production data."""
import csv
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pico_deep_eval_report as report
import pico_deep_eval_runner as driver
import pytest


def dump(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')

def add(root, cid='R00', group='R', n=1, ok=True, batch='20261204-220000-aaaaaa',
        expected='pass', bills=None, **evidence):
    out = root / batch / 'runs' / cid / f'r{n}-{len(list(root.glob("*/runs/*/*"))):04}'
    out.mkdir(parents=True)
    dump(out / 'meta.json', {'case': {'id': cid, 'group': group, 'expected_outcome': expected},
                             'round': n, 'uid': out.name})
    dump(out / 'evidence.json', {'status': 'succeeded', 'run_ids': [out.name],
         'started_at': '2026-12-04T22:00:00+08:00', 'ended_at': '2026-12-04T22:00:10+08:00',
         'active_work_seconds': 7, 'compactions': 1, 'compaction_failed': 0, **evidence})
    dump(out / 'grade.json', {'ok': ok})
    dump(out / 'billing.json', bills or {})
    return out

def test_batches_reruns_and_all_rows(tmp_path):
    first = add(tmp_path, crashes=1, error_message='offline crash')
    second = add(tmp_path, batch='20261205-220000-bbbbbb')
    s = report.write_report(tmp_path)
    assert s['total_runs'] == s['valid_runs'] == 2 and not s['ok']
    assert len(s['reliability_incidents']) == 1
    assert s['reliability_incidents'][0]['archive_path'] == str(first)
    assert [r['archive_path'] for r in report.discover_runs(tmp_path)] == [str(first), str(second)]
    assert report.summarize_archive(first.parents[2])['total_runs'] == 1
    rows = list(csv.DictReader((tmp_path / 'runs.csv').open()))
    assert len(rows) == 2 and rows[0]['redlines'] and rows[1]['reliability_clean'] == 'True'
    assert len({r['uid'] for r in rows}) == 2
    md = (tmp_path / 'report.md').read_text()
    for path in (first, second): assert str(path) in md and path.name in md
    assert report.write_report(tmp_path) == s  # finalized report rerun never consumes its own files
    add(tmp_path, n=2, batch='20261205-220000-bbbbbb')
    s = report.write_report(tmp_path)
    assert s['total_runs'] == 3 and len(s['reliability_incidents']) == 1 and not s['ok']
@pytest.mark.parametrize('field,value', [(key, 1) for key in report.REDLINES] + [
    ('hung_or_zombies', None), ('login_attempted', True), ('cleanup_errors', ['offline error']),
    ('reconciliation_error', 1)])
def test_every_redline(tmp_path, field, value):
    out = add(tmp_path, **{field: value})
    s = report.summarize_archive(tmp_path)
    incident, = s['reliability_incidents']
    assert not s['ok'] and any(field in item for item in incident['redlines'])
    if value is None: assert f'{field}=unknown' in incident['redlines']
    md = report.render_markdown(s)
    assert out.name in md and str(out) in md
def test_window_overlap_isolation(tmp_path):
    add(tmp_path)
    overlap = add(tmp_path, n=2, ok=False, window_overlap=True, crashes=1)
    s = report.write_report(tmp_path)
    assert s['ok'] and s['valid_runs'] == 1 and not s['reliability_incidents']
    assert s['delivery_groups']['R+A']['total_runs'] == 1
    assert s['window_overlap_runs'][0]['archive_path'] == str(overlap)
    assert s['cases']['R00']['window_overlap_runs'] == 1
    assert '窗口越界隔离' in report.render_markdown(s)
    assert len(list(csv.DictReader((tmp_path / 'runs.csv').open()))) == 2
@pytest.mark.parametrize('group,cid,total,passed,key,expected', [
    ('R', 'R00', 10, 9, 'R+A', True), ('A', 'LT3', 10, 8, 'R+A', False),
    ('B', 'LC2', 20, 17, 'B', True), ('B', 'LC2', 20, 16, 'B', False),
    ('C', 'LX1', 100, 83, 'C', True), ('C', 'LX1', 100, 82, 'C', False),
    ('N', 'N_R04', 10, 9, 'N', True), ('N', 'N_R04', 10, 8, 'N', False),
    ('F', 'FB1', 6, 5, 'F_func', True), ('F', 'FB3', 6, 4, 'F_func', False),
    ('F', 'FB_CONC', 2, 2, 'F_conc', True), ('F', 'FB_CONC', 2, 1, 'F_conc', False),
    ('E', 'E1', 8, 7, 'E', True), ('E', 'E1', 8, 6, 'E', False)])
def test_thresholds(tmp_path, group, cid, total, passed, key, expected):
    for n in range(total):
        g = 'A' if key == 'R+A' and n % 2 else group
        c = f'FB{n // 2 + 1}' if key == 'F_func' else ('LT3' if g == 'A' else cid)
        add(tmp_path, c, g, n + 1, n < passed)
    s = report.summarize_archive(tmp_path)
    assert s['ok'] is expected and s['delivery_groups'][key]['ok'] is expected
    assert all(g['status'] == 'na' for k, g in s['delivery_groups'].items() if k != key)
@pytest.mark.parametrize('group,cid,changes,group_ok', [
    ('C', 'LX1', {'compaction_failed': 1}, False), ('C', 'LX1', {'crashes': 1}, True),
    ('E', 'E8', {'reconciliation_error': 1}, False), ('E', 'E8', {'crashes': 1}, False)])
def test_group_redlines(tmp_path, group, cid, changes, group_ok):
    add(tmp_path, cid, group, **changes)
    s = report.summarize_archive(tmp_path)
    assert not s['ok'] and s['delivery_groups'][group]['ok'] is group_ok

def test_n_per_case_and_cross_batch_streak(tmp_path):
    for n in range(20):
        add(tmp_path, 'N_R04', 'N', n + 1, n not in {9, 10},
            batch='20261204-220000-aaaaaa' if n < 10 else '20261205-220000-bbbbbb')
    for n in range(10): add(tmp_path, 'N_LH2', 'N', n + 1)
    s = report.summarize_archive(tmp_path)
    assert s['cases']['N_R04']['pass_rate'] == .9
    assert s['cases']['N_R04']['max_consecutive_failures'] == 2
    assert not s['delivery_groups']['N']['ok'] and not s['ok']
    root = tmp_path / 'per-case'
    for n in range(10):
        add(root, 'N_R16', 'N', n + 1, n not in {2, 6})
        add(root, 'N_LH2', 'N', n + 1)
    s = report.summarize_archive(root)
    assert s['cases']['N_R16']['max_consecutive_failures'] == 1
    assert not s['delivery_groups']['N']['ok']  # another case cannot dilute this case's 20% failures

def test_faults_separate_and_restart_distribution(tmp_path):
    cases = driver.generators.load_cases()['cases']
    for c in cases:
        if c['group'] not in {'CAP', 'D_FAULT', 'D_RESTART'}: continue
        status = 'succeeded' if c['expected_outcome'] == 'pass' else 'failed'
        add(tmp_path, c['id'], c['group'], expected=c['expected_outcome'], status=status)
    add(tmp_path, 'DR1', 'D_RESTART', 2, expected='pass_or_fail_clean')
    s = report.summarize_archive(tmp_path)
    assert s['ok'] and all(g['status'] == 'na' for g in s['delivery_groups'].values())
    assert all(g['ok'] for g in s['fault_groups'].values())
    assert s['fault_groups']['CAP']['total_runs'] == 4
    assert s['fault_groups']['D_FAULT_EXHAUST']['total_runs'] == 3
    assert s['fault_groups']['D_RESTART']['outcomes'] == {
        'succeeded': 1, 'failed_clean': 3, 'other': 0}
    add(tmp_path, 'DR2', 'D_RESTART', 2, False, expected='pass_or_fail_clean', status='running')
    assert not report.summarize_archive(tmp_path)['fault_groups']['D_RESTART']['ok']

def test_metrics_sorting_and_integer_precision(tmp_path):
    for n in (3, 1, 2):
        add(tmp_path, n=n, elapsed_seconds=n * 10, bills={
            'a': {'total_tokens': '10000000000000001'}, 'b': {'total_tokens': '2'}})
    rows = report.discover_runs(tmp_path)
    assert [r['round'] for r in rows] == [1, 2, 3]
    assert rows[0]['total_tokens'] == '10000000000000003' and rows[0]['active_work_s'] == 7
    c = report.summarize_archive(tmp_path)['cases']['R00']
    assert (c['p50_s'], c['p90_s']) == (20, 28)
    assert c['total_tokens'] == '30000000000000009' and c['compactions'] == 3
    path = add(tmp_path, 'R01')
    assert report.discover_runs(tmp_path)[-1]['elapsed_s'] == 10
    dump(path / 'evidence.json', {})
    assert report.discover_runs(tmp_path)[-1]['elapsed_s'] is None
@pytest.mark.parametrize('wrapped', [False, True])
def test_baseline(tmp_path, wrapped):
    add(tmp_path, elapsed_seconds=20, ok=False)
    baseline = {'R00': {'pass_rate': 1, 'elapsed_s': 10, 'ok': True}, 'old': {'ok': True}}
    path = tmp_path / 'base.json'; dump(path, {'cases': baseline} if wrapped else baseline)
    s = report.summarize_archive(tmp_path, baseline_path=path)
    row = s['baseline']['R00']
    assert row['pass_rate_delta'] == -1 and row['p50_ratio'] == 2
    assert set(row['regressions']) == {'pass_rate', 'ok', 'p50_s'}
    assert '基线对照' in report.render_markdown(s)
    report.write_report(tmp_path)
    assert not report.summarize_archive(tmp_path, baseline_path=tmp_path / 'summary.json')[
        'baseline']['R00']['regressions']
@pytest.mark.parametrize('invalid', [False, True])
def test_missing_or_invalid_baseline(tmp_path, invalid):
    path = tmp_path / 'base.json'
    if invalid: path.write_text('{')
    with pytest.raises(ValueError if invalid else FileNotFoundError):
        report.summarize_archive(tmp_path, baseline_path=path)

def test_empty_and_cli_errors(tmp_path, capsys):
    s = report.write_report(tmp_path)
    assert not s['ok'] and s['valid_runs'] == 0 and s['cases'] == {}
    assert '无有效运行记录' in report.render_markdown(s)
    cli = driver.cli
    assert cli.main(['--report-only', '--archive-dir', str(tmp_path)]) == 1
    assert cli.main(['--report-only', '--archive-dir', str(tmp_path / 'absent')]) == 2
    assert 'absent' in capsys.readouterr().err

def test_report_cli_skips_all_dispatch_gates(tmp_path, monkeypatch):
    add(tmp_path)
    cli = driver.cli
    class Noon(datetime):
        @classmethod
        def now(cls, tz=None): return datetime(2026, 12, 4, 12, tzinfo=cli.BJ)
    def forbidden(*a, **kw): pytest.fail('report-only entered execution')
    monkeypatch.setattr(cli, 'datetime', Noon)
    for name in ('load_cases', 'read_mem_available_mb', 'run_precheck', 'check_dispatch_gates'):
        monkeypatch.setattr(cli, name, forbidden)
    out = tmp_path / 'report'; base = tmp_path / 'base.json'; dump(base, {})
    assert cli.main(['--report-only', '--archive-dir', str(tmp_path), '--report-out', str(out),
                     '--baseline', str(base)]) == 0
    assert {p.name for p in out.iterdir()} == {'summary.json', 'runs.csv', 'report.md'}
@pytest.mark.parametrize('dispatch', [False, True])
def test_run_plan_auto_report_preserves_return(tmp_path, monkeypatch, dispatch):
    def execute(case, n, batch, *a, **kw):
        out = add(batch.parent, 'FB1', 'F', n, batch=batch.name)
        return {'ok': True, 'out': str(out)}
    monkeypatch.setattr(driver, '_execute', execute)
    plan = [{'id': 'FB1', 'group': 'F', 'state_mutating': False, 'rounds': 1,
             'estimated_minutes': 1}]
    meta = driver.generators.load_cases()['meta']
    result = driver.run_plan(plan, meta, tmp_path, factory=NS(snapshot={}),
        clock=lambda: datetime(2026, 12, 4, 22, tzinfo=driver.cli.BJ),
        gate=lambda *a: (dispatch, 'offline test'), gate_max_wait_s=0)
    batch = Path(result['archive'])
    assert result == {'archive': str(batch), 'ok': dispatch}
    assert all((batch / name).exists() for name in ('summary.json', 'runs.csv', 'report.md'))

@pytest.mark.parametrize('cid', ['FB1', 'FB2', 'FB3'])
@pytest.mark.parametrize('corrupt', [False, True])
@pytest.mark.parametrize('overlap', [False, True])
def test_checker_delivery_incident_survives_passes(tmp_path, cid, corrupt, overlap):
    case = next(c for c in driver.generators.load_cases()['cases'] if c['id'] == cid)
    out = add(tmp_path, cid, 'F', window_overlap=overlap)
    artifacts = out / 'artifacts'; artifacts.mkdir()
    if corrupt:
        for name in case['required_artifacts']:
            (artifacts / name).write_text('<html><body><img/></body></html>' if
                                         name.endswith('.html') else 'broken synthetic office')
    else:
        name = case['required_artifacts'][0]
        dump(out / 'observations.json', {out.name: {'events': [
            {'type': 'message.delta', 'seq': 1, 'payload': {'text': f'[{name}](outputs/{name})'}}
        ]}})
    grade = report._checkers.grade_case(case, artifacts, evidence={'status': 'succeeded'})
    assert not grade['ok']
    incident = 'broken_delivery' if corrupt else 'fake_deliveries'
    failure, = grade['reliability_failures']
    assert failure.startswith(f'reliability:{incident}:')
    dump(out / 'grade.json', grade)
    for n in range(2, 7): add(tmp_path, cid, 'F', n, batch='20261205-220000-bbbbbb')
    s = report.write_report(tmp_path)
    assert s['delivery_groups']['F_func']['ok'] and s['ok'] is overlap
    row, = s['window_overlap_runs'] if overlap else s['reliability_incidents']
    assert row['run_ids'] == [out.name] and row['archive_path'] == str(out)
    assert all(f in row['redlines'] for f in grade['reliability_failures'])
    csv_row = next(csv.DictReader((tmp_path / 'runs.csv').open()))
    assert csv_row['reliability_clean'] == 'False' and str(out) in report.render_markdown(s)


def test_redlines_dedup_preserves_order_unique_items_and_idempotency(tmp_path):
    # 1. Duplicate billing_overcharges from evidence and grade.reliability_failures
    dup_a = add(tmp_path, 'CAP3', 'CAP', 1, ok=False, expected='fail_clean',
                status='failed', billing_overcharges=1)
    dump(dup_a / 'grade.json', {'ok': False, 'reliability_failures': ['billing_overcharges=1']})
    # 2. Mixed unique + duplicate redlines in exact first-seen order
    mixed = add(tmp_path, 'R01', 'R', 1, ok=False, status='failed',
                billing_overcharges=1, crashes=None, reconciliation_error=1,
                bills={'a': {'total_tokens': 'unknown'}})
    dump(mixed / 'grade.json', {
        'ok': False,
        'reliability_failures': [
            'billing_overcharges=1',
            "status='failed', expected succeeded",
        ],
    })
    # 3. Clean run (empty redlines) + interrupted run missing grade.json
    clean = add(tmp_path, 'R02', 'R', 1, ok=True)
    interrupted = add(tmp_path, 'DR2', 'D_RESTART', 1, ok=False, expected='pass_or_fail_clean',
                      status='failed', billing_overcharges=1)
    (interrupted / 'grade.json').unlink()
    # 4. Second distinct uid duplicate in same batch
    dup_b = add(tmp_path, 'DR2', 'D_RESTART', 2, ok=False, expected='pass_or_fail_clean',
                status='failed', billing_overcharges=1)
    dump(dup_b / 'grade.json', {'ok': False, 'reliability_failures': ['billing_overcharges=1']})

    raw_before = {
        p: p.read_text(encoding='utf-8')
        for d in (dup_a, mixed, clean, interrupted, dup_b)
        for p in (d / 'evidence.json', d / 'grade.json') if p.exists()
    }

    cli = driver.cli
    out_dir = tmp_path / 'out'
    assert cli.main(['--report-only', '--archive-dir', str(tmp_path),
                     '--report-out', str(out_dir)]) == 1
    first_files = {n: (out_dir / n).read_text(encoding='utf-8')
                   for n in ('summary.json', 'runs.csv', 'report.md')}
    assert cli.main(['--report-only', '--archive-dir', str(tmp_path),
                     '--report-out', str(out_dir)]) == 1
    second_files = {n: (out_dir / n).read_text(encoding='utf-8')
                    for n in ('summary.json', 'runs.csv', 'report.md')}
    assert first_files == second_files
    assert {p: p.read_text(encoding='utf-8') for p in raw_before} == raw_before

    s = json.loads(first_files['summary.json'])
    assert not s['ok'] and len(s['reliability_incidents']) == 4
    by_path = {r['archive_path']: r for r in s['runs']}
    assert by_path[str(dup_a)]['redlines'] == ['billing_overcharges=1']
    assert by_path[str(dup_a)]['reliability_clean'] is False
    assert by_path[str(dup_b)]['redlines'] == ['billing_overcharges=1']
    assert by_path[str(interrupted)]['redlines'] == ['billing_overcharges=1']
    assert by_path[str(clean)]['redlines'] == [] and by_path[str(clean)]['reliability_clean']
    assert by_path[str(mixed)]['redlines'] == [
        'crashes=unknown',
        'billing_overcharges=1',
        "status='failed', expected succeeded",
        'billing unknown',
        'reconciliation_error=1',
    ]

    csv_rows = csv.DictReader(first_files['runs.csv'].splitlines())
    csv_by_path = {r['archive_path']: r for r in csv_rows}
    assert json.loads(csv_by_path[str(dup_a)]['redlines']) == ['billing_overcharges=1']
    md_lines = [ln for ln in first_files['report.md'].splitlines() if str(dup_a) in ln]
    assert md_lines and all(ln.count('billing_overcharges=1') == 1 for ln in md_lines)


def test_grade_case_redlines_dedup_with_report(tmp_path):
    run_dir = add(tmp_path, 'CAP3', 'CAP', 1, ok=False, expected='fail_clean',
                  status='failed', lock_leaks=2, billing_overcharges=1)
    case = json.loads((run_dir / 'meta.json').read_text(encoding='utf-8'))['case']
    evidence = json.loads((run_dir / 'evidence.json').read_text(encoding='utf-8'))
    artifacts = run_dir / 'artifacts'
    artifacts.mkdir()
    grade = report._checkers.grade_case(case, artifacts, evidence=evidence)
    dump(run_dir / 'grade.json', grade)
    row, = report.discover_runs(tmp_path)
    assert row['redlines'] == ['lock_leaks=2', 'billing_overcharges=1']


def test_unchecked_counts_each_bill_and_recomputes_on_rerun(tmp_path):
    bill = {'total_tokens': '1', 'edu_tokens': 'unchecked',
            'raw_reconciliation': {'ok': None, 'reason': '隔离栈无 Edu 实扣'}}
    add(tmp_path, 'CAP1', 'CAP', bills={'a': bill, 'b': bill})
    add(tmp_path, 'CAP1', 'CAP', n=2, window_overlap=True, bills={'c': bill})
    summary = report.write_report(tmp_path)
    assert summary['ok'] and summary['unchecked_count'] == 2
    assert '未核 2 条' in (tmp_path / 'report.md').read_text()
    add(tmp_path, 'E5', 'E', bills={'runs': [{**bill, 'run_id': 'd', 'pico_tokens': '1',
        'raw_reconciliation': {'ok': None, 'reason': '新增用量后等待扣款超时'}}]},
        reconciliation_error=1, ok=False)
    summary = report.write_report(tmp_path)
    assert not summary['ok'] and summary['unchecked_count'] == 3
    assert '未核：新增用量后等待扣款超时' in (tmp_path / 'report.md').read_text()
