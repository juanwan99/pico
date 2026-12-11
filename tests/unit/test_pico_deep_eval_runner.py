"""#1506 B1-1: offline dispatch contracts; no model or network calls."""
import hashlib
import importlib.util
import io
import json
import re
import shlex
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import httpx
import pico_deep_eval_runner
import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/pico-deep-eval.py'
BJ = ZoneInfo('Asia/Shanghai')
@pytest.fixture
def runner(monkeypatch): spec = importlib.util.spec_from_file_location('deep_runner', SCRIPT); module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); freeze(module, monkeypatch, at('22:00')); return module
@pytest.fixture
def doc(): return json.loads((ROOT / 'testdata/deep-eval/cases.json').read_text())
def at(value): return datetime.fromisoformat(f'2026-12-04T{value}').replace(tzinfo=BJ)
def freeze(runner, monkeypatch, value):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None): return value.astimezone(tz)
    monkeypatch.setattr(runner, 'datetime', Frozen)
@pytest.mark.parametrize('clock,allowed', [('21:59', False), ('22:00', True), ('23:30', True), ('00:15', True), ('03:29', True), ('03:30', True), ('03:45', True), ('03:45:01', False)])
def test_night_window(runner, doc, clock, allowed): assert runner.in_night_window(at(clock), doc['meta']) is allowed; assert runner.in_night_window(at(clock).astimezone(UTC), doc['meta']) is allowed
@pytest.mark.parametrize('clock,minutes,allowed,reason', [('21:59', 1, False, 'window'), ('22:00', 80, True, ''), ('23:30', 80, True, ''), ('00:15', 80, True, ''), ('03:29', 1, True, ''), ('03:30', 1, False, 'cutoff'), ('03:15', 45, False, 'hard_stop'), ('03:15', 30, True, ''), ('03:29', 21, True, ''), ('03:29:01', 21, False, 'hard_stop')])
def test_dispatch_time(runner, doc, clock, minutes, allowed, reason): ok, detail = runner.can_dispatch(at(clock), minutes, doc['meta']); assert ok is allowed and reason in detail
@pytest.mark.parametrize('clock,overlap', [('03:50', False), ('03:50:01', True), ('03:51', True), ('04:10', True), ('05:55', True), ('06:00', True), ('12:00', True), ('22:30', False), ('03:40', False)])
def test_overlap(runner, doc, clock, overlap): assert runner.is_window_overlap(at(clock), doc['meta']) is overlap
@pytest.mark.parametrize('content,expected', [('MemFree: 1 kB\nMemAvailable: 8388608 kB\n', 8192), ('MemAvailable: 9437184 kB\n', 9216), ('MemAvailable: 8388607 kB\n', 8191)])
def test_memory_file_and_gate(runner, doc, tmp_path, content, expected): path = tmp_path / 'meminfo'; path.write_text(content); read = lambda: runner.read_mem_available_mb(path); assert read() == expected; ok, reason = runner.check_dispatch_gates(at('22:00'), 1, doc['meta'], mem_reader=read); assert ok is (expected >= 8192); assert 'MemAvailable' in reason
@pytest.mark.parametrize('content,error', [(None, OSError), ('MemFree: 1 kB\n', ValueError)])
def test_unreadable_memory_rejects(runner, doc, tmp_path, content, error):
    path = tmp_path / 'meminfo'
    if content is not None: path.write_text(content)
    read = lambda: runner.read_mem_available_mb(path)
    with pytest.raises(error): read()
    ok, reason = runner.check_dispatch_gates(at('22:00'), 1, doc['meta'], mem_reader=read); assert not ok and 'MemAvailable' in reason; assert ('MemAvailable' if content else 'meminfo') in reason
@pytest.mark.parametrize('cmd,allowed,reason', [(None, True, ''), (shlex.join([sys.executable, '-c', "print('ready')"]), True, ''), (shlex.join([sys.executable, '-c', "import sys; sys.exit('marking active')"]), False, 'marking active'), ('/nonexistent-pico-deep-precheck', False, 'precheck')])
def test_external_precheck(runner, cmd, allowed, reason): ok, detail = runner.run_precheck(cmd); assert ok is allowed and reason in detail
def test_precheck_timeout_and_no_shell(runner, monkeypatch):
    def timed_out(args, **kwargs): assert args == ['check', 'two words', ';', 'echo']; assert not kwargs.get('shell') and 0 < kwargs['timeout'] <= 60; raise subprocess.TimeoutExpired(args, kwargs['timeout'])
    monkeypatch.setattr(runner.subprocess, 'run', timed_out); ok, reason = runner.run_precheck("check 'two words' ';' echo"); assert not ok and 'precheck' in reason and ('timed out' in reason)
@pytest.mark.parametrize('clock,mem,ready,expected', [('21:59', 8192, True, []), ('03:30', 8192, True, []), ('22:00', 8191, True, ['mem']), ('22:00', 8192, False, ['mem', 'precheck']), ('22:00', 8192, True, ['mem', 'precheck'])])
def test_gates_order_and_callback(runner, doc, clock, mem, ready, expected):
    calls = []
    def read(): calls.append('mem'); return mem
    def precheck(): calls.append('precheck'); return (ready, 'queue ready' if ready else 'marking active')
    ok, reason = runner.check_dispatch_gates(at(clock), 1, doc['meta'], mem_reader=read, precheck=precheck); assert calls == expected; assert ok is (clock == '22:00' and mem >= 8192 and ready)
    if expected == ['mem', 'precheck']: assert ('queue ready' if ready else 'marking active') in reason
    if clock == '22:00': assert runner.check_dispatch_gates(at(clock), 1, doc['meta'], min_mem_mb=8191, mem_reader=lambda: 8191)[0]
@pytest.mark.parametrize('started,finished,minutes,allowed,reason', [('03:29:50', '03:30:10', 1, False, 'cutoff'), ('03:28:40', '03:29:00', 21, True, 'ready'), ('03:28:40', '03:29:01', 21, False, 'hard_stop')])
def test_precheck_elapsed_time(runner, doc, monkeypatch, started, finished, minutes, allowed, reason):
    freeze(runner, monkeypatch, at(started))
    def precheck(): freeze(runner, monkeypatch, at(finished)); return (True, 'ready')
    ok, detail = runner.check_dispatch_gates(at(started), minutes, doc['meta'], mem_reader=lambda: 8192, precheck=precheck); assert ok is allowed and reason in detail
@pytest.mark.parametrize('dry', [False, True])
def test_cli_precheck_crosses_cutoff(runner, monkeypatch, capsys, dry):
    freeze(runner, monkeypatch, at('03:29:50')); monkeypatch.setattr(runner, 'read_mem_available_mb', lambda: 8192)
    def precheck(cmd): assert cmd == 'offline-check'; freeze(runner, monkeypatch, at('03:30:10')); return (True, 'ready')
    monkeypatch.setattr(runner, 'run_precheck', precheck); result = runner.main(['--cases', 'CAP1', '--precheck-cmd', 'offline-check', *(['--dry-run'] if dry else [])]); captured = capsys.readouterr(); assert (result == 0) is dry; assert 'gate=reject: cutoff' in captured.out and 'B1-2' not in captured.err
def test_plan_filters_preserve_order(runner, doc): assert runner.build_night_plan(doc) == doc['cases']; sixth = runner.build_night_plan(doc, night=6); assert [c['id'] for c in sixth] == ['XL60_SINGLE', 'XL_TTL']; assert runner.build_night_plan(doc, case_ids=['XL_TTL', 'XL60_SINGLE']) == sixth; assert runner.build_night_plan(doc, night=6, case_ids=['XL_TTL']) == sixth[1:]
@pytest.mark.parametrize('filters,reason', [({'case_ids': ['UNKNOWN']}, 'UNKNOWN'), ({'night': 6, 'case_ids': ['E1']}, 'empty'), ({'night': 3}, 'empty')])
def test_plan_errors(runner, doc, filters, reason):
    with pytest.raises(ValueError, match=reason): runner.build_night_plan(doc, **filters)
def test_dry_run_cli_process(tmp_path):
    archive = tmp_path / 'archive'; proc = subprocess.run([sys.executable, str(SCRIPT), '--night', '6', '--dry-run', '--archive-dir', str(archive)], capture_output=True, text=True, timeout=10, check=False); assert proc.returncode == 0, proc.stderr; lines = proc.stdout.splitlines(); assert 'night/id/rounds/concurrency/state_mutating/estimated_minutes' in lines
    assert '6/XL60_SINGLE/1/1/false/80' in lines and '6/XL_TTL/2/2/false/55' in lines; assert 'gate=' in proc.stdout and (not archive.exists())
@pytest.mark.parametrize('dry', [False, True])
def test_cli_outside_window(runner, monkeypatch, capsys, dry): freeze(runner, monkeypatch, at('21:59')); result = runner.main(['--night', '6', *(['--dry-run'] if dry else [])]); assert (result == 0) is dry; captured = capsys.readouterr(); assert 'window' in captured.out + captured.err
def test_cli_passes_gates_but_cannot_run(runner, monkeypatch, capsys): freeze(runner, monkeypatch, at('22:00')); monkeypatch.setattr(runner, 'read_mem_available_mb', lambda: 16384); result = runner.main(['--cases', 'CAP1', '--min-mem-mb', '8192', '--precheck-cmd', shlex.join([sys.executable, '-c', 'pass'])]); assert result != 0 and 'stack' in capsys.readouterr().err
@pytest.mark.parametrize('args,reason', [(['--night', '7'], 'invalid choice'), (['--night', '0'], 'invalid choice'), (['--cases', 'UNKNOWN'], 'UNKNOWN'), (['--night', '3'], 'empty'), (['--cases', ''], 'empty')])
def test_cli_bad_selection(runner, capsys, args, reason):
    with pytest.raises(SystemExit) as exc: runner.main([*args, '--dry-run'])
    assert exc.value.code != 0 and reason in capsys.readouterr().err
@pytest.fixture
def driver(): return pico_deep_eval_runner
@pytest.fixture
def offline(driver, monkeypatch):
    clients, guards = ([], [])
    class Client:
        def __init__(self, case, uid): self.case, self.uid, self.n, self.bills, self.uploads = (case, uid, 0, [], []); self.monitor = self; self.client = NS(close=lambda: None)
        def upload(self, conv, name, data): self.uploads.append((name, data))
        def chat(self, conv, text, **kw): self.n += 1; return ('好', 0.01)
        def tasks(self, conv): return [{'created_at': str(n), 'latest_run': {'id': str(n)}} for n in range(1, self.n + 1)]
        def run(self, rid): return {'id': rid, 'status': self.case.get('status', 'succeeded')}
        def events(self, rid): return []
        def artifacts(self, conv): return [{'id': str(n), 'title': 'report.txt', 'kind': 'txt', 'created_at': str(n)} for n in range(1, self.n + 1)]
        def download(self, aid): return f'version{aid}'.encode()
        def workspace(self, conv): return {'idle': True, 'files': [{'path': 'outputs/nested/report.txt', 'delivery_sha256': hashlib.sha256(self.download(str(self.n))).hexdigest()}]}
        def billing(self, rid, *, status): self.bills.append((rid, status)); return {'run_id': rid, 'points': '0'}
        def grade(self, case, out, truth, evidence, deadline): assert truth == {'hidden': 1} if case.get('generator') else truth is None; return {'ok': evidence['status'] == 'succeeded'}
    @contextmanager
    def guard(client, conv, evidence, deadline, stop): guards.append((deadline, stop)); yield (lambda cancel: None)
    def factory(case, uid): c = Client(case, uid); clients.append(c); return c
    monkeypatch.setattr(driver, '_raw_usage_points', lambda client, rid: client.case.get('points', '0'))
    factory.snapshot = {'revision': 'offline'}; monkeypatch.setattr(driver.stack, 'execution_guard', guard); return NS(factory=factory, clients=clients, guards=guards)
def regular(**kw): return dict(id='FB1', group='F', rounds=1, estimated_minutes=1, state_mutating=False, turns=[{'prompt': 'first'}, {'prompt': 'revise'}], **kw)
def execute(driver, offline, tmp_path, doc, plan=None, **kw): return driver.run_plan(plan or [regular()], doc['meta'], tmp_path, factory=offline.factory, clock=lambda: at('22:00'), **kw)
def test_archive_versions_and_billing(driver, offline, tmp_path, doc):
    case = dict(regular(), turns=[{'prompt': p} for p in ('draft', 'revise', 'final', 'reopen')]); reports = [execute(driver, offline, tmp_path, doc, [case]) for _ in range(2)]; assert reports[0]['archive'] != reports[1]['archive']
    for report in reports:
        root = Path(report['archive']); assert re.fullmatch('\\d{8}-\\d{6}-[0-9a-f]{6}', root.name); run, = (root / 'runs/FB1').iterdir(); assert {'meta.json', 'evidence.json', 'grade.json', 'observations.json', 'billing.json'} <= {p.name for p in run.iterdir()}
        for n in (1, 2, 3, 4): assert (run / f'artifacts/turns/R{n:02}/nested/report.txt').read_text() == f'version{n}'
        assert (run / 'artifacts/nested/report.txt').read_text() == 'version4'; assert json.loads((run / 'meta.json').read_text())['revision'] == 'offline'
    assert len({c.uid for c in offline.clients}) == 2; assert all(c.bills == [(str(n), 'succeeded') for n in range(1, 5)] for c in offline.clients)
@pytest.mark.parametrize('status', ['failed', 'cancelled', 'canceled'])
def test_failed_billing_status(driver, offline, tmp_path, doc, status): report = execute(driver, offline, tmp_path, doc, [regular(status=status)]); assert not report['ok'] and offline.clients[0].bills == [('1', status)]
@pytest.mark.parametrize('name', ['truth.json', 'TrUtH.JsOn', 'nested/TRUTH.JSON', '../input.csv', 'dir/../truth.json'])
def test_truth_names(driver, name):
    with pytest.raises(ValueError, match='truth|path'): driver._upload(None, 'conv', name, b'{}')
def test_truth_symlink_and_zip(driver, tmp_path):
    truth = tmp_path / 'truth.json'; truth.write_text('{}'); alias = tmp_path / 'scores.csv'; alias.symlink_to(truth)
    with pytest.raises(ValueError, match='truth'): driver._source(tmp_path, 'scores.csv')
    for name in ['nested/Truth.JSON', '../scores.csv']:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z: z.writestr(name, '{}')
        with pytest.raises(ValueError, match='truth|path'): driver._upload(None, 'conv', 'input.zip', buf.getvalue())
@pytest.mark.parametrize('cid,group', [(f'E{i}', 'E') for i in range(1, 9)])
def test_unsupported_before_any_dispatch(driver, offline, tmp_path, doc, cid, group):
    bad = {**regular(), 'id': cid, 'group': group}
    with pytest.raises(ValueError, match=cid): execute(driver, offline, tmp_path, doc, [regular(), bad])
    assert not offline.clients and (not list(tmp_path.iterdir()))
def test_legacy_none_full_and_night(driver, doc):
    all_cases = driver.load_legacy_plan(None, doc['meta']); assert {c['id'] for c in all_cases if c['group'] == 'R'} == {f'R{i:02}' for i in range(21)}; assert {c['source_id'] for c in all_cases if c['group'] == 'N'} == {'R04', 'R16', 'LH2'}; assert all(c['rounds'] == 10 and c['concurrency'] == 2 for c in all_cases if c['group'] == 'N')
    assert driver.load_legacy_plan(1, doc['meta']) == []; assert all(c['night'] == 3 for c in driver.load_legacy_plan(3, doc['meta']))
    for c in all_cases: assert (ROOT / c['source']).exists() and c['turns']
def test_fixed_n_concurrency_and_serial(driver, offline, tmp_path, doc, monkeypatch):
    barrier, lock, active, peaks = (threading.Barrier(2), threading.Lock(), [0], [])
    def one(case, *a, **kw):
        with lock: active[0] += 1; peaks.append(active[0])
        if case['group'] == 'N': barrier.wait(timeout=2)
        with lock: active[0] -= 1
        out = a[1] / 'runs' / case['id'] / str(a[0]); out.mkdir(parents=True); driver._json(out / 'evidence.json', {}); return {'ok': True, 'out': str(out)}
    monkeypatch.setattr(driver, '_execute', one); execute(driver, offline, tmp_path, doc, [dict(regular(), group='N', rounds=30, concurrency=99)]); assert max(peaks) == 2; peaks.clear(); execute(driver, offline, tmp_path, doc, [dict(regular(), rounds=3, concurrency=99)]); assert max(peaks) == 1
@pytest.mark.parametrize('ended,overlap', [('03:30', False), ('03:45', False), ('03:50:01', True)])
@pytest.mark.parametrize('rounds', [1, 3])
def test_cutoffs_stop_dispatch(driver, offline, tmp_path, doc, monkeypatch, ended, overlap, rounds):
    now = [at('03:29')]; calls = []; original = driver._execute
    def one(*args, **kw): result = original(*args, **kw); now[0] = at(ended); calls.append(result); return result
    monkeypatch.setattr(driver, '_execute', one); report = driver.run_plan([dict(regular(), rounds=rounds)], doc['meta'], tmp_path, factory=offline.factory, clock=lambda: now[0], gate=lambda *a: (True, 'offline')); assert len(calls) == 1 and report['ok'] is (rounds == 1 and (not overlap)); assert offline.guards[0][0] > 0
    evidence = json.loads(next(Path(report['archive']).glob('runs/*/*/evidence.json')).read_text()); assert evidence['window_overlap'] is overlap
def test_initial_cutoff_empty_archive(driver, offline, tmp_path, doc): report = driver.run_plan([regular()], doc['meta'], tmp_path, factory=offline.factory, clock=lambda: at('03:30')); assert not report['ok'] and (not offline.clients); assert not list(Path(report['archive']).glob('runs/*/*'))
def test_hidden_truth_only_grade(driver, offline, tmp_path, doc, monkeypatch):
    def generate(cid, out, seed): out.mkdir(); (out / 'scores.csv').write_text('synthetic'); (out / 'truth.json').write_text('{}'); return {'hidden': 1}
    monkeypatch.setattr(driver.generators, 'generate_for_case', generate); execute(driver, offline, tmp_path, doc, [regular(generator='xl30') | {'id': 'XL30', 'group': 'C'} | {'turns': [{'prompt': 'work', 'attachments': ['scores.csv']}]}]); assert offline.clients[0].uploads == [('scores.csv', b'synthetic')]
def test_cli_wiring_legacy_and_clock(runner, driver, monkeypatch, tmp_path, capsys):
    calls = []; monkeypatch.setattr(runner, 'read_mem_available_mb', lambda: 16384); monkeypatch.setattr(driver, 'run_plan', lambda *a, **kw: calls.append((a, kw)) or {'ok': True, 'archive': str(tmp_path)}); assert runner.main(['--include-legacy', '--cases', 'R00', '--stack', 'offline', '--idx', '2', '--model', 'pico-deep', '--seed', '7', '--archive-dir', str(tmp_path)]) == 0
    args, kw = calls[0]; assert args[0][0]['id'] == 'R00' and kw['stack_name'] == 'offline' and (kw['idx'] == 2); assert kw['model'] == 'pico-deep' and kw['seed'] == 7 and (kw['clock']() == at('22:00')); assert 'archive' in capsys.readouterr().out
    with pytest.raises(SystemExit): runner.main(['--cases', 'R00', '--dry-run'])
    assert runner.check_dispatch_gates(at('22:00'), 1, runner.load_cases()['meta'], mem_reader=lambda: 16384, clock=lambda: at('03:30'))[0] is False
def test_legacy_r00_real_driver(driver, offline, tmp_path, doc): offline.factory.snapshot.update(page='http://offline/', page_container='', db=''); case = next(c for c in driver.load_legacy_plan(None, doc['meta']) if c['id'] == 'R00'); report = execute(driver, offline, tmp_path, doc, [case]); assert report['ok'] and offline.clients[0].bills == [('1', 'succeeded')]
@pytest.mark.parametrize('cid', ['LT3', 'LC5', 'LH1', 'LX3'])
def test_legacy_longtask_adapter(driver, offline, tmp_path, doc, monkeypatch, cid):
    case = next(c for c in driver.load_legacy_plan(None, doc['meta']) if c['id'] == cid)
    def old(client, original, uid, image, runtime): assert original['turns'] == case['turns'] and original['id'] == cid; assert client.checker_deadline > 0 and image == 'pico-workspace:v1' and (runtime == 'runsc'); client.chat(f'longtask-{cid.lower()}-{uid}', 'original prompt'); return NS(ok=True, fake_green=False, fail_reason='')
    monkeypatch.setattr(driver.lte, 'run_case', old); assert execute(driver, offline, tmp_path, doc, [case])['ok']
@pytest.mark.parametrize('mode', ['deadline', 'timeout', 'nonterminal', 'memory', 'healthy', 'recover'])
def test_deadline_reaches_real_execution_guard(driver, offline, tmp_path, doc, monkeypatch, mode):
    spec = importlib.util.spec_from_file_location('deadline_guard', ROOT / 'scripts/pico_deep_eval_stack.py'); module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); quiesce = module._quiesce; monkeypatch.setattr(module, '_quiesce', lambda c, v, e, d, **kw: quiesce(c, v, e, min(d, time.monotonic() + 0.2), **kw))
    monkeypatch.setattr(driver.stack, 'execution_guard', module.execution_guard); original = offline.factory; barrier = threading.Barrier(2); sampled = threading.Event(); legacy = driver.lte.run_case
    def factory(case, uid):
        c = original(case, uid); c.timeout_s = 1; closed = threading.Event(); c.running = True; c.base = 'http://offline'; c.headers = {}; c.client = NS(close=closed.set); c._workspace_key = lambda conv: 'offline'
        c.run = lambda rid: {'id': rid, 'status': 'running' if c.running else 'cancelled' if mode not in {'healthy', 'recover'} else 'succeeded'}; c.container_runs = lambda conv: {}; c.close_sandbox = lambda *a: {}
        def cancel(*a, **kw): c.running = False; return NS(status_code=200, raise_for_status=lambda: None)
        c.client.post = cancel
        def chat(*a, **kw):
            c.n = 1
            if mode == 'timeout': raise httpx.ReadTimeout('client timeout')
            if mode == 'recover': raise httpx.ReadError('stream dropped')
            if mode == 'healthy': assert sampled.wait(2); c.running = False; return ('好', 0.01)
            if mode == 'nonterminal': return ('', 0.01)
            if mode == 'memory': barrier.wait(timeout=2)
            assert closed.wait(2); return ('', 0.03)
        def follow(*a): c.running = False; return 0.01
        c.chat, c.follow = (chat, follow); return c
    def old(client, case, uid, *a):
        if mode in {'timeout', 'nonterminal'}: return legacy(client, case, uid, *a)
        try:
            client.chat(f'longtask-lc2-{uid}', 'work')
        except httpx.TimeoutException: return NS(ok=False, fake_green=False, fail_reason='wall_clock')
        except httpx.TransportError: client.follow(f'longtask-lc2-{uid}', 1)
        return NS(ok=mode in {'healthy', 'recover'}, fake_green=False, fail_reason='')
    monkeypatch.setattr(driver.lte, 'run_case', old); factory.snapshot = original.snapshot
    if mode == 'deadline': monkeypatch.setattr(driver.cli, '_night_bounds', lambda now, meta: (now, now, now + timedelta(seconds=0.03)))
    case = dict(regular(), source='testdata/longtask-eval/LC2.json', source_id='LC2', group='N', rounds=2 if mode == 'memory' else 1)
    def memory(): sampled.set(); return 8191 if mode == 'memory' and len(offline.clients) == 2 and all(c.n == 1 for c in offline.clients) else 8192
    kw = {'mem_reader': memory} if mode in {'memory', 'healthy'} else {}
    report = driver.run_plan([case], doc['meta'], tmp_path, factory=factory, clock=lambda: at('03:29'), gate=lambda *a: (True, 'offline'), **kw)
    assert report['ok'] is (mode in {'healthy', 'recover'}) and all(not c.running for c in offline.clients); assert all(c.bills == [('1', 'succeeded' if mode in {'healthy', 'recover'} else 'cancelled')] for c in offline.clients)
    if mode == 'recover': assert next(Path(report['archive']).glob('runs/*/*/artifacts/turns/R01/nested/report.txt')).read_text() == 'version1'
def test_snapshot_exact_paths_without_stale_delivery(driver, offline, tmp_path, doc, monkeypatch):
    original = offline.factory
    def factory(case, uid):
        c = original(case, uid); workspace = c.workspace; arts = c.artifacts; c.artifacts = lambda conv: [dict(a, title=f'report{a['id']}.txt') for a in arts(conv)]
        def renamed(conv): row = workspace(conv); row['files'][0]['path'] = f'outputs/new{c.n}.txt'; return row
        c.workspace = renamed; return c
    factory.snapshot = original.snapshot; report = driver.run_plan([regular()], doc['meta'], tmp_path, factory=factory, clock=lambda: at('22:00')); root = next(Path(report['archive']).glob('runs/*/*')) / 'artifacts'; assert sorted(p.name for p in root.iterdir()) == ['new2.txt', 'turns']; assert (root / 'turns/R01/new1.txt').read_text() == 'version1'
@pytest.mark.parametrize('mode', ['overcharge', 'unknown'])
def test_accounting_evidence_never_fake_passes(driver, offline, tmp_path, doc, mode):
    original = offline.factory
    def factory(case, uid):
        c = original(case, uid)
        def bill(rid, *, status):
            if mode == 'unknown': raise TimeoutError('billing unknown')
            return {'run_id': rid, 'points': '1'}
        c.billing = bill; return c
    factory.snapshot = original.snapshot; report = driver.run_plan([regular(status='failed')], doc['meta'], tmp_path, factory=factory, clock=lambda: at('22:00')); evidence = json.loads(next(Path(report['archive']).glob('runs/*/*/evidence.json')).read_text()); assert not report['ok']
    assert evidence['billing_overcharges'] == 1 if mode == 'overcharge' else 'billing unknown' in evidence['error_message']
@pytest.mark.parametrize('mode', ['turns', 'domains', 'archive', 'changed'])
def test_review_evidence_contracts(driver, offline, tmp_path, doc, monkeypatch, mode):
    original = offline.factory
    def factory(case, uid):
        c = original(case, uid); chat = c.chat
        def ask(conv, text, **kw):
            if mode == 'domains': assert all(d in text for d in case['allowed_domains']) and all(w in text for w in ('跳转', '引用', '登录'))
            return chat(conv, text, **kw)
        c.chat = ask
        if mode in {'archive', 'changed'}:
            c.artifacts = lambda conv: [{'id': str(n), 'title': f'report{n}.txt', 'kind': 'txt'} for n in range(max(1, c.n * 12 - 79), c.n * 12 + 1)]
            c.workspace = lambda conv: {'idle': True, 'files': [{'path': f'outputs/nested/report{n}.txt', 'delivery_sha256': hashlib.sha256(b'changed' if mode == 'changed' and c.n >= 7 and (n == 1) else c.download(str(n))).hexdigest()} for n in range(1, c.n * 12 + 1)]}
        return c
    factory.snapshot = original.snapshot; case = dict(regular(), turns=[{'prompt': 'work'} for _ in range(20 if mode == 'turns' else 10)])
    if mode == 'domains': case['allowed_domains'] = ['www.gov.cn', 'www.stats.gov.cn']
    report = driver.run_plan([case], doc['meta'], tmp_path, factory=factory, clock=lambda: at('22:00')); assert report['ok'] is (mode != 'changed'); out = next(Path(report['archive']).glob('runs/*/*')); evidence = json.loads((out / 'evidence.json').read_text())
    if mode == 'turns': assert evidence['completed_turns'] == 20
    if mode == 'archive': assert (out / 'artifacts/turns/R10/nested/report1.txt').read_text() == 'version1' and len(evidence['artifact_turns'][-1]) == 120
def test_review_n_continues_after_dispatch_cutoff(driver, offline, tmp_path, doc, monkeypatch):
    original = offline.factory; now = [at('03:29')]; ready = threading.Event(); ended = threading.Event()
    def factory(case, uid):
        c = original(case, uid); index = len(offline.clients); chat = c.chat
        def ask(conv, text, **kw):
            if index == 1: assert ready.wait(2)
            elif c.n == 0: ready.set(); assert ended.wait(2)
            return chat(conv, text, **kw)
        c.chat = ask; return c
    factory.snapshot = original.snapshot; can_dispatch = driver.cli.can_dispatch; monkeypatch.setattr(driver.cli, 'can_dispatch', lambda t, m, meta: ended.set() or can_dispatch(t, m, meta) if t == at('03:30') else can_dispatch(t, m, meta)); execute_one = driver._execute
    def execute(*a, **kw): result = execute_one(*a, **kw); now[0] = at('03:30'); return result
    monkeypatch.setattr(driver, '_execute', execute); report = driver.run_plan([dict(regular(), group='N', rounds=2)], doc['meta'], tmp_path, factory=factory, clock=lambda: now[0], gate=lambda *a: (True, 'offline')); assert report['ok'] and [c.n for c in offline.clients] == [2, 2]


# Refs #1506, #1562: dispatch waits use fake clocks without real sleeps.
REJECT_LOAD = 'MemAvailable 20000 MB; precheck exit 1: reject load1=8.50'


@pytest.fixture
def gate_clock():
    class Clock:
        value = at('22:00')

        def __init__(self):
            self.sleeps = []

        def __call__(self):
            return self.value

        def wait(self, seconds):
            self.sleeps.append(seconds)
            self.value += timedelta(seconds=seconds)

    return Clock()


@pytest.mark.parametrize('ready_after,budget,steps,allowed', [
    (2, 900, [30, 30], True),
    (99, 900, [30] * 30, False),
    (99, 0, [], False),
    (99, 45, [30, 15], False),
])
def test_wait_gate_recovery_and_budget(runner, doc, gate_clock, ready_after, budget,
                                      steps, allowed):
    checks, waits = [], []

    def gate(*args):
        checks.append(args)
        return (True, 'ok') if len(checks) > ready_after else (False, REJECT_LOAD)

    ok, reason = runner.wait_for_dispatch_gate(
        1, doc['meta'], gate=gate, clock=gate_clock, sleep_fn=gate_clock.wait,
        max_wait_s=budget, on_wait=lambda *args: waits.append(args))
    assert ok is allowed and gate_clock.sleeps == steps
    assert len(checks) == len(steps) + 1
    assert waits == [(n + 1, sum(steps[:n]), REJECT_LOAD) for n in range(len(steps))]
    if allowed:
        assert reason == 'ok (after 60s, 2 retries)'
    elif steps:
        assert reason == f'{REJECT_LOAD} (waited {budget}s, {len(checks)} checks)'
    else:
        assert reason == REJECT_LOAD


@pytest.mark.parametrize('clock_step', [0, -30], ids=['frozen', 'rollback'])
def test_wait_gate_budget_without_advancing_clock(runner, doc, gate_clock, clock_step):
    gate_clock.value = at('23:00')
    checks = []

    def gate(*args):
        checks.append(args)
        assert len(checks) <= 31, 'dispatch gate exceeded its 900s wait budget'
        return False, REJECT_LOAD

    def wait(seconds):
        gate_clock.sleeps.append(seconds)
        gate_clock.value += timedelta(seconds=clock_step)

    ok, reason = runner.wait_for_dispatch_gate(
        1, doc['meta'], gate=gate, clock=gate_clock, sleep_fn=wait)
    assert not ok
    assert gate_clock.sleeps == [30] * 30 and len(checks) == 31
    assert reason == f'{REJECT_LOAD} (waited 900s, 31 checks)'


@pytest.mark.parametrize('start,minutes,reason,calls', [
    ('21:59', 1, 'window', 0),
    ('03:30', 1, 'cutoff', 0),
    ('03:20', 35, 'hard_stop', 0),
    ('03:29:40', 1, 'load1', 1),
])
def test_wait_gate_time_rejections_never_sleep(runner, doc, gate_clock, start,
                                               minutes, reason, calls):
    gate_clock.value = at(start)
    checks = []

    def gate(*args):
        checks.append(args)
        return False, REJECT_LOAD

    ok, detail = runner.wait_for_dispatch_gate(
        minutes, doc['meta'], gate=gate, clock=gate_clock, sleep_fn=gate_clock.wait)
    assert not ok and reason in detail
    assert len(checks) == calls and gate_clock.sleeps == []


@pytest.mark.parametrize('ready', [True, False])
def test_wait_gate_precheck_crosses_cutoff(runner, doc, gate_clock, ready):
    gate_clock.value = at('03:29:50')

    def precheck():
        gate_clock.value = at('03:30:10')
        return ready, 'ready' if ready else REJECT_LOAD

    def gate(now, minutes, meta):
        return runner.check_dispatch_gates(now, minutes, meta, mem_reader=lambda: 20000,
                                          precheck=precheck, clock=gate_clock)

    ok, reason = runner.wait_for_dispatch_gate(
        1, doc['meta'], gate=gate, clock=gate_clock, sleep_fn=gate_clock.wait)
    assert not ok and 'cutoff' in reason and gate_clock.sleeps == []


@pytest.mark.parametrize('mode', ['already', 'event', 'truthy'])
def test_wait_gate_cancel(runner, doc, gate_clock, mode):
    cancel, checks = threading.Event(), []
    if mode == 'already':
        cancel.set()

    def wait(seconds):
        gate_clock.wait(seconds)
        if mode == 'event':
            cancel.set()
        return mode == 'truthy'

    def gate(*args):
        checks.append(args)
        return False, REJECT_LOAD

    ok, reason = runner.wait_for_dispatch_gate(
        1, doc['meta'], gate=gate, clock=gate_clock, sleep_fn=wait, cancel=cancel)
    assert not ok and reason == 'cancelled while waiting for dispatch gate'
    assert len(checks) == (0 if mode == 'already' else 1)
    assert gate_clock.sleeps == ([] if mode == 'already' else [30])


@pytest.mark.parametrize('second_recovers', [True, False])
def test_run_plan_wait_budget_per_run(driver, offline, tmp_path, doc, gate_clock,
                                     capsys, second_recovers):
    checks = {}

    def gate(*args):
        run = len(offline.clients)
        checks[run] = checks.get(run, 0) + 1
        recover = run == 0 or second_recovers or run == 2
        return (True, 'ok') if recover and checks[run] >= 3 else (False, REJECT_LOAD)

    plan = [dict(regular(), rounds=3)]
    report = driver.run_plan(plan, doc['meta'], tmp_path, factory=offline.factory,
                             clock=gate_clock, gate=gate, wait_fn=gate_clock.wait)
    assert report['ok'] is second_recovers
    root = Path(report['archive'])
    if second_recovers:
        assert checks == {0: 3, 1: 3, 2: 3}
        assert gate_clock.sleeps == [30] * 6
        assert not (root / 'dispatch.json').exists()
    else:
        assert checks == {0: 3, 1: 31}
        assert gate_clock.sleeps == [30] * 32
        dispatch = json.loads((root / 'dispatch.json').read_text())
        assert dispatch['stopped_at'] == gate_clock().isoformat()
        assert dispatch['reason'] == f'{REJECT_LOAD} (waited 900s, 31 checks)'
    assert len(offline.clients) == (3 if second_recovers else 1)
    for run in root.glob('runs/*/*'):
        assert json.loads((run / 'grade.json').read_text())['ok']
        assert (run / 'artifacts/nested/report.txt').read_text() == 'version2'
    output = capsys.readouterr().out
    assert 'gate=wait' in output and 'gate=allow' in output
    assert 'after 60s, 2 retries' in output


def test_run_plan_initial_gate_timeout(driver, offline, tmp_path, doc, gate_clock):
    report = driver.run_plan([regular(), dict(regular(), id='FB2')], doc['meta'],
                             tmp_path, factory=offline.factory, clock=gate_clock,
                             gate=lambda *args: (False, REJECT_LOAD),
                             wait_fn=gate_clock.wait)
    assert not report['ok'] and not offline.clients
    assert gate_clock.sleeps == [30] * 30
    dispatch = json.loads((Path(report['archive']) / 'dispatch.json').read_text())
    assert dispatch['stopped_at'] == gate_clock().isoformat()
    assert dispatch['reason'] == f'{REJECT_LOAD} (waited 900s, 31 checks)'


@pytest.mark.parametrize('start,minutes,crosses', [
    ('21:59', 1, False), ('03:30', 1, False), ('03:20', 35, False),
    ('03:29:40', 1, False), ('03:29:50', 1, True),
])
def test_run_plan_time_rejection(driver, offline, tmp_path, doc, gate_clock,
                                start, minutes, crosses):
    gate_clock.value = at(start)

    def gate(*args):
        if crosses:
            gate_clock.value = at('03:30:10')
        return False, REJECT_LOAD

    report = driver.run_plan([dict(regular(), estimated_minutes=minutes)], doc['meta'],
                             tmp_path, factory=offline.factory, clock=gate_clock,
                             gate=gate, wait_fn=gate_clock.wait)
    assert not report['ok'] and not offline.clients and not gate_clock.sleeps
    assert (Path(report['archive']) / 'dispatch.json').exists()


def test_n_group_cancel_interrupts_wait(driver, offline, tmp_path, doc, gate_clock,
                                       monkeypatch):
    waiting, cancelled = threading.Event(), threading.Event()
    calls = []

    def gate(*args):
        calls.append(args)
        return (True, 'ok') if len(calls) == 1 else (False, REJECT_LOAD)

    def execute(case, n, batch, factory, meta, clock, cancel, seed, **kwargs):
        assert waiting.wait(2)
        cancel.set()
        cancelled.set()
        out = batch / 'runs' / case['id'] / str(n)
        out.mkdir(parents=True)
        driver._json(out / 'evidence.json', {})
        return {'ok': False, 'out': str(out)}

    def wait(seconds):
        gate_clock.wait(seconds)
        waiting.set()
        assert cancelled.wait(2)

    monkeypatch.setattr(driver, '_execute', execute)
    report = driver.run_plan([dict(regular(), group='N', rounds=3)], doc['meta'],
                             tmp_path, factory=offline.factory, clock=gate_clock,
                             gate=gate, wait_fn=wait)
    assert not report['ok'] and len(calls) == 2 and gate_clock.sleeps == [30]
    dispatch = json.loads((Path(report['archive']) / 'dispatch.json').read_text())
    assert dispatch['reason'] == 'cancelled while waiting for dispatch gate'


@pytest.mark.parametrize('injected_wait', [True, False])
def test_n_group_timeout_wakes_other_waiter(driver, offline, tmp_path, doc, gate_clock,
                                           monkeypatch, injected_wait):
    local = threading.local()
    ready, waiting, mapped = threading.Event(), threading.Event(), threading.Event()
    futures, writes, checks = [], [], {1: 0, 2: 0}
    sleeps = {1: [], 2: []}
    original_pool, original_wait, original_json = (
        driver.ThreadPoolExecutor, driver.cli.wait_for_dispatch_gate, driver._json)

    class Pool(original_pool):
        def map(self, fn, items):
            def run(n):
                local.n = n
                if n == 2:
                    assert ready.wait(2)
                return fn(n)
            futures.extend(self.submit(run, n) for n in items)
            mapped.set()
            return (future.result(timeout=2) for future in futures)

    def wait(seconds):
        sleeps[local.n].append(seconds)
        if local.n == 1:
            gate_clock.wait(seconds)
            if len(sleeps[1]) == 20:
                ready.set()
                assert waiting.wait(2)
        elif len(sleeps[2]) == 1:
            waiting.set()
            assert mapped.wait(2)
            futures[0].result(timeout=2)
        else:
            gate_clock.wait(seconds)

    def wait_gate(*args, **kwargs):
        if not injected_wait:
            event_wait = kwargs['sleep_fn']
            def fake_event_wait(seconds):
                wait(seconds)
                return event_wait(0)
            kwargs['sleep_fn'] = fake_event_wait
        return original_wait(*args, **kwargs)

    def gate(*args):
        checks[local.n] += 1
        return False, f'{REJECT_LOAD}; run {local.n}'

    def write(path, value):
        original_json(path, value)
        if path.name == 'dispatch.json':
            writes.append(dict(value))

    monkeypatch.setattr(driver, 'ThreadPoolExecutor', Pool)
    monkeypatch.setattr(driver.cli, 'wait_for_dispatch_gate', wait_gate)
    monkeypatch.setattr(driver, '_json', write)
    report = driver.run_plan([dict(regular(), group='N', rounds=3)], doc['meta'],
                             tmp_path, factory=offline.factory, clock=gate_clock, gate=gate,
                             wait_fn=wait if injected_wait else None)
    assert not report['ok'] and not offline.clients
    assert checks == {1: 31, 2: 1}
    assert sleeps == {1: [30] * 30, 2: [30]}
    assert gate_clock() == at('22:15')
    assert writes == [{'stopped_at': at('22:15').isoformat(),
                       'reason': f'{REJECT_LOAD}; run 1 (waited 900s, 31 checks)'}]
    assert json.loads((Path(report['archive']) / 'dispatch.json').read_text()) == writes[0]


def test_n_group_gate_stop_preserves_inflight_run(driver, offline, tmp_path, doc,
                                                  gate_clock, monkeypatch):
    started, stopped = threading.Event(), threading.Event()
    checks, completed = [], []
    original_execute, original_json = driver._execute, driver._json

    def gate(*args):
        checks.append(args)
        return (True, 'ok') if len(checks) == 1 else (False, REJECT_LOAD)

    def execute(*args, **kwargs):
        started.set()
        assert stopped.wait(2)
        result = original_execute(*args, **kwargs)
        assert not args[6].is_set()
        completed.append(result)
        return result

    def wait(seconds):
        assert started.wait(2)
        gate_clock.wait(seconds)

    def write(path, value):
        original_json(path, value)
        if path.name == 'dispatch.json':
            stopped.set()

    monkeypatch.setattr(driver, '_execute', execute)
    monkeypatch.setattr(driver, '_json', write)
    report = driver.run_plan([dict(regular(), group='N', rounds=3)], doc['meta'],
                             tmp_path, factory=offline.factory, clock=gate_clock, gate=gate,
                             wait_fn=wait)
    assert not report['ok'] and len(offline.clients) == len(completed) == 1
    assert completed[0]['ok']
    assert (Path(completed[0]['out']) / 'artifacts/nested/report.txt').read_text() == 'version2'
    assert gate_clock.sleeps == [30] * 30 and len(checks) == 32


@pytest.mark.parametrize('kwargs', [
    {'gate_poll_s': 0}, {'gate_poll_s': -1}, {'gate_max_wait_s': -1},
])
def test_run_plan_invalid_wait_options(driver, offline, tmp_path, doc, kwargs):
    with pytest.raises(ValueError, match='gate_'):
        execute(driver, offline, tmp_path, doc, **kwargs)
    assert not list(tmp_path.iterdir()) and not offline.clients


def install_cli_clock(runner, monkeypatch, gate_clock):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return gate_clock().astimezone(tz)

    monkeypatch.setattr(runner, 'datetime', Frozen)
    monkeypatch.setattr(runner, 'time_mod', NS(sleep=gate_clock.wait), raising=False)
    monkeypatch.setattr(runner, 'read_mem_available_mb', lambda: 20000)


@pytest.mark.parametrize('custom', [False, True])
def test_cli_wait_and_driver_options(runner, driver, monkeypatch, gate_clock,
                                    tmp_path, capsys, custom):
    install_cli_clock(runner, monkeypatch, gate_clock)
    checks, calls = [], []

    def precheck(cmd):
        checks.append(cmd)
        return (len(checks) >= 3, 'ok' if len(checks) >= 3 else REJECT_LOAD)

    monkeypatch.setattr(runner, 'run_precheck', precheck)
    monkeypatch.setattr(driver, 'run_plan', lambda *args, **kw:
                        calls.append(kw) or {'ok': True, 'archive': str(tmp_path)})
    options = ['--gate-poll-seconds', '10', '--gate-max-wait-seconds', '40'] if custom else []
    assert runner.main(['--cases', 'CAP1', '--stack', 'offline', '--precheck-cmd',
                        'offline-check', '--archive-dir', str(tmp_path), *options]) == 0
    assert gate_clock.sleeps == ([10, 10] if custom else [30, 30])
    assert checks == ['offline-check'] * 3
    assert calls[0]['gate_poll_s'] == (10 if custom else 30)
    assert calls[0]['gate_max_wait_s'] == (40 if custom else 900)
    assert calls[0]['gate'](gate_clock(), 1, runner.load_cases()['meta'])[0]
    output = capsys.readouterr().out
    assert 'gate=wait' in output and 'gate=allow' in output and '2 retries' in output


@pytest.mark.parametrize('dry,budget', [(True, 900), (False, 0), (False, 900)])
def test_cli_rejected_precheck_wait_policy(runner, driver, monkeypatch, gate_clock,
                                          dry, budget, tmp_path, capsys):
    install_cli_clock(runner, monkeypatch, gate_clock)
    checks = []

    def precheck(cmd):
        checks.append(cmd)
        return False, REJECT_LOAD

    def unexpected_run(*args, **kwargs):
        pytest.fail('rejected startup must not run the plan')

    monkeypatch.setattr(runner, 'run_precheck', precheck)
    monkeypatch.setattr(driver, 'run_plan', unexpected_run)
    args = ['--cases', 'CAP1', '--precheck-cmd', 'offline-check',
            '--gate-max-wait-seconds', str(budget), '--archive-dir', str(tmp_path)]
    result = runner.main([*args, *(['--dry-run'] if dry else [])])
    assert result == (0 if dry else 2)
    retries = 0 if dry or budget == 0 else 30
    assert len(checks) == retries + 1 and gate_clock.sleeps == [30] * retries
    output = capsys.readouterr().out
    assert 'gate=reject:' in output
    if dry:
        assert 'gate=wait' not in output


@pytest.mark.parametrize('flag,value', [
    ('--gate-poll-seconds', '0'), ('--gate-poll-seconds', '-1'),
    ('--gate-max-wait-seconds', '-1'),
])
def test_cli_invalid_wait_options(runner, capsys, flag, value):
    with pytest.raises(SystemExit) as exc:
        runner.main(['--cases', 'CAP1', '--dry-run', flag, value])
    assert exc.value.code != 0 and flag in capsys.readouterr().err


@pytest.mark.parametrize("status,points,late,bad", [
    ("failed", "1.000", False, True), ("failed", "0.000", False, False),
    ("cancelled", "1.000", False, False), ("paused", "1.000", False, False),
    ("cancelled", "1.000", True, True), ("paused", "1.000", True, True)])
def test_outcome_billing_redline(driver, status, points, late, bad):
    record = {"run": {"status": status}, "events": [
        {"type": "agent.step", "created_at": "2026-12-11T10:00:01",
         "payload": {"phase": "model"}},
        {"type": "run.status", "created_at": "2026-12-11T10:00:05",
         "payload": {"status": status}},
        {"type": "run.timing", "created_at": "2026-12-11T10:00:10", "payload": {
            "started_at": "2026-12-11T10:00:00",
            "ms": {"done": 10000}, "llm_ms": [[1000, 2000], *([[6000, None]] if late else [])]}}]}
    assert driver.edu_driver.billing_violation(record, points, points) is bad


@pytest.mark.parametrize("bill", ["0.000", "0.500", "1.000"])
def test_review5_cancelled_bill_compares_independent_usage(driver, offline, tmp_path, doc, monkeypatch, bill):
    original = offline.factory
    def factory(case, uid):
        client = original(case, uid)
        client.billing = lambda rid, **kw: {"points": bill}
        client.events = lambda rid: [{"type": "run.status", "payload": {"status": "cancelled"}}]
        return client
    factory.snapshot = original.snapshot
    monkeypatch.setattr(driver, '_raw_usage_points', lambda client, rid: '0.500', raising=False)
    report = driver.run_plan([regular(status='cancelled')], doc['meta'], tmp_path, factory=factory,
                             clock=lambda: at('22:00'), gate=lambda *a: (True, 'offline'))
    evidence = json.loads(next(Path(report['archive']).glob('runs/*/*/evidence.json')).read_text())
    assert bool(evidence.get('billing_overcharges')) is (bill != '0.500')


@pytest.mark.parametrize("late", [False, True])
def test_review6_cap_wall_stop_checked_before_special_finish(driver, offline, tmp_path, doc, monkeypatch, late):
    import test_pico_deep_eval_special as cases
    harness = cases.harness.__wrapped__(driver.special, driver, offline, monkeypatch, tmp_path)
    events = [cases.event('run.status', code='wall.stop')]
    if late: events.append(cases.event('agent.step', phase='model'))
    report = harness.run([cases.case(doc, 'CAP1', events=events, chat_elapsed=300)])
    evidence = cases.evidence(report)
    assert evidence['status'] == 'paused'
    assert bool(evidence.get('billing_overcharges')) is late
    assert report['ok'] is not late


def test_review5_probe_uses_isolated_container_and_remaining_deadline(driver, monkeypatch):
    client = NS(stack='offline', release_by=time.monotonic() + 3)
    def read(args, **kwargs):
        assert args[:5] == ['docker', 'exec', '-e', 'PYTHONPATH=/app/services/api:/app/services/orchestrator', 'ruler-offline-api']
        assert args[-1] == 'run' and kwargs['text'] and 0 < kwargs['timeout'] <= 3
        return '"0.500"'
    monkeypatch.setattr(driver.subprocess, 'check_output', read)
    assert driver._raw_usage_points(client, 'run') == '0.500'
