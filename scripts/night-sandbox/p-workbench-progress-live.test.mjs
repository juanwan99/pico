import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { cases, clockSeconds, fakeEvents, fakeRun, ledgerPlan, planEvents, rewrite, stateOk } from './p-workbench-progress-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-progress-live.mjs', import.meta.url));
const client = file => readFileSync(new URL('../../apps/librechat/client/src/' + file, import.meta.url), 'utf8');

test('a non-drill teacher stops before the browser', () => {
  const result = spawnSync(process.execPath, [script, '--base-url', 'https://invalid.example', '--edu-login', 'teacher',
    '--edu-school', DRILL_SCHOOL_ID], { encoding: 'utf8', env: { EDU_ACCEPT_PASSWORD: 'private-value' } });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /演练校/);
  assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
});

test('copy matches the product source', () => {
  const plan = client('utils/picoPlanChecklist.ts');
  for (const text of ['`第 ${next + 1} 步 / 共 ${plan.total} 步`', '`计划 · 停在${step}`', '步全部完成', '步，打勾 ']) {
    assert.ok(plan.includes(text), text);
  }
  assert.ok(client('hooks/Pico/usePicoTaskLedger.ts').includes('`已完成 · 用时 ${humanDuration(ms / 1000)}`'));
  assert.ok(client('components/Chat/RunLoadingIndicator.tsx').includes('`已用 ${humanDuration('));
  assert.ok(client('components/Chat/PlanChecklistBar.tsx').includes('max-h-[30vh] overflow-y-auto'));
});

const seen = item => ({ bar: '档位 Pico ' + (item.hint ?? '') + (item.pill ?? ''), hint: item.hint ?? '',
  clock: item.clock ? 253 : null, expected: 252, plan: item.plan ?? null, marks: item.marks ?? null });

test('each state passes only with its own clock, step count, plan and ticks', () => {
  assert.deepEqual(['已用 41 秒', '已用 4 分', '已用 4 分 12 秒', '等待回复'].map(clockSeconds), [41, 240, 252, null]);
  for (const [name, item] of Object.entries(cases)) {
    assert.ok(stateOk(item, seen(item)), name);
    const bad = [{ clock: item.clock ? 852 : 3 }, { clock: item.clock ? null : 252 }];
    if (item.hint) bad.push({ hint: '云端', bar: '云端' });
    if (item.pill) bad.push({ bar: '档位 Pico' });
    if (item.plan) bad.push({ plan: '计划 · 第 5 步 / 共 8 步' }, { marks: item.marks.slice(0, 8) });
    else bad.push({ bar: seen(item).bar + ' 共 7 步' }, { bar: seen(item).bar + ' 40%' }, { plan: '计划 · 共 7 步' });
    if (!item.events.length) bad.push({ bar: seen(item).bar + ' 已做 0 步' });
    for (const patch of bad) assert.equal(stateOk(item, { ...seen(item), ...patch }), false, name + JSON.stringify(patch));
  }
  assert.equal(stateOk(cases.failed, { ...seen(cases.failed), marks: cases.running.marks }), false, '停下后还有 ▶');
});

test('the real plan is judged from the last count in the ledger', () => {
  const complete = { type: 'plan.progress', payload: { customType: 'plan-complete', text: '~~x~~' } };
  assert.equal(ledgerPlan([...planEvents(0, 2), ...planEvents(1, 2)]), '计划 · 共 2 步，打勾 1 步');
  assert.equal(ledgerPlan([...planEvents(1, 2), complete]), '计划 · 2 步全部完成');
  assert.throws(() => ledgerPlan([]), /没有计划进度/);
});

test('only the planned run is rewritten, and its start stays put across reloads', async () => {
  const run = { id: 'r1', status: 'succeeded' };
  const now = Date.parse('2026-12-22T10:00:00Z');
  assert.deepEqual(fakeRun(run, cases.hours, now), { ...run, cancel_requested: false,
    started_at: '2026-12-22T08:30:00.000', ended_at: '2026-12-22T10:00:00.000' });
  assert.equal(fakeEvents('r1', cases.failed).at(-1).payload.code, 'pi.empty_response');
  const state = { item: cases.running, runId: 'r1', now: null };
  const call = async (url, json, date) => {
    let out = 'fallback';
    await rewrite({ request: () => ({ url: () => 'https://pico.invalid/api/pico/v1/' + url }), fallback: () => {},
      fetch: async () => ({ json: async () => json, headers: () => ({ date }) }),
      fulfill: ({ json: body }) => { out = body; } }, state);
    return out;
  };
  const other = { id: 'r2', status: 'succeeded' };
  const first = await call('tasks/t/runs', { runs: [run, other] }, 'Tue, 22 Dec 2026 10:00:00 GMT');
  assert.deepEqual(first.runs, [{ ...run, status: 'running', cancel_requested: false,
    started_at: '2026-12-22T09:55:48.000', ended_at: null }, other]);
  const again = await call('tasks/t/runs', { runs: [run] }, 'Tue, 22 Dec 2026 10:05:00 GMT');
  assert.equal(again.runs[0].started_at, first.runs[0].started_at);
  assert.equal((await call('runs/r1/events', { events: [], server_now: 'x' })).server_now, 'x');
  assert.equal(await call('runs/r2/events', {}), 'fallback');
});
