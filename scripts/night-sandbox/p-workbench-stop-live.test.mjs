import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import {
  cleanStop, connectionCopy, devNote, errorFree, errorStream, faults, injectedDiagnostic, quotedButtons,
  reloadAndWaitResponse, sameTurn, savedStop, startFailureCopy, startReply,
} from './p-workbench-stop-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-stop-live.mjs', import.meta.url));
const source = file => readFileSync(new URL('../../apps/librechat/' + file, import.meta.url), 'utf8');
const pinned = ['client/src/utils/__tests__/picoChatError.spec.ts',
  'client/src/components/Messages/Content/__tests__/Error.pico.spec.tsx',
  'client/src/utils/__tests__/picoSse.test.ts'].map(source).join('\n');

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

test('every upstream frame and bubble copy is pinned verbatim by the component tests', () => {
  const texts = Object.values(faults).flatMap(({ frame, copy }) => (frame ? [frame, copy] : [copy]));
  for (const text of texts.filter(text => text !== connectionCopy)) {
    assert.ok(pinned.includes(`'${text}'`), text);
    assert.ok(!pinned.includes(`'${text.slice(0, -1)}'`));
  }
  assert.equal(faults.offlineStart.copy, startFailureCopy);
  assert.match(connectionCopy, /^[\u4e00-\u9fff]/);
  assert.notEqual(connectionCopy, JSON.parse(source('client/src/locales/en/translation.json')).com_ui_error_connection);
  assert.ok(source('client/src/components/Chat/Messages/Content/MessageContent.tsx')
    .includes("{localize('com_ui_error_connection')}"));
});

test('selectors, labels and the backend error frame match the source', () => {
  const bar = source('client/src/components/Chat/TaskRunBar.tsx');
  for (const text of ['task-waiting-ask', 'task-stop-button', "'停止任务'", "'已停止'"]) assert.ok(bar.includes(text));
  assert.ok(source('client/src/components/Chat/Input/ComposerPlusMenu.tsx').includes('data-testid="composer-plan-toggle"'));
  assert.ok(source('api/server/routes/agents/index.js').includes("writeEvent({ error }, { eventName: 'error' })"));
  assert.equal(errorStream('terminated'), 'event: error\ndata: {"error":"terminated"}\n\n');
  assert.notEqual(errorStream('terminated'), 'data: {"error":"terminated"}\n\n');
});

test('a saved or final reply with an error flag or error part is not error free', () => {
  for (const [message, expected] of [[{ content: [{ type: 'text', text: '好' }] }, true], [{ error: true }, false],
    [{ content: [{ type: 'error', error: 'terminated' }] }, false], [undefined, false], [null, false]]) {
    assert.equal(errorFree(message), expected);
  }
});

test('a clean stop needs an error-free final and no error event', () => {
  const delta = { event: 'on_message_delta' };
  const final = { final: true, responseMessage: { content: [{ type: 'text', text: '计划' }] } };
  const broken = { final: true, responseMessage: { content: [{ type: 'error', error: 'terminated' }] } };
  for (const [events, expected] of [[[delta, final], true], [[delta], false], [[broken], false],
    [[{ error: 'terminated' }, final], false], [[{ final: true, responseMessage: null }], false]]) {
    assert.equal(cleanStop(events), expected);
  }
});

test('a reload must read back the stopped reply, error free', () => {
  const ask = { isCreatedByUser: true, content: [{ type: 'text', text: '春游通知' }] };
  const reply = { isCreatedByUser: false, content: [{ type: 'text', text: '计划' }] };
  for (const [messages, expected] of [[[ask, reply], true], [[ask], false], [[], false],
    [[ask, { ...reply, error: true }], false]]) {
    assert.equal(savedStop(messages), expected);
  }
});

test('developer notes are caught, teacher copy is not', () => {
  assert.ok(devNote('服务维护或重启导致本次任务中断。侧栏失败说明与主区应一致。'));
  assert.ok(devNote('刷新后侧栏与主区状态应一致'));
  for (const { copy } of Object.values(faults)) assert.ok(!devNote(copy));
});

test('buttons named in a bubble are extracted for the page check', () => {
  assert.deepEqual(quotedButtons('必要时点「重新运行」或「重试」'), ['重新运行', '重试']);
  assert.deepEqual(quotedButtons(faults.network.copy), []);
  assert.deepEqual(quotedButtons(faults.interrupt.copy), []);
});

test('a faked turn only answers a follow-up in the tracked conversation', () => {
  for (const [body, id, expected] of [[{ conversationId: 'created' }, 'created', true],
    [{ conversationId: 'new' }, 'created', false], [{ conversationId: 'history' }, 'created', false],
    [{}, 'created', false], [null, 'created', false], [{ conversationId: undefined }, undefined, false]]) {
    assert.equal(sameTurn(body, id), expected);
  }
});

test('browser faults are real: the stream drops with no body, the start goes offline or answers an empty 403', () => {
  const ok = { fulfill: { json: { streamId: 'c1', conversationId: 'c1' } } };
  for (const [fault, start, drop] of [[faults.drop, ok, 'connectionclosed'], [faults.interrupt, ok, undefined],
    [faults.offlineStart, { abort: 'internetdisconnected' }, undefined], [{ start: 'failed' }, { abort: 'failed' }, undefined],
    [faults.forbiddenStart, { fulfill: { status: 403, body: '' } }, undefined],
    [{ start: 500 }, { fulfill: { status: 500, body: '' } }, undefined]]) {
    assert.deepEqual(startReply(fault, 'c1'), start);
    assert.equal(fault.stream, drop);
  }
});

test('only the injected URL and failure kind is discounted, once each; app errors stay', () => {
  const url = 'https://x/api/agents/chat/stream/c1?resume=true';
  const closed = { text: 'Failed to load resource: net::ERR_CONNECTION_CLOSED', url };
  const injected = [[url, faults.drop.logged]];
  for (const [message, expected] of [[{ ...closed, url: 'https://x/other' }, false],
    [{ text: 'TypeError: boom', url }, false], [{ text: 'stream died net::ERR_CONNECTION_CLOSED', url }, false],
    [{ text: 'Failed to load resource: net::ERR_INTERNET_DISCONNECTED', url }, false], [closed, true], [closed, false]]) {
    assert.equal(injectedDiagnostic(injected, message), expected);
  }
  assert.ok(injectedDiagnostic([['https://x/c', faults.forbiddenStart.logged]],
    { text: 'Failed to load resource: the server responded with a status of 403 (Forbidden)', url: 'https://x/c' }));
});

test('reloadAndWaitResponse ignores stale pre-reload responses and captures only post-navigation requests', async () => {
  const page = new EventEmitter();
  const mainFrame = { name: 'main' };
  const subFrame = { name: 'sub' };
  page.mainFrame = () => mainFrame;
  page.waitForResponse = (predicate) => new Promise((resolve) => {
    const onResp = (res) => {
      if (predicate(res)) {
        page.off('response', onResp);
        resolve(res);
      }
    };
    page.on('response', onResp);
  });

  const staleReq = { url: () => 'https://pico.test/api/messages/c1' };
  const spaReq = { url: () => 'https://pico.test/api/messages/c1' };
  const freshReq = { url: () => 'https://pico.test/api/messages/c1' };
  const docNavReq = { isNavigationRequest: () => true, frame: () => mainFrame, url: () => 'https://pico.test/c/c1' };
  const staleRes = {
    url: () => 'https://pico.test/api/messages/c1',
    request: () => staleReq,
    ok: () => true,
    json: async () => { throw new Error('Protocol error: No resource with given identifier found'); },
  };
  const spaRes = {
    url: () => 'https://pico.test/api/messages/c1',
    request: () => spaReq,
    ok: () => true,
    json: async () => [{ isCreatedByUser: false, stale: true }],
  };
  const freshRes = {
    url: () => 'https://pico.test/api/messages/c1',
    request: () => freshReq,
    ok: () => true,
    json: async () => [{ isCreatedByUser: false }],
  };

  // Pre-reload in-flight request started before reload() is called.
  page.emit('request', staleReq);
  page.reload = async () => {
    // Subframe navigation and SPA pushState must not unlock matching before the document reloads.
    page.emit('framenavigated', subFrame);
    page.emit('framenavigated', mainFrame);
    page.emit('request', spaReq);
    page.emit('response', spaRes);
    // Stale response arrives mid-reload (or even after main-frame commit) and must be ignored.
    page.emit('response', staleRes);
    page.emit('response', { request: () => docNavReq, status: () => 304 });
    page.emit('framenavigated', mainFrame);
    page.emit('response', staleRes);
    // New document issues its own /api/messages/c1 after cross-document reload commits.
    page.emit('request', freshReq);
    page.emit('response', freshRes);
  };

  const got = await reloadAndWaitResponse(page, res => res.url() === 'https://pico.test/api/messages/c1');
  assert.equal(got, freshRes);
  assert.equal(page.listenerCount('response'), 0);
  assert.equal(page.listenerCount('framenavigated'), 0);
  assert.equal(page.listenerCount('request'), 0);
});
