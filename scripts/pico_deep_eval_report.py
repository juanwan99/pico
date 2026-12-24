"""B1-4: offline archive reporting; every attempt remains visible."""
import csv
import importlib.util
import json
import re
from datetime import datetime
from fractions import Fraction
from pathlib import Path

_spec = importlib.util.spec_from_file_location('deep_report_checkers',
    Path(__file__).resolve().parents[1] / 'testdata/deep-eval/checkers.py')
_checkers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_checkers)
REDLINES = _checkers.REDLINES
COLUMNS = ['batch', 'case_id', 'group', 'expected_outcome', 'round', 'uid', 'run_ids', 'status',
           'window_overlap', 'grade_ok', 'reliability_clean', 'redlines', 'elapsed_s', 'active_work_s',
           'total_tokens', 'unchecked', 'compactions', 'compaction_failed', 'archive_path', 'error_message']


def _read(path):
    # Discovery includes interrupted runs with only meta or evidence; absent grades stay false.
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def _sum_tokens(values):
    values = list(values)
    if 'unknown' in values:
        return 'unknown'
    counts = [int(v) for v in values if v is not None]
    return str(sum(counts)) if counts else None


def _run(batch, path):
    meta, e, grade, bills, _ = [_read(path / f'{name}.json') for name in (
        'meta', 'evidence', 'grade', 'billing', 'observations')]
    case = meta.get('case', {})
    tokens = _sum_tokens(r['pico_tokens'] for r in bills['runs']) if 'runs' in bills else _sum_tokens(b['total_tokens'] for b in bills.values())
    entries = ((r['run_id'], r) for r in bills['runs']) if 'runs' in bills else bills.items()
    unchecked = [f"{rid} 未核：{bill['raw_reconciliation']['reason']}" for rid, bill in entries
                 if bill.get('edu_tokens') == 'unchecked']
    redlines = [f'{k}={"unknown" if e[k] is None else e[k]}' for k in REDLINES
                if k in e and (e[k] is None or e[k] > 0)]
    redlines += grade.get('reliability_failures', [])
    if tokens == 'unknown': redlines.append('billing unknown')
    redlines += [f'{k}={e[k]}' for k in ('login_attempted', 'cleanup_errors') if e.get(k)]
    if e.get('reconciliation_error', 0) > 0:
        redlines.append(f'reconciliation_error={e["reconciliation_error"]}')
    redlines = list(dict.fromkeys(redlines))
    elapsed = e.get('elapsed_seconds')
    if elapsed is None and e.get('started_at') and e.get('ended_at'):
        elapsed = (datetime.fromisoformat(e['ended_at']) - datetime.fromisoformat(
            e['started_at'])).total_seconds()
    return {'batch': batch.name, 'case_id': case.get('id', path.parent.name),
        'group': case.get('group', ''), 'expected_outcome': case.get('expected_outcome', 'pass'),
        'round': meta.get('round', 0), 'uid': meta.get('uid', ''), 'run_ids': e.get('run_ids', []),
        'status': e.get('status', ''), 'window_overlap': bool(e.get('window_overlap')),
        'grade_ok': bool(grade.get('ok')), 'reliability_clean': not redlines, 'redlines': redlines,
        'elapsed_s': elapsed, 'active_work_s': e.get('active_work_seconds'),
        'total_tokens': tokens, 'unchecked': unchecked,
        'compactions': e.get('compactions', 0), 'compaction_failed': e.get('compaction_failed', 0),
        'archive_path': str(path), 'error_message': e.get('error_message', '')}


def discover_runs(archive_path):
    root = Path(archive_path)
    if not root.exists(): raise FileNotFoundError(root)
    batches = [root] if (root / 'runs').is_dir() or (root / 'meta.json').exists() else [
        p for p in sorted(root.iterdir()) if p.is_dir() and re.fullmatch(
            r'\d{8}-\d{6}-[0-9a-f]{6}', p.name)]
    runs = [_run(batch, path) for batch in batches for path in (batch / 'runs').glob('*/*')
            if path.is_dir() and any((path / f'{n}.json').exists() for n in ('evidence', 'meta'))]
    return sorted(runs, key=lambda r: (r['batch'], r['case_id'], r['round'],
                                      Path(r['archive_path']).name))


def _streak(rows):
    current = longest = 0
    for r in rows:
        current = 0 if r['grade_ok'] else current + 1
        longest = max(longest, current)
    return longest


def _percentile(values, q):
    if not values: return None
    values = sorted(values); index = (len(values) - 1) * q
    low = int(index); high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (index - low)


def _fault(row):
    cid = row['case_id']
    if re.fullmatch(r'CAP[1-4]', cid): return 'CAP'
    if re.fullmatch(r'DF[1-3]_(RECOVER|EXHAUST)', cid):
        return 'D_FAULT_' + cid.rsplit('_', 1)[1]
    if re.fullmatch(r'DR[1-3]', cid): return 'D_RESTART'
    return None


def _gate(rows, threshold, extra=True):
    passed = sum(r['grade_ok'] for r in rows); total = len(rows)
    ok = bool(total and Fraction(passed, total) >= threshold and extra)
    return {'total_runs': total, 'passed_runs': passed, 'pass_rate': passed / total if total else None,
                'threshold': str(threshold), 'ok': ok if total else None,
                'status': ('pass' if ok else 'fail') if total else 'na'}


def summarize_archive(archive_path, *, baseline_path=None):
    runs = discover_runs(archive_path); valid = [r for r in runs if not r['window_overlap']]
    cases = {}
    for cid in sorted({r['case_id'] for r in runs}):
        all_rows = [r for r in runs if r['case_id'] == cid]
        rows = [r for r in valid if r['case_id'] == cid]
        stats = _gate(rows, Fraction(1)); elapsed = [r['elapsed_s'] for r in rows
                                                  if r['elapsed_s'] is not None]
        cases[cid] = {'group': all_rows[0]['group'], 'expected_outcome': all_rows[0]['expected_outcome'],
            'total_runs': len(all_rows), 'valid_runs': len(rows),
            'window_overlap_runs': len(all_rows) - len(rows),
            'passed_runs': stats['passed_runs'], 'pass_rate': stats['pass_rate'],
            'p50_s': _percentile(elapsed, .5), 'p90_s': _percentile(elapsed, .9),
            'total_tokens': _sum_tokens(r['total_tokens'] for r in rows),
            'compactions': sum(r['compactions'] for r in rows),
            'compaction_failed': sum(r['compaction_failed'] or 0 for r in rows),
            'max_consecutive_failures': _streak(rows),
            'ok': bool(rows) and all(r['grade_ok'] and r['reliability_clean'] for r in rows)}
    delivery = [r for r in valid if not _fault(r)]
    groups = {}
    for name, threshold in [('R+A', Fraction(9, 10)), ('B', Fraction(85, 100)),
            ('C', Fraction(83, 100)), ('N', Fraction(9, 10)), ('F_func', Fraction(5, 6)),
            ('F_conc', Fraction(1)), ('E', Fraction(7, 8))]:
        rows = [r for r in delivery if (
            r['group'] in {'R', 'A'} if name == 'R+A' else
            r['group'] == 'F' and r['case_id'] != 'FB_CONC' if name == 'F_func' else
            r['case_id'] == 'FB_CONC' if name == 'F_conc' else r['group'] == name)]
        extra = all(r['reliability_clean'] for r in rows) if name == 'E' else True
        if name == 'C': extra = all(r['compaction_failed'] == 0 for r in rows)
        if name == 'N':
            extra = all(cases[c]['pass_rate'] >= .9 and cases[c]['max_consecutive_failures'] < 2
                        for c in {r['case_id'] for r in rows})
        groups[name] = _gate(rows, threshold, extra)
    faults = {}
    for name in ('CAP', 'D_FAULT_RECOVER', 'D_FAULT_EXHAUST', 'D_RESTART'):
        rows = [r for r in valid if _fault(r) == name]
        faults[name] = _gate(rows, Fraction(1), all(r['reliability_clean'] for r in rows))
        if name == 'D_RESTART':
            faults[name]['outcomes'] = {k: sum((
                'succeeded' if r['status'] == 'succeeded' else
                'failed_clean' if r['status'] == 'failed' and r['grade_ok'] and
                r['reliability_clean'] else 'other') == k for r in rows)
                for k in ('succeeded', 'failed_clean', 'other')}
    incidents = [r for r in valid if r['redlines']]
    s = {'total_runs': len(runs), 'valid_runs': len(valid), 'runs': runs, 'cases': cases,
        'unchecked_count': sum(len(r['unchecked']) for r in valid),
        'window_overlap_runs': [r for r in runs if r['window_overlap']],
        'reliability_incidents': incidents,
        'delivery_groups': groups, 'fault_groups': faults,
        'ok': bool(valid) and not incidents and all(g['status'] != 'fail'
                                                for g in [*groups.values(), *faults.values()])}
    if baseline_path is not None:
        baseline = json.loads(Path(baseline_path).read_text(encoding='utf-8'))
        baseline = baseline.get('cases', baseline); comparison = {}
        for cid in sorted(cases.keys() & baseline.keys()):
            c, b = cases[cid], baseline[cid]; rate = b.get('pass_rate')
            seconds = b.get('p50_s', b.get('elapsed_s')); regressions = []
            delta = c['pass_rate'] - rate if c['pass_rate'] is not None and rate is not None else None
            ratio = c['p50_s'] / seconds if c['p50_s'] is not None and seconds else None
            if delta is not None and delta < 0: regressions.append('pass_rate')
            if b.get('ok') and not c['ok']: regressions.append('ok')
            if ratio is not None and ratio >= 2: regressions.append('p50_s')
            comparison[cid] = {'pass_rate_delta': delta, 'p50_ratio': ratio, 'regressions': regressions}
        s['baseline'] = comparison
    return s


def render_markdown(summary):
    s = summary
    lines = ['# Pico 深度测试报表', '', '## 总览', '',
             f'结论：{"通过" if s["ok"] else "未通过"}；全量 {s["total_runs"]}，有效 {s["valid_runs"]}。',
             f'有效运行中实扣未核 {s["unchecked_count"]} 条。']
    if not s['valid_runs']: lines.append('无有效运行记录。')
    def table(title, rows, columns):
        lines.extend(['', f'## {title}', '', '| ' + ' | '.join(columns) + ' |',
                      '| ' + ' | '.join('---' for _ in columns) + ' |'])
        for row in rows:
            lines.append('| ' + ' | '.join(str(row.get(k, '')).replace('|', '\\|').replace(
                '\n', '<br>') for k in columns) + ' |')
    evidence_cols = ['batch', 'case_id', 'round', 'run_ids', 'redlines', 'error_message', 'archive_path']
    table('系统可靠性红线（零容忍）', s['reliability_incidents'], evidence_cols)
    table('窗口越界隔离（不计入主统计）', s['window_overlap_runs'], evidence_cols)
    for title, key in [('交付类分组与门槛', 'delivery_groups'), ('故障与撞上限题单列', 'fault_groups')]:
        table(title, [dict(group=k, **v) for k, v in s[key].items()],
              ['group', 'total_runs', 'passed_runs', 'pass_rate', 'threshold', 'status', 'outcomes'])
    table('逐题统计（耗时秒 / token）', [dict(case_id=k, **v) for k, v in s['cases'].items()],
          ['case_id', 'group', 'expected_outcome', 'total_runs', 'valid_runs', 'window_overlap_runs',
           'passed_runs', 'pass_rate', 'p50_s', 'p90_s', 'total_tokens', 'compactions',
           'compaction_failed', 'max_consecutive_failures'])
    if 'baseline' in s:
        table('基线对照', [dict(case_id=k, **v) for k, v in s['baseline'].items()],
              ['case_id', 'pass_rate_delta', 'p50_ratio', 'regressions'])
    table('逐 run 全量明细（包含复跑与越界）', s['runs'], COLUMNS)
    lines.extend(['', '## 明细文件说明', '',
                  'summary.json：完整汇总；runs.csv：全量运行明细；report.md：本报告。',
                  '故障题以原始 grade 硬验为准；na 表示该组无有效运行，不视作通过。'])
    return '\n'.join(lines) + '\n'


def write_report(archive_path, *, out_dir=None, baseline_path=None):
    summary = summarize_archive(archive_path, baseline_path=baseline_path)
    out = Path(out_dir) if out_dir is not None else Path(archive_path)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n',
                                     encoding='utf-8')
    with (out / 'runs.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS); writer.writeheader()
        for row in summary['runs']:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
                             for k, v in row.items()})
    (out / 'report.md').write_text(render_markdown(summary), encoding='utf-8')
    return summary
