import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { EventEmitter } from 'node:events';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import {
  acquireAccount, checkRoute, cleanReport, deepLinks, deleteCreated, hasRawKey,
  inputBlocked, matchesStyles, runChecks, styles, historyState, isReplyStream, newChatId, trackSubmission,
  checkRemoval, messagesReplaced, streamed, successfulSubmission, uploadName,
} from './p-workbench-ui-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-ui-live.mjs', import.meta.url));
const teacher = 'drill.t701';
const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], {
  encoding: 'utf8', env,
});

test('help and missing password work without a browser or network', () => {
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /--base-url.*--edu-login.*--edu-school.*--out/);
  const args = ['--base-url', 'https://invalid.example', '--edu-login', teacher, '--edu-school'];
  const missing = cli([...args, DRILL_SCHOOL_ID]);
  assert.equal(missing.status, 1);
  assert.match(missing.stderr, /ACCEPT_PASSWORD_DRILL_T701/);
  for (const [login, school] of [[teacher, 'real-school'], ['teacher', DRILL_SCHOOL_ID]]) {
    const result = cli([...args.slice(0, 3), login, '--edu-school', school], {
      EDU_ACCEPT_PASSWORD: 'private-value',
    });
    assert.equal(result.status, 1);
    assert.match(result.stderr, /演练校/);
    assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
  }
});

test('same teacher excluded, other teachers independent, release allows rerun', async () => {
  const first = await acquireAccount('drill.unit', '.');
  try {
    await assert.rejects(acquireAccount('drill.unit', 'scripts'), /并发/);
    (await acquireAccount('drill.other', 'scripts')).close();
  } finally {
    first.close();
  }
  (await acquireAccount('drill.unit', '.')).close();
});

test('routes come from both router files, exclude login, admin and unresolved params', () => {
  const paths = deepLinks().map(link => link.path);
  assert.ok(new Set(paths).size >= 9);
  for (const path of ['/c/new', '/projects', '/search', '/capability', '/workspaces']) {
    assert.ok(paths.includes(path));
  }
  assert.ok(paths.every(path => !/login|admin|:/.test(path)));
  assert.equal(deepLinks('', '').length, 0);
});

test('login redirect, blank content and unexpected home redirect all fail', () => {
  assert.ok(checkRoute('/projects', '/projects', true));
  assert.ok(checkRoute('/more/files', '/c/new', true));
  assert.ok(!checkRoute('/projects', '/login', true));
  assert.ok(!checkRoute('/projects', '/c/new', true));
  assert.ok(!checkRoute('/projects', '/projects', false));
});

test('every computed value must match its override', () => {
  const values = styles.map(rule => rule.value);
  assert.ok(values.length >= 3 && values.length <= 5);
  assert.ok(matchesStyles(values));
  assert.ok(!matchesStyles(values.slice(1)));
  for (const i of values.keys()) assert.ok(!matchesStyles(values.with(i, 'initial')));
});

test('overlong input requires original alert and zero submissions', () => {
  const alert = '输入过长（100001 字，上限 100000 字）。请缩短问题后重试；系统不会静默截断后继续执行。';
  assert.ok(inputBlocked(alert, 0));
  assert.ok(!inputBlocked(alert, 1));
  assert.ok(!inputBlocked('输入过长', 0));
});

test('history must finish loading before a zero count means empty', () => {
  assert.equal(historyState(0, false), 'empty');
  assert.equal(historyState(2, false), 'existing');
  assert.throws(() => historyState(0, true));
});

test('visible raw locale keys including embedded labels fail', () => {
  assert.ok(hasRawKey('项目 com_ui_no_projects'));
  assert.ok(hasRawKey('【com_nav_new_chat】'));
  assert.ok(!hasRawKey('还没有项目'));
});

test('redact nested report strings and never record raw browser errors', async () => {
  const report = await runChecks({
    home() { throw new Error('Bearer private-bearer ?ticket=temp-value'); },
  }, async () => {});
  report.note = ['plain-secret', '?ticket=secret-one&token=secret-two'];
  const clean = JSON.stringify(cleanReport(report, ['plain-secret']));
  assert.doesNotMatch(clean, /private-bearer|temp-value|plain-secret|secret-one|secret-two/);
  assert.match(clean, /REDACTED/);
});

test('failed check and capture do not stop later checks or cleanup', async () => {
  const seen = [];
  const checks = Object.fromEntries(Array.from({ length: 8 }, (_, i) => ['item' + i, () => {
    seen.push(i);
    if (i === 1) throw new Error('failure');
  }]));
  const report = await runChecks(checks, async name => {
    if (name === 'item3.png') throw new Error('disk');
  }, () => seen.push('cleanup'));
  assert.deepEqual(seen, [0, 1, 2, 3, 4, 5, 6, 7, 'cleanup']);
  assert.equal(report.exitCode, 1);
  assert.deepEqual(report.checks.map(row => row.status),
    ['PASS', 'FAIL', 'PASS', 'FAIL', 'PASS', 'PASS', 'PASS', 'PASS']);
  assert.equal(report.checks[1].screenshot, 'item1.png');
  assert.equal(report.checks[3].screenshot, null);
});

test('late console and page errors count against home, cleanup failure fails run', async () => {
  const ok = { home() {}, copy() {} };
  assert.equal((await runChecks(ok, async () => {})).exitCode, 0);
  for (const kind of ['console', 'pageerror']) {
    const errors = [];
    const result = await runChecks(ok, () => errors.push(kind), undefined, errors);
    assert.equal(result.checks[0].status, 'FAIL');
    assert.equal(result.exitCode, 1);
  }
  const result = await runChecks(ok, () => {}, () => { throw new Error('cleanup'); });
  assert.equal(result.exitCode, 1);
});

test('delete only created conversations, try both even when one fails', async () => {
  const deleted = [];
  const request = { async delete(url, { data }) {
    assert.equal(url, 'https://example.invalid/api/convos');
    const id = data.arg.conversationId;
    deleted.push(id);
    return { ok: () => id !== 'bad', json: () => ({ conversationIds: [id] }) };
  } };
  await deleteCreated(request, 'https://example.invalid', 'fake', new Set());
  assert.deepEqual(deleted, []);
  await assert.rejects(deleteCreated(request, 'https://example.invalid', 'fake', new Set(['bad', 'copy'])));
  assert.deepEqual(deleted, ['bad', 'copy']);
});

test('stream belongs to the sent message, never an old chat or a JSON error', () => {
  const stream = '/api/agents/chat/stream/created';
  assert.ok(isReplyStream(stream, 'text/event-stream; charset=utf-8', 'created'));
  assert.ok(!isReplyStream(stream, 'text/event-stream', 'other'));
  assert.ok(!isReplyStream(stream, 'application/json', 'created'));
});

test('never schedule a delete for a continuation of an existing chat', () => {
  assert.equal(newChatId({ conversationId: 'new' }, { conversationId: 'created' }), 'created');
  assert.equal(newChatId({}, { conversationId: 'created' }), 'created');
  assert.throws(() => newChatId({ conversationId: 'history' }, { conversationId: 'history' }));
  assert.throws(() => newChatId({}, {}));
});

test('an accidental oversized send also gets cleaned up without deleting history', async () => {
  const ids = new Set();
  const create = id => ({
    postDataJSON: () => ({ conversationId: id }),
    response: async () => ({ ok: () => true, json: async () => ({ conversationId: 'oversize' }) }),
  });
  await trackSubmission(create(null), ids);
  await assert.rejects(trackSubmission(create('previous'), ids));
  assert.deepEqual([...ids], ['oversize']);
});

test('plain text upload avoids Pico ingest and removal verifies the uploaded ID and success', async () => {
  const source = file => readFileSync(new URL('../../apps/librechat/' + file, import.meta.url), 'utf8');
  const ingest = source('api/server/services/Files/picoOfficeIngest.js').split('const INGEST_EXT = new Set([')[1].split(']);')[0];
  assert.equal(uploadName, 'workbench.log');
  assert.ok(!ingest.includes("'.log'"));
  assert.match(source('packages/data-provider/src/file-config.ts'), /log.*text\/plain/);
  const deletion = (file_id, status) => ({
    request: () => ({ postDataJSON: () => ({ files: [{ file_id }] }) }),
    status: () => status, json: async () => ({ message: 'Files deleted successfully' }),
  });
  await checkRemoval('upload', deletion('upload', 200));
  await assert.rejects(checkRemoval('upload', deletion('other', 200)));
  await assert.rejects(checkRemoval('upload', deletion('upload', 204)));
});

test('retry after disconnect and SERVER_NOT_READY records only our successful creation', async () => {
  const page = new EventEmitter();
  const created = new Set();
  let respond;
  page.waitForResponse = match => new Promise(resolve => {
    respond = res => { if (match(res)) resolve(res); };
  });
  const click = () => {
    for (const [key, status] of [['sent', 0], ['sent', 503], ['other', 200], ['sent', 200]]) {
      const req = {
        url: () => 'https://example.invalid/api/agents/chat/Pico', method: () => 'POST',
        postDataJSON: () => ({ clientRequestId: key }), response: async () => res,
      };
      const res = { request: () => req, ok: () => status === 200, json: async () => ({ conversationId: key }) };
      page.emit('request', req);
      if (status) respond(res);
    }
  };
  assert.equal(await successfulSubmission(page, click, created), 'sent');
  assert.deepEqual([...created], ['sent']);
  assert.equal(page.listenerCount('request'), 0);
});

test('stream requires text delta then final and visible incremental reply while stopping is possible', () => {
  const delta = { event: 'on_message_delta', data: { delta: { content: [{ type: 'text', text: '鼠' }] } } };
  const final = { final: true };
  const answer = '鼠、牛';
  assert.ok(streamed([delta, final], '鼠', answer));
  for (const events of [[delta], [final], [final, delta], [{ event: 'on_message_delta' }, final]]) {
    assert.ok(!streamed(events, '鼠', answer));
  }
  for (const first of ['', answer, '旧消息']) assert.ok(!streamed([delta, final], first, answer));
});

test('new URL with old, mixed or blank messages does not count as a switch', () => {
  const before = ['user', 'answer'];
  for (const ids of [before, [], [''], ['other', 'answer']]) assert.ok(!messagesReplaced(before, ids));
  assert.ok(messagesReplaced(before, ['other']));
});

test('assistant detail and link use the Pico utilities which win by import order', () => {
  assert.ok(deepLinks().some(link => link.path === '/assistants'));
  assert.ok(matchesStyles(['48px', '48px', 'rgb(90, 93, 107)']));
  assert.ok(!matchesStyles(['40px', '40px', 'rgb(26, 27, 34)']));
});

test('chat header runs independently of stream failure and belongs to home', async () => {
  const report = await runChecks({
    home() {}, stream() { throw new Error('stop'); }, chatHeader() {}, sidebar() {},
  }, () => {});
  assert.deepEqual(report.checks.map(row => row.status), ['PASS', 'FAIL', 'PASS']);
  assert.equal(report.checks[0].chatHeader.status, 'PASS');
  const broken = await runChecks({ home() {}, chatHeader() { throw new Error('missing'); } }, () => {});
  assert.equal(broken.checks[0].status, 'FAIL');
});

test('last screenshot can fail copy and exit code', async () => {
  const names = [];
  const report = await runChecks({ copy(row) { row.rawKeyScreens = names; } }, name => names.push(name));
  assert.deepEqual(names, ['copy.png']);
  assert.equal(report.checks[0].status, 'FAIL');
  assert.equal(report.exitCode, 1);
});

test('different teachers cannot overwrite the same output even under a path alias', async () => {
  const first = await acquireAccount('drill.one', '.');
  try {
    await assert.rejects(acquireAccount('drill.two', './scripts/..').then(lock => lock.close()), /目录/);
    (await acquireAccount('drill.two', 'scripts')).close();
  } finally {
    first.close();
  }
});
