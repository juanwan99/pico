import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import {
  isGreen, isTaskList, pickTargets, rewriteTaskList, shortage,
} from './p-workbench-ledger-status-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-ledger-status-live.mjs', import.meta.url));
const base = 'https://workbench.example';
const now = '2026-12-17T00:00:00.000Z';

// 颜色取自 ConvoLink 徽标实际用的 token，不在测试里另抄一份。
const tokens = readFileSync(
  new URL('../../apps/librechat/client/src/style/pico-tokens.css', import.meta.url), 'utf8');
function token(selector, name) {
  const start = tokens.indexOf('\n' + selector + ' {');
  assert.ok(start >= 0);
  const block = tokens.slice(start, tokens.indexOf('}', start));
  const hex = new RegExp('--' + name + ': #([0-9a-f]{6});', 'i').exec(block)[1];
  return 'rgb(' + hex.match(/../g).map(part => parseInt(part, 16)).join(', ') + ')';
}
const light = name => token('.pico-app', name);
const dark = name => token('html.dark .pico-app', name);

test('help lists the ui-live arguments and the drill-only gate runs before any browser', () => {
  const run = args => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env: {} });
  const help = run(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-ledger-status-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  const gate = run(['--base-url', base, '--edu-login', 'teacher', '--edu-school', 'other']);
  assert.equal(gate.status, 1);
  assert.match(gate.stderr, /演练校/);
});

test('only the unfiltered sidebar task list GET is rewritten', () => {
  assert.ok(isTaskList(base, 'GET', base + '/api/pico/v1/tasks'));
  for (const [method, href] of [
    ['POST', base + '/api/pico/v1/tasks'],
    ['GET', base + '/api/pico/v1/tasks?conversation_id=c1'],
    ['GET', base + '/api/pico/v1/tasks/t1'],
    ['GET', base + '/api/pico/v1/tasks/t1/runs'],
    ['POST', base + '/api/pico/v1/tasks/t1/cancel-active'],
    ['GET', base + '/api/pico/v1/tasksx'],
    ['GET', 'https://other.example/api/pico/v1/tasks'],
  ]) {
    assert.ok(!isTaskList(base, method, href), method + ' ' + href);
  }
});

test('no visible conversation or only one fails with a written reason', () => {
  assert.match(shortage([]), /一条会话都没有/);
  assert.match(shortage(['c1']), /只有 1 条/);
  assert.equal(shortage(['c1', 'c2']), null);
});

test('targets prefer visible conversations with real tasks, in sidebar order', () => {
  const tasks = ['b', 'a', 'hidden'].map(id => ({ id: 't-' + id, conversation_id: id }));
  assert.deepEqual(pickTargets(['x', 'a', 'b'], tasks), { paused: 'a', done: 'b' });
  assert.deepEqual(pickTargets(['x', 'a', 'y'], tasks), { paused: 'a', done: 'x' });
  assert.deepEqual(pickTargets(['x', 'y'], []), { paused: 'x', done: 'y' });
});

test('rewrite touches only the newest task of each target; failed tasks with a code stay as they were', () => {
  const older = {
    id: 'older', title: '旧', conversation_id: 'a', created_at: '2026-12-01T00:00:00Z',
    latest_run: { id: 'r0', status: 'failed', code: 'true_pi.stream_closed', ended_at: '2026-12-01T00:01:00Z' },
  };
  const latest = {
    id: 'latest', title: '新', conversation_id: 'a', workspace_id: 'w', created_at: '2026-12-02T00:00:00Z',
    latest_run: {
      id: 'r1', status: 'running', code: null, cancel_requested: true, model: 'm', started_at: '2026-12-02T00:00:00Z',
    },
  };
  const elsewhere = {
    id: 'elsewhere', title: '别的', conversation_id: 'z',
    latest_run: { id: 'r2', status: 'failed', code: 'wall.stop', error: 'boom', ended_at: '2026-12-03T00:00:00Z' },
  };
  const body = { tasks: [older, latest, elsewhere], next: 'cursor' };
  const original = structuredClone(body);
  const result = rewriteTaskList(body, { paused: 'a', done: 'b' }, now);
  assert.deepEqual(body, original);
  assert.equal(result.next, 'cursor');
  assert.deepEqual(result.tasks[0], older);
  assert.deepEqual(result.tasks[1], {
    ...latest, latest_run: { ...latest.latest_run, status: 'succeeded', code: 'wall.stop', cancel_requested: false },
  });
  assert.deepEqual(result.tasks[2], elsewhere);
  assert.deepEqual(result.tasks[3], {
    id: 'ledger-check-b', title: '左栏徽标检查', conversation_id: 'b', workspace_id: null, created_at: now,
    latest_run: {
      id: 'ledger-check-run-b', status: 'succeeded', code: null, cancel_requested: false, model: null,
      error: null, user_message: null, started_at: now, ended_at: now,
    },
  });
  assert.equal(result.tasks.length, 4);
});

test('a stopped run on the completed target is cleared, otherwise the sidebar would say 已停止', () => {
  const stopped = {
    id: 't', title: 't', conversation_id: 'b', created_at: now,
    latest_run: { id: 'r', status: 'succeeded', code: 'spend.stop', cancel_requested: true },
  };
  const { tasks } = rewriteTaskList({ tasks: [stopped] }, { paused: 'a', done: 'b' }, now);
  assert.deepEqual(tasks[0].latest_run, { id: 'r', status: 'succeeded', code: null, cancel_requested: false });
  assert.equal(tasks[1].conversation_id, 'a');
  assert.equal(tasks[1].latest_run.code, 'wall.stop');
});

test('mint badge colors are green, amber and neutral never are, unknown syntax fails', () => {
  for (const css of [light('pico-mint-dark'), light('pico-mint-wash'), dark('pico-mint-wash')]) {
    assert.ok(isGreen(css), css);
  }
  for (const css of [light('pico-amber'), light('pico-amber-wash'), dark('pico-amber-wash'),
    light('pico-ink-2'), 'rgba(0, 0, 0, 0)']) {
    assert.ok(!isGreen(css), css);
  }
  assert.throws(() => isGreen('oklch(0.6 0.1 160)'), assert.AssertionError);
  assert.throws(() => isGreen(''), assert.AssertionError);
});
