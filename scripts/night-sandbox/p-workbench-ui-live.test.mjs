import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { EventEmitter } from 'node:events';
import { createRequire } from 'node:module';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { loadPlaywright } from './lib.mjs';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import {
  acquireAccount, checkRoute, cleanReport, connectorList, deepLinks, deleteCreated, hasRawKey, landmarks,
  missingLandmarks, noConnector, resolveLink,
  inputBlocked, matchesStyles, runChecks, styles, historyState, isReplyStream, newChatId, trackSubmission,
  checkRemoval, messagesReplaced, streamed, successfulSubmission, uploadName,
  checkStyles, openChat, openOther, prepareCleanup, projects, waitForRoute, watchHistory, watchPopups,
  watchReply, watchStatuses, syncLifecycle,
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

const client = file => readFileSync(new URL('../../apps/librechat/client/src/' + file, import.meta.url), 'utf8');

test('every lazy route in picoRoutes.tsx has its own landmark and deep link', () => {
  const pico = client('routes/picoRoutes.tsx');
  const routes = Array.from(pico.matchAll(/\{\s*path:\s*'([^']+)',\s*lazy:\s*(\w+),?\s*\}/g));
  // A route the pattern cannot read would otherwise drop out unnoticed.
  assert.ok(routes.length > 0);
  assert.equal(routes.length, pico.match(/\blazy:/g).length);
  const links = deepLinks();
  for (const [, route, loader] of routes) {
    assert.ok(landmarks[loader], loader);
    assert.ok(links.some(link => link.path === '/' + route && link.loader === loader), route);
  }
  assert.deepEqual(missingLandmarks(), []);
  const index = client('routes/index.tsx');
  const added = pico.replace('\n];', "\n  { path: 'new-page', lazy: loadNewPage },\n];");
  assert.deepEqual(missingLandmarks(index, added), ['loadNewPage']);
  assert.ok(!deepLinks(index, added).some(link => link.path === '/new-page'));
  // Unmounted workbench routes cannot be covered at all.
  const unmounted = missingLandmarks(index.replace('...picoWorkbenchRoutes,', ''), pico);
  assert.deepEqual(unmounted, routes.map(([, , loader]) => loader));
});

test('upstream links stay page specific and only the connector id is left to fill', () => {
  const paths = deepLinks().map(link => link.path);
  for (const path of ['/c/new', '/search', '/projects']) assert.ok(paths.includes(path));
  // SkillsView landmark is for /skills/manage only, never upstream create or detail routes.
  assert.deepEqual(paths.filter(path => path.startsWith('/skills')), ['/skills/manage']);
  assert.deepEqual(paths.filter(path => path.includes(':')), ['/capability/connectors/:connectorId']);
  assert.ok(paths.includes('/admin/gateway') && !paths.some(path => path.includes('login')));
  assert.equal(deepLinks('', '').length, 0);
  assert.deepEqual(missingLandmarks('', ''), []);
});

test('landmarks match what a teacher sees on skills, connector and gateway pages', () => {
  const zh = JSON.parse(client('locales/pico/zh-Hans.upstream-backfill.json'));
  assert.equal(zh.com_ui_skill_no_selection, '选择一个技能');
  assert.match(client('components/Skills/layouts/SkillsView.tsx'),
    /if \(!skillId\) \{[^}]*title=\{localize\('com_ui_skill_no_selection'\)\}/);
  assert.match(client('components/Workbench/GatewayAdminPage.tsx'), new RegExp('if \\(!isAdmin\\) \\{\\s*return \\(\\s*' +
    '<WorkbenchShell title="网关管理"[^>]*>\\s*<p[^>]*>这页只给所有者，老师账号看不见内容。</p>'));
  // The detail page must know the first listed connector, or it titles itself 不在目录里.
  const [first] = connectorList();
  const detail = client('components/Workbench/ConnectorDetailPage.tsx');
  assert.match(detail, /<WorkbenchShell title=\{item\.name\} subtitle="连接器"/);
  const catalog = detail.split('const CATALOG')[1].split('\n};')[0];
  assert.match(catalog, new RegExp("'?" + first.id + "'?: \\{\\s*name: '" + first.name + "'"));
});

test('connector detail uses the first listed id and fails without any connector', async () => {
  const template = deepLinks().find(link => link.loader === 'loadConnectorDetail');
  assert.equal(template.path, '/capability/connectors/:connectorId');
  assert.ok(connectorList().length > 0);
  assert.deepEqual(connectorList('const CONNECTORS = [\n  { id: \'a\', name: \'甲\' },\n];'), [{ id: 'a', name: '甲' }]);
  const link = resolveLink(template, [{ id: 'a b', name: '甲"' }, { id: 'c', name: '乙' }]);
  assert.equal(link.path, '/capability/connectors/a%20b');
  assert.deepEqual(link.selector, [
    '[data-testid="workbench-shell"] header h1:text-is("甲\\"")',
    '[data-testid="workbench-shell"] header p:text-is("连接器")',
  ]);
  const other = deepLinks().find(item => item.path === '/assistants');
  assert.equal(resolveLink(other, []), other);
  for (const source of ['', 'const CONNECTORS = [\n];']) {
    const row = {};
    assert.throws(() => resolveLink(template, connectorList(source), row),
      { name: 'AssertionError', message: noConnector });
    assert.equal(row.reason, '演练校没有连接器，无法覆盖详情页');
  }
  // The route row fails with the reason; it is never skipped.
  const report = await runChecks({ route: row => resolveLink(template, [], row) }, () => {});
  assert.equal(report.checks[0].status, 'FAIL');
  assert.equal(report.checks[0].reason, noConnector);
  assert.equal(report.exitCode, 1);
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

test('unassigned history and the loaded virtual list must agree on emptiness', () => {
  const history = Array.from({ length: 25 }, (_, conversationId) => ({ conversationId }));
  assert.equal(historyState(0, false, []), 'empty');
  assert.equal(historyState(12, false, history), 'existing');
  assert.throws(() => historyState(0, true, []));
  assert.throws(() => historyState(0, false, history), assert.AssertionError);
  assert.throws(() => historyState(1, false, []), assert.AssertionError);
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
  const request = { get: () => json({ active: false }), async delete(url, { data }) {
    assert.equal(url, 'https://example.invalid/api/convos');
    const id = data.arg.conversationId;
    deleted.push(id);
    return { ok: () => id !== 'bad', json: () => ({ conversationIds: [id] }) };
  } };
  await deleteCreated(request, 'https://example.invalid', {}, new Set());
  assert.deepEqual(deleted, []);
  await assert.rejects(deleteCreated(request, 'https://example.invalid', {}, new Set(['bad', 'copy'])));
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

test('one frame can contain the entire reply, but text, final and stop are all required', () => {
  const delta = text => ({ event: 'on_message_delta', data: { delta: { content: [{ type: 'text', text }] } } });
  const final = { final: true };
  const answer = '鼠、牛';
  const events = [delta('鼠'), delta('、牛'), final];
  assert.ok(streamed(events, true, answer));
  for (const bad of [[delta('鼠')], [final], [final, delta('鼠')], [delta(''), final]]) {
    assert.ok(!streamed(bad, true, answer));
  }
  assert.ok(!streamed(events, false, answer));
  assert.ok(!streamed(events, true, ''));
});

test('new URL with old, mixed or blank messages does not count as a switch', () => {
  const before = ['user', 'answer'];
  for (const ids of [before, [], [''], ['other', 'answer']]) assert.ok(!messagesReplaced(before, ids));
  assert.ok(messagesReplaced(before, ['other']));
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

const json = body => ({ ok: () => true, json: async () => body });
const base = 'https://example.invalid';

test('timeout stops only this task and waits for the final save before deletion', async () => {
  const calls = [];
  const active = [true, true, false];
  const request = {
    get(url) {
      if (url === base + '/api/agents/chat/status/created') {
        calls.push('status');
        return json({ active: active.shift() });
      }
      assert.equal(url, base + '/api/pico/v1/tasks?conversation_id=created');
      return json({ tasks: [{ id: 'job', conversation_id: 'created' }] });
    },
    post(url) {
      assert.equal(url, base + '/api/pico/v1/tasks/job/cancel-active');
      calls.push('stop');
      return json({ cancelled: 1 });
    },
    delete() {
      calls.push('delete');
      return json({ conversationIds: ['created'] });
    },
  };
  await deleteCreated(request, base, {}, new Set(['created']));
  assert.deepEqual(calls, ['status', 'stop', 'status', 'status', 'delete']);
  calls.length = 0;
  request.get = () => ({ ok: () => false });
  await assert.rejects(deleteCreated(request, base, {}, new Set(['created'])));
  assert.deepEqual(calls, []);
});

let browser;
test.after(async () => (await browser)?.close());

async function localPage(t, body, path = '/c/old') {
  browser ??= loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html; charset=utf-8', body }));
  await page.goto(base + path);
  return page;
}

for (const [fault, failedStep, lateRum = []] of [
  ['late RUM on offline and 500', undefined, ['/api/config', '/api/user']],
  ['late RUM on 500', undefined, [null, '/api/user']],
  ['none'], ['earlier console'], ['no abort', 'pagehide'], ['counts abort', 'pagehide'], ['logs abort', 'pagehide'],
  ['misses offline', 'offline'], ['misses 500', '500'], ['double count', 'offline'],
  ['drops partial', 'partial'], ['refreshes zero', 'empty'], ['stale success', 'success'],
]) {
  test('#1819 checks cancellation, diagnostics and visible history, ' + fault, async t => {
    const page = await localPage(t, `<div data-testid="sidebar-task-history" id="list"></div>
      <script>
      if (location.pathname === '/c/new') {
        window.fault = ${JSON.stringify(fault)};
        const post = signal => fetch('/api/pico/task-conversations/sync', { method: 'POST', signal });
        window.__lcRumPush = window.latestPush = () => {};
        window.forwarded = [];
        // Simulate useRum reassigning the emitter after the list renders, during focus syncs.
        const pending = ${JSON.stringify(lateRum)};
        addEventListener('focus', async () => {
          const call = new AbortController();
          const leave = () => call.abort();
          if (window.fault !== 'no abort') addEventListener('pagehide', leave);
          let created = 0, stale = false;
          try {
            const request = post(call.signal);
            const source = pending.shift();
            if (source) {
              window.__lcRumPush = window.latestPush = (type, attrs) =>
                window.forwarded.push([source, type, attrs]);
              window.__lcRumPush('spa-route-change', { toPath: '/c/new' });
            }
            const r = await request;
            const data = await r.json();
            created = data.created;
            if (!r.ok) throw new Error(data.message);
            stale = window.fault === 'stale success';
            if (window.fault === 'refreshes zero' && !created) created = 1;
          } catch (error) {
            const count = () => window.__lcRumPush('pico-task-conversation-sync-error');
            if (call.signal.aborted) {
              if (window.fault === 'counts abort') count();
              if (window.fault === 'logs abort') console.error('Pico task conversation sync failed', error);
              return;
            }
            const offline = error instanceof TypeError;
            console.error('Pico task conversation sync failed', error);
            if (window.fault !== (offline ? 'misses offline' : 'misses 500')) count();
            if (window.fault === 'double count') count();
            if (window.fault === 'drops partial') created = 0;
          } finally {
            removeEventListener('pagehide', leave);
          }
          if (created) await refresh(stale);
        });
        async function refresh(stale) {
          const r = await fetch('/api/convos?projectId=unassigned');
          const { conversations } = await r.json();
          if (stale) return;
          list.innerHTML = conversations.map(c => '<div data-testid="convo-item">' + c.title + '</div>').join('');
        }
        post();
        refresh();
      }
      </script>`);
    page.setDefaultTimeout(2000);
    const earlier = fault === 'earlier console';
    const errors = earlier ? ['console'] : [];
    page.on('console', msg => { if (msg.type() === 'error') errors.push('console'); });
    page.on('pageerror', () => errors.push('pageerror'));
    const report = await runChecks({
      home() {}, routes: row => syncLifecycle(page, base, errors, row),
    }, () => {}, undefined, errors);
    assert.equal(report.exitCode, failedStep || earlier ? 1 : 0, JSON.stringify(report.checks));
    assert.equal(report.checks[1].status, failedStep ? 'FAIL' : 'PASS');
    assert.equal(report.checks[1].step, failedStep);
    if (earlier) assert.deepEqual(report.checks[0].errors, ['console']);
    assert.ok(await page.evaluate(() => window.__lcRumPush === window.latestPush));
    assert.deepEqual(await page.evaluate(() => window.forwarded),
      lateRum.filter(Boolean).map(source => [source, 'spa-route-change', { toPath: '/c/new' }]));
    for (const request of [['/api/pico/task-conversations/sync', 'POST'], ['/api/convos?projectId=unassigned', 'GET']]) {
      const type = await page.evaluate(async ([path, method]) =>
        (await fetch(path, { method })).headers.get('content-type'), request);
      assert.match(type, /^text\/html/);
    }
  });
}

test('only a successful initial unassigned GET can confirm empty history', async t => {
  const page = await localPage(t, '<main></main>', '/c/new');
  let result;
  await page.route('**/api/convos?*', route => route.fulfill(
    route.request().url().endsWith('?projectId=unassigned') ? result : { json: { conversations: [] } }));
  for (result of [{ json: { conversations: [] } }, { status: 500, json: { conversations: [] } },
    { json: { conversations: [{ conversationId: 'old' }] } }]) {
    const readHistory = watchHistory(page, base);
    await page.evaluate(async () => {
      await fetch('/api/convos?projectId=other');
      await fetch('/api/convos?projectId=unassigned');
      await fetch('/api/convos?projectId=unassigned&cursor=next');
    });
    const check = async () => historyState(0, false, await readHistory());
    if (result.status || result.json.conversations.length) {
      await assert.rejects(check(), assert.AssertionError);
    } else {
      assert.equal(await check(), 'empty');
    }
  }
});

for (const state of ['preserved', 'lost on render', 'missing from response']) {
  test('switch back after warm cache and target GET: ' + state, async t => {
    const page = await localPage(t, '<div class="message-render" id="old"></div>');
    const original = { ids: ['u', 'a'], answers: ['好'] };
    const messages = [{ messageId: 'u' }, { messageId: 'a', text: '好' }];
    if (state === 'missing from response') messages.pop();
    await page.route('**/api/messages/*', route => route.fulfill({
      json: route.request().url().endsWith('/created') ? messages : [],
    }));
    const click = () => page.evaluate(state => {
      history.pushState({}, '', '/c/created');
      document.body.innerHTML = '<div class="message-render user-turn" id="u">请按顺序写出十二生肖，用顿号分隔，只写名称。</div>' +
        '<div class="message-render agent-turn" id="a"><div class="message-content">好</div></div>';
      fetch('/api/messages/old').then(() => fetch('/api/messages/created')).then(r => r.json()).then(() => {
        if (state === 'lost on render') {
          requestAnimationFrame(() => document.querySelector('.message-content').textContent = '');
        }
      });
    }, state);
    const switched = openChat(page, base, 'created', click, { original });
    if (state === 'preserved') await switched;
    else await assert.rejects(switched, assert.AssertionError);
  });
}

test('files rail can render before navigation commits', async () => {
  let url = base + '/more/files';
  const rail = { or: () => rail, first: () => rail, waitFor() {}, isVisible: () => true };
  const page = {
    locator: () => rail, getByTestId: () => rail, url: () => url,
    async waitForURL(target) { url = target; },
  };
  await waitForRoute(page, base, deepLinks().find(item => item.path === '/more/files'));
  assert.equal(url, base + '/c/new');
});

test('gateway passes only with both the shell title and the owner-only sentence visible', async t => {
  const page = await localPage(t, '<main></main>', '/admin/gateway');
  const link = deepLinks().find(item => item.loader === 'loadGatewayAdmin');
  assert.equal(link.path, '/admin/gateway');
  const title = '<header><button aria-label="返回"></button><div><h1>网关管理</h1><p>所有者</p></div></header>';
  const note = '<div><p>这页只给所有者，老师账号看不见内容。</p></div>';
  const inShell = body => '<div data-testid="workbench-shell">' + body + '</div>';
  for (const [body, passes] of [
    [inShell(title + note), true],
    [inShell(title), false],
    [inShell(note), false],
    [inShell(''), false],
    [inShell(title + note.replace('<p>', '<p hidden>')), false],
    [title + note, false],
    ['<button data-testid="login-button">登录</button>', false],
  ]) {
    await page.evaluate(html => { document.body.innerHTML = html; }, body);
    const result = waitForRoute(page, base, link);
    if (passes) await result;
    else await assert.rejects(result);
    // A missing part times out in the live run too; keep the failing cases short here.
    page.setDefaultTimeout(1500);
  }
  // Both parts visible after a bounce to the login page still fail.
  page.setDefaultTimeout(30000);
  await page.evaluate(html => {
    history.pushState({}, '', '/login');
    document.body.innerHTML = html;
  }, inShell(title + note));
  await assert.rejects(waitForRoute(page, base, link), assert.AssertionError);
});

test('upstream assistant utilities alone cannot certify Pico overrides', () => {
  assert.ok(!matchesStyles(['48px', '48px', 'rgb(90, 93, 107)']));
});

test('Pico overrides must survive and follow upstream rules on the landing page', async t => {
  const page = await localPage(t, `<div class="pico-wb-stage"><div class="pico-wb-landing-fill flex-1">
    <div class="pico-wb-composer"><textarea id="pico-wb-home-input" placeholder="输入"></textarea></div>
    </div></div>`, '/c/new');
  const read = file => readFileSync(new URL('../../apps/librechat/client/src/' + file, import.meta.url), 'utf8');
  const pico = read('style/pico-workbench.css').replace(/^@import.*$/gm, '');
  const upstream = read('style.css');
  // The client build combines .tool-status-text and .progress-text-wrapper.
  const require = createRequire(new URL('../../apps/librechat/client/package.json', import.meta.url));
  const minified = require('lightningcss').transform({
    filename: 'style.css', code: Buffer.from(upstream + pico), minify: true,
  });
  // Moving only the homepage rules also violates the import order.
  const split = pico.indexOf('.progress-text-wrapper');
  for (const [css, expected] of [
    [upstream + pico, true], [minified.code.toString(), true], [upstream, false], [pico + upstream, false],
    [pico.slice(0, split) + upstream + pico.slice(split), false],
  ]) {
    const tag = await page.addStyleTag({ content: css });
    const row = {};
    if (expected) await checkStyles(page, row);
    else await assert.rejects(checkStyles(page, row), assert.AssertionError);
    await tag.evaluate(node => node.remove());
  }
});

test('transient menu and upload/delete toast keys survive dismissal and fail check eight', async t => {
  const page = await localPage(t, '<main>工作台</main>');
  const copy = {};
  await watchPopups(page, copy);
  for (const html of ['<div role="menu"><span role="menuitem">com_ui_duplicate</span></div>',
    '<div class="toast-root">com_ui_upload_delay</div>', '<div class="toast-root">com_ui_deleted</div>']) {
    await page.evaluate(html => document.body.insertAdjacentHTML('beforeend', html), html);
    await page.evaluate(() => document.body.lastChild.remove());
  }
  assert.equal(await page.locator('body').innerText(), '工作台');
  const report = await runChecks({ copy: row => Object.assign(row, copy) }, () => {});
  assert.deepEqual(report.checks[0].rawPopupKeys, ['com_ui_duplicate', 'com_ui_upload_delay', 'com_ui_deleted']);
  assert.equal(report.checks[0].status, 'FAIL');
  assert.equal(report.exitCode, 1);
});

test('partial reply followed by either kind of aborted final fails', () => {
  const delta = { event: 'on_message_delta', data: { delta: { content: { type: 'text', text: '鼠' } } } };
  for (const flag of [{ aborted: true }, { responseMessage: { unfinished: true } }]) {
    assert.ok(!streamed([delta, { final: true, ...flag }], true, '鼠'));
  }
});

test('delta and final in one frame can paint only the finished reply, but stop must appear', async t => {
  const page = await localPage(t, '<div class="agent-turn"></div>');
  const events = [
    { event: 'on_message_delta', data: { delta: { content: { type: 'text', text: '好' } } } },
    { final: true },
  ];
  for (const showStop of [true, false]) {
    const watch = await watchReply(page);
    await page.evaluate(showStop => {
      document.querySelector('.agent-turn').replaceChildren();
      if (showStop) document.body.insertAdjacentHTML('beforeend', '<button data-testid="stop-generation-button">停止</button>');
    }, showStop);
    await page.evaluate(([delta, final]) => {
      const turn = document.querySelector('.agent-turn');
      const text = delta.data.delta.content.text;
      const frame = requestAnimationFrame(() => {
        turn.innerHTML = '<div class="message-content submitting">' + text + '</div>';
      });
      if (final.final) {
        cancelAnimationFrame(frame);
        document.querySelector('button')?.remove();
        turn.innerHTML = '<div class="message-content">' + text + '</div>';
      }
    }, events);
    assert.ok(!await page.getByTestId('stop-generation-button').isVisible());
    const sawStop = await watch.evaluate(value => value.read());
    assert.equal(streamed(events, sawStop, await page.locator('.message-content').innerText()), showStop);
    await watch.evaluate(value => value.close());
  }
});

test('cleanup waits for browser refresh and uses the new authorization throughout', async () => {
  const page = new EventEmitter();
  const sent = [];
  const capture = ({ headers }, body) => {
    sent.push(headers.authorization);
    return json(body);
  };
  page.request = {
    get: (_, opts) => capture(opts, { active: false }),
    delete: (_, opts) => capture(opts, { conversationIds: ['created'] }),
  };
  const cleanup = prepareCleanup(page, base, 'initial', new Set(['created']));
  const request = { method: () => 'POST', url: () => base + '/api/auth/refresh' };
  page.emit('request', request);
  const done = cleanup();
  page.emit('response', {
    request: () => request, ok: () => true, text: async () => JSON.stringify({ token: 'renewed' }),
  });
  await done;
  assert.deepEqual(sent, ['Bearer renewed', 'Bearer renewed']);
  assert.equal(page.listenerCount('response'), 0);
});

async function historyPage(t, menu = false) {
  const page = await localPage(t, `
    <div class="message-render" id="old"></div>
    <div data-testid="convo-item"><div aria-current="page"><span data-testid="convo-title">当前</span></div>
      <button data-testid="convo-menu-trigger" id="conversation-menu-old"></button></div>
    <div data-testid="convo-item"><div><span data-testid="convo-title">同名</span></div>
      ${menu ? '<button data-testid="convo-menu-trigger" id="conversation-menu-live"></button>'
    : '<svg class="animate-spin"></svg>'}</div>
    <div data-testid="convo-item"><div><span data-testid="convo-title">同名</span></div>
      <svg class="animate-spin"></svg></div>`);
  await page.route('**/api/messages/*', route => route.fulfill({
    json: [{ messageId: route.request().url().split('/').pop() }],
  }));
  await page.evaluate(() => {
    const titles = document.querySelectorAll('[data-testid=convo-title]');
    window.switchTo = async (id, index) => {
      history.pushState({}, '', '/c/' + id);
      document.querySelector('[aria-current]').removeAttribute('aria-current');
      titles[index].parentElement.setAttribute('aria-current', 'page');
      const messages = await (await fetch('/api/messages/' + id)).json();
      document.querySelector('.message-render').id = messages[0].messageId;
    };
  });
  return page;
}

for (const menu of [true, false]) {
  test('clicking B cannot certify C even when URL, request and body agree, menu=' + menu, async t => {
    const page = await historyPage(t, menu);
    await page.evaluate(() => {
      document.querySelectorAll('[data-testid=convo-title]')[1].onclick = () => window.switchTo('third', 2);
    });
    const items = page.getByTestId('convo-item');
    await assert.rejects(openOther(page, base, items, watchStatuses(page, base)), assert.AssertionError);
    assert.equal(page.url(), base + '/c/third');
  });
}

for (const mode of ['cached', 'refetch', 'inactive']) {
  test('revisit generating history with unsaved reply: ' + mode, async t => {
    const page = await historyPage(t);
    const items = page.getByTestId('convo-item');
    const statusFor = watchStatuses(page, base);
    let requests = 0;
    const refetch = Promise.withResolvers();
    await page.route('**/api/agents/chat/status/live', async route => {
      if (++requests === 2) await refetch.promise;
      await route.fulfill({ json: {
        active: requests === 1 || mode !== 'inactive', resumeState: { responseMessageId: 'pending' },
      } });
    });
    await page.evaluate(mode => {
      const titles = document.querySelectorAll('[data-testid=convo-title]');
      let first = true;
      titles[1].onclick = async () => {
        if (first) await fetch('/api/agents/chat/status/live');
        else if (mode !== 'cached') fetch('/api/agents/chat/status/live');
        await window.switchTo('live', 1);
        document.body.insertAdjacentHTML('beforeend', '<div class="message-render" id="pending"></div>');
        first = false;
      };
      titles[0].onclick = () => {
        document.querySelector('#pending').remove();
        window.switchTo('old', 0);
      };
    }, mode);
    await openOther(page, base, items, statusFor);
    assert.equal(page.url(), base + '/c/live');
    await openChat(page, base, 'old', () => items.first().getByTestId('convo-title').click());
    // Hold the new response until the check sees the unsaved message.
    const revisit = openOther(page, base, items, id => {
      refetch.resolve();
      return statusFor(id);
    }).finally(refetch.resolve);
    if (mode === 'inactive') await assert.rejects(revisit, assert.AssertionError);
    else await revisit;
    assert.equal(requests, mode === 'cached' ? 1 : 2);
  });
}

test('switching out rejects messages from a third conversation even at the correct URL', async t => {
  const page = await localPage(t, '<div class="message-render" id="old"></div>');
  await page.route('**/api/messages/target', route => route.fulfill({ json: [{ messageId: 'right' }] }));
  const click = () => page.evaluate(async () => {
    history.pushState({}, '', '/c/target');
    await fetch('/api/messages/target');
    document.querySelector('.message-render').id = 'third';
  });
  await assert.rejects(openChat(page, base, 'target', click), assert.AssertionError);
});

test('live turn keeps its optimistic user-id placeholder beside the server response id', async t => {
  const page = await localPage(t, '<div class="message-render" id="old"></div>');
  await page.route('**/api/messages/target', route => route.fulfill({
    json: [{ messageId: 'user-1' }, { messageId: 'server-response' }],
  }));
  await page.route('**/api/agents/chat/status/target', route => route.fulfill({
    json: {
      active: true,
      resumeState: { userMessage: { messageId: 'user-1' }, responseMessageId: 'server-response' },
    },
  }));
  const statusFor = watchStatuses(page, base);
  const click = () => page.evaluate(async () => {
    history.pushState({}, '', '/c/target');
    await Promise.all([fetch('/api/agents/chat/status/target'), fetch('/api/messages/target')]);
    document.body.innerHTML =
      '<div class="message-render" id="user-1"></div><div class="message-render" id="user-1_"></div>';
  });
  await openChat(page, base, 'target', click, { statusFor });
});

test('empty project view requires successful empty page query, not sidebar data', async t => {
  const page = await localPage(t, '<button aria-label="全部项目">全部项目</button><main data-testid="projects-view"></main>');
  let result;
  await page.route('**/api/projects?*', route => route.fulfill(
    route.request().url().includes('limit=') ? { json: { projects: [] } } : result));
  await page.evaluate(() => {
    document.querySelector('button').onclick = async () => {
      const url = '/api/projects?sortBy=lastConversationAt&sortDirection=desc';
      await fetch(url + '&limit=25');
      await fetch(url);
      document.querySelector('main').innerHTML = '<p>还没有项目</p>';
    };
  });
  for (result of [{ json: { projects: [] } }, { status: 500, json: {} }, { json: { projects: [{ name: '已有' }] } }]) {
    await page.evaluate(() => document.querySelector('main').replaceChildren());
    const row = {};
    if (result.json.projects?.length === 0) {
      await projects(page, row);
      assert.equal(row.projects, 'empty');
    } else {
      await assert.rejects(projects(page, row), assert.AssertionError);
    }
  }
});

test('transient generation controls expose title, aria-label and text, but hidden labels do not count', async t => {
  const page = await localPage(t, '<button hidden title="com_hidden">隐藏</button>');
  const copy = {};
  await watchPopups(page, copy);
  await page.evaluate(() => document.body.insertAdjacentHTML('beforeend',
    '<button data-testid="stop-generation-button" title="com_ui_stop">停止</button>'));
  await page.evaluate(() => document.body.lastChild.setAttribute('aria-label', 'com_nav_stop_generating'));
  await page.evaluate(() => document.body.lastChild.textContent = 'com_ui_generating');
  await page.evaluate(() => document.body.lastChild.remove());
  assert.deepEqual(copy.rawPopupKeys.sort(), ['com_nav_stop_generating', 'com_ui_generating', 'com_ui_stop']);
});
