import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { barOk, cases, fakeEvents, finishContinue, newerTurn, real, refused, rewriteLedger } from './p-workbench-continue-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-continue-live.mjs', import.meta.url));
const source = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
const client = file => source('apps/librechat/client/src/' + file);

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-continue-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  const args = login => ['--base-url', 'https://invalid.example', '--edu-login', login, '--edu-school', DRILL_SCHOOL_ID];
  for (const [login, env, error] of [['drill.t701', {}, /ACCEPT_PASSWORD_DRILL_T701/],
    ['teacher', { EDU_ACCEPT_PASSWORD: 'private-value' }, /演练校/]]) {
    const result = cli(args(login), env);
    assert.equal(result.status, 1);
    assert.match(result.stderr, error);
    assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
  }
});

test('labels, buttons, codes and the send refusal window match the product source', () => {
  const bar = client('components/Chat/TaskRunBar.tsx');
  for (const text of ['继续生成', "'重新运行'", "'再跑一次'", "'停止任务'", "'已停止'", 'bg-[#fdeeee]']) {
    assert.ok(bar.includes(text), text);
  }
  assert.ok(client('components/Chat/PicoChatChrome.tsx').includes('没送出去，再点一次'));
  assert.ok(client('hooks/Chat/useChatFunctions.ts').includes('STALE_SEND_REVALIDATION_MS = 5_000'));
  const ledger = client('hooks/Pico/usePicoTaskLedger.ts');
  assert.ok(ledger.includes('`先停在这里 · ${PAUSE_REASON_BY_CODE[pauseCode]}`'));
  for (const name of ['wall', 'spend', 'truncated']) {
    const { payload: { code }, label } = cases[name];
    assert.ok(ledger.includes(`'${code}': '${label.slice('先停在这里 · '.length)}'`), name);
  }
  assert.ok(client('components/Chat/__tests__/TaskRunBar.test.tsx').includes(`"${cases.final.label}"`));
  const codes = source('services/orchestrator/pico_orchestrator/user_errors.py');
  const leak = client('utils/picoTeacherText.ts').match(/LEAK_RE = new RegExp\(\s*\[([\s\S]*?)\]\.join/)[1];
  const leaks = new RegExp([...leak.matchAll(/'(.+?)',/g)].map(m => m[1].replaceAll('\\\\', '\\')).join('|'), 'i');
  for (const [name, flag] of [['retryable', 'True'], ['final', 'False'], ['unmarked', 'True']]) {
    const { code, user_message: text } = cases[name].payload;
    assert.match(codes, new RegExp(`"${code}": FailCode\\(OWNER_\\w+, ${flag}\\b`), name);
    assert.ok(codes.includes(text) && !leaks.test(text), name);
  }
});

const blue = 'rgb(59, 111, 217)';
const clear = 'rgba(0, 0, 0, 0)';
const seen = ({ label, buttons, red }) => ({
  text: '档位 Pico\n' + label, buttons, colors: buttons.map((_, i) => i ? clear : blue), pill: red ? 'rgb(253, 238, 238)' : clear,
});

test('each bar state passes only with its own label, buttons, primary button and pill', () => {
  for (const [name, item] of Object.entries({ ...cases, ...real })) {
    assert.ok(barOk(item, seen(item)), name);
    const continued = item.buttons[0] === '继续生成';
    const bad = [{ text: '档位 Pico' }, { buttons: continued ? item.buttons.slice(1) : ['继续生成', ...item.buttons] }];
    if (continued) bad.push({ buttons: [...item.buttons].reverse() }, { colors: [clear, clear] }, { colors: [blue, blue] });
    if (item.red) bad.push({ pill: clear });
    if (item.label.startsWith('先停在这里')) bad.push({ text: '已完成 3s\n' + item.label });
    for (const patch of bad) assert.equal(barOk(item, { ...seen(item), ...patch }), false, name + JSON.stringify(patch));
  }
  assert.equal(barOk(cases.spend, seen(cases.wall)), false);
});

test('only the last run.status of the requested run is rewritten', () => {
  const events = [
    { run_id: 'r1', seq: 1, type: 'run.status', payload: { status: 'running' } },
    { run_id: 'r1', seq: 2, type: 'message.final', payload: { text: '好' } },
    { run_id: 'r1', seq: 3, type: 'run.status', payload: { status: 'succeeded' } },
  ];
  const faked = fakeEvents(events, 'r1', cases.wall.payload);
  assert.deepEqual(faked.map(event => event.payload), [events[0].payload, events[1].payload, cases.wall.payload]);
  assert.deepEqual(fakeEvents(events, 'r2', cases.wall.payload), events);
});

const messages = [
  { messageId: 'u1', parentMessageId: null, isCreatedByUser: true, text: '问' },
  { messageId: 'a1', parentMessageId: 'u1', isCreatedByUser: false, text: '答' },
];

test('a newer turn follows the reply, so the reply is no longer the tail', () => {
  assert.equal(cases.older.newer, true);
  const turn = newerTurn(messages, ['u2', 'a2']);
  assert.deepEqual(turn.slice(0, 2), messages);
  assert.deepEqual(turn.slice(2).map(m => [m.messageId, m.parentMessageId, m.isCreatedByUser]),
    [['u2', 'a1', true], ['a2', 'u2', false]]);
});

test('a newer paused run leaves the old reply last and catches a message-only continue button', async () => {
  const item = cases.olderRun;
  assert.ok(item, 'missing separate olderRun check');
  assert.ok(!item.newer, 'must not append a chat turn');
  const state = { item };
  const old = { id: 'r1', task_id: 't1', request_message_id: 'u1', status: 'succeeded',
    created_at: '2026-12-01T09:00:00', ended_at: '2026-12-01T09:01:00' };
  const read = (path, body) => rewriteLedger({
    request: () => ({ method: () => 'GET', url: () => 'https://invalid.example/api/pico/v1/' + path }),
    fetch: async () => ({ json: async () => body }),
    fulfill: ({ json }) => json,
    fallback: () => 'passthrough',
  }, state);
  const poll = () => read('tasks/t1/runs', { runs: [old] });
  const { runs } = await poll();
  assert.deepEqual((await poll()).runs, runs);
  const [latest, previous] = runs;
  assert.deepEqual(runs.slice(1), [old]);
  assert.equal(latest.task_id, old.task_id);
  assert.notEqual(latest.id, previous.id);
  assert.ok(latest.created_at > previous.ended_at);
  assert.equal(latest.status, 'succeeded');
  assert.deepEqual(await read('usage/points?run_id=' + latest.id), {
    phase: 'settled', points: '0.000', wallet: false, run_id: latest.id,
  });
  assert.equal(await read('usage/points?run_id=' + previous.id), 'passthrough');
  const { events } = await read('runs/' + latest.id + '/events');
  assert.equal(events.at(-1).run_id, latest.id);
  assert.equal(events.at(-1).type, 'run.status');
  assert.deepEqual(events.at(-1).payload, cases.spend.payload);
  const prior = await read('runs/r1/events', { events: [{ run_id: 'r1', type: 'run.status' }] });
  assert.deepEqual(prior.events[0].payload, cases.wall.payload);

  const tail = messages.at(-1);
  assert.equal(state.oldRequest, tail.parentMessageId);
  assert.deepEqual(runs.filter(run => run.request_message_id === tail.parentMessageId), [previous]);
  const messageOnly = seen(!tail.isCreatedByUser ? cases.spend : item);
  assert.ok(barOk(cases.spend, messageOnly));
  assert.equal(barOk(item, messageOnly), false);
  assert.ok(barOk(item, { ...seen(cases.spend), buttons: ['重新运行'] }));
  assert.equal(barOk(item, seen(cases.older)), false);
});

test('a refused send shows the hint, keeps the button and saves nothing', () => {
  const ok = { error: '没送出去，再点一次', enabled: true, posts: 0 };
  const saved = [{ isCreatedByUser: true, text: '问' }, { isCreatedByUser: false, text: '答' }];
  assert.ok(refused(ok, saved));
  for (const [patch, messages] of [[{ error: '这次回复没能开始。请再发一次；若持续，请刷新页面。' }, saved],
    [{ enabled: false }, saved], [{ posts: 1 }, saved], [{}, [...saved, { isCreatedByUser: true, text: '继续' }]]]) {
    assert.equal(refused({ ...ok, ...patch }, messages), false, JSON.stringify(patch));
  }
});

test('live cleanup unroutes all handlers after deleting even when cleanup fails', async () => {
  const calls = [];
  const page = { unrouteAll: async options => calls.push(options) };
  await finishContinue(page, async () => calls.push('cleanup'));
  assert.deepEqual(calls, ['cleanup', { behavior: 'ignoreErrors' }]);
  calls.length = 0;
  await assert.rejects(finishContinue(page, async () => {
    calls.push('cleanup');
    throw new Error('cleanup failed');
  }), /cleanup failed/);
  assert.deepEqual(calls, ['cleanup', { behavior: 'ignoreErrors' }]);
});
