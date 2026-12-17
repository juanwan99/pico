import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import {
  cleanStop, devNote, errorFree, errorStream, failures, quotedButtons, sameTurn,
} from './p-workbench-stop-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-stop-live.mjs', import.meta.url));
const source = file => readFileSync(new URL('../../apps/librechat/' + file, import.meta.url), 'utf8');
const pinned = ['client/src/utils/__tests__/picoChatError.spec.ts',
  'client/src/components/Messages/Content/__tests__/Error.pico.spec.tsx'].map(source).join('\n');

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-stop-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  const args = login => ['--base-url', 'https://invalid.example', '--edu-login', login, '--edu-school', DRILL_SCHOOL_ID];
  for (const [login, env, error] of [['drill.t701', {}, /ACCEPT_PASSWORD_DRILL_T701/],
    ['teacher', { EDU_ACCEPT_PASSWORD: 'private-value' }, /演练校/]]) {
    const result = cli(args(login), env);
    assert.equal(result.status, 1);
    assert.match(result.stderr, error);
    assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
  }
});

test('every raw error and bubble copy is pinned verbatim by the component tests', () => {
  for (const [raw, copy] of Object.values(failures)) {
    assert.ok(pinned.includes(`'${raw}'`) && pinned.includes(`'${copy}'`));
    assert.ok(!pinned.includes(`'${copy.slice(0, -1)}'`));
  }
});

test('selectors and labels match the components and the server error frame', () => {
  const bar = source('client/src/components/Chat/TaskRunBar.tsx');
  for (const text of ['task-waiting-ask', 'task-stop-button', "'停止任务'", "'已停止'"]) assert.ok(bar.includes(text));
  assert.ok(source('client/src/components/Chat/Input/ComposerPlusMenu.tsx').includes('data-testid="composer-plan-toggle"'));
  assert.ok(source('api/server/routes/agents/index.js').includes("writeEvent({ error }, { eventName: 'error' })"));
  assert.equal(errorStream('terminated'), 'event: error\ndata: {"error":"terminated"}\n\n');
});

test('a saved or final reply with an error flag or error part is not error free', () => {
  for (const [message, expected] of [[{ content: [{ type: 'text', text: '好' }] }, true], [{ error: true }, false],
    [{ content: [{ type: 'error', error: 'terminated' }] }, false]]) {
    assert.equal(errorFree(message), expected);
  }
});

test('a clean stop needs an error-free final and no error event', () => {
  const delta = { event: 'on_message_delta' };
  const final = { final: true, responseMessage: { content: [{ type: 'text', text: '计划' }] } };
  const broken = { final: true, responseMessage: { content: [{ type: 'error', error: 'terminated' }] } };
  for (const [events, expected] of [[[delta, final], true], [[delta], false], [[broken], false],
    [[{ error: 'terminated' }, final], false]]) {
    assert.equal(cleanStop(events), expected);
  }
});

test('developer notes are caught, teacher copy is not', () => {
  assert.ok(devNote('服务维护或重启导致本次任务中断。侧栏失败说明与主区应一致。'));
  assert.ok(devNote('刷新后侧栏与主区状态应一致'));
  for (const [, copy] of Object.values(failures)) assert.ok(!devNote(copy));
});

test('buttons named in a bubble are extracted for the page check', () => {
  assert.deepEqual(quotedButtons(failures.network[1]), ['重新运行']);
  assert.deepEqual(quotedButtons(failures.interrupt[1]), []);
});

test('a faked turn only answers a follow-up in the tracked conversation', () => {
  for (const [body, id, expected] of [[{ conversationId: 'created' }, 'created', true],
    [{ conversationId: 'new' }, 'created', false], [{ conversationId: 'history' }, 'created', false],
    [{}, 'created', false], [null, 'created', false], [{ conversationId: undefined }, undefined, false]]) {
    assert.equal(sameTurn(body, id), expected);
  }
});
