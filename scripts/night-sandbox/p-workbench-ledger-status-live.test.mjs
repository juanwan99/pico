import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { loadPlaywright } from './lib.mjs';
import {
  DONE, PAUSED, checkLedgerStatus, isGreen, isTaskList, pickTargets, rewriteTaskList, shortage, watchLedger,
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

let browser;
test.after(async () => (await browser)?.close());

// 本机假工作台：route.fetch 要打到真服务，用 127.0.0.1 起一个。徽标按标签上色，模仿 ConvoLink。
async function exercise(t, conversations, { palette = {}, listStatus = 200 } = {}) {
  const raw = {
    '/api/pico/v1/tasks?conversation_id=c1': { tasks: [{ id: 't1', conversation_id: 'c1' }] },
    '/api/pico/v1/tasks/t1/runs': { runs: [{ id: 'r1', status: 'failed', code: 'true_pi.stream_closed' }] },
  };
  const api = {
    ...raw,
    '/api/convos?projectId=unassigned': {
      conversations: conversations.map(conversationId => ({ conversationId })),
    },
    '/api/pico/v1/tasks': { tasks: [
      { id: 't1', title: 't1', conversation_id: 'c1', created_at: '2026-12-01T00:00:00Z',
        latest_run: { id: 'r1', status: 'failed', code: 'true_pi.stream_closed' } },
      { id: 't9', title: 't9', conversation_id: 'c9', created_at: '2026-12-01T00:00:00Z',
        latest_run: { id: 'r9', status: 'failed', code: 'wall.stop' } },
    ] },
  };
  const colors = {
    [PAUSED]: [light('pico-amber'), light('pico-amber-wash')],
    [DONE]: [light('pico-mint-dark'), light('pico-mint-wash')],
    失败: [light('pico-red'), light('pico-red-wash')],
    ...palette,
  };
  const html = `<!doctype html><meta charset="utf-8"><nav data-testid="sidebar-task-history"></nav><script>
    const colors = ${JSON.stringify(colors)};
    const label = run => run.status !== 'succeeded' ? '失败'
      : ['wall.stop', 'spend.stop', 'output.truncated'].includes(run.code) ? '先停在这里' : '已完成';
    const time = task => Date.parse(task.latest_run.ended_at || task.created_at);
    (async () => {
      const get = async url => (await fetch(url)).json();
      const { conversations } = await get('/api/convos?projectId=unassigned');
      const list = await fetch('/api/pico/v1/tasks');
      window.list = [list.status, await list.json()];
      const { tasks = [] } = window.list[1];
      window.raw = Object.fromEntries(await Promise.all(${JSON.stringify(Object.keys(raw))}
        .map(async url => [url, await get(url)])));
      for (const { conversationId: id } of conversations) {
        const item = document.createElement('div');
        item.dataset.testid = 'convo-item';
        item.innerHTML = '<span data-testid="convo-title">' + id + '</span>';
        const mine = tasks.filter(task => task.conversation_id === id);
        if (mine.length) {
          const badge = document.createElement('span');
          badge.dataset.testid = 'convo-ledger-status';
          badge.textContent = label(mine.reduce((a, b) => time(b) > time(a) ? b : a).latest_run);
          [badge.style.color, badge.style.backgroundColor] = colors[badge.textContent];
          item.append(badge);
        }
        const menu = document.createElement('button');
        menu.id = 'conversation-menu-' + id;
        item.append(menu);
        document.querySelector('nav').append(item);
      }
    })();
  </script>`;
  const seen = [];
  const server = createServer((req, res) => {
    seen.push(req.method + ' ' + req.url);
    const json = api[req.url];
    const status = req.url === '/api/pico/v1/tasks' ? listStatus : 200;
    res.writeHead(status, { 'content-type': json ? 'application/json' : 'text/html; charset=utf-8' });
    res.end(json ? JSON.stringify(status === 200 ? json : { detail: '列表出错' }) : html);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.closeAllConnections();
    server.close();
  });
  const origin = 'http://127.0.0.1:' + server.address().port;
  browser ??= loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  const state = watchLedger(page, origin);
  page.setDefaultTimeout(5000);
  await page.goto(origin + '/c/new');
  const report = await checkLedgerStatus(page, origin, async () => {}, [], state);
  const [pageRaw, pageList] = await page.evaluate(() => [window.raw, window.list]);
  return { report, seen, raw, pageRaw, pageList };
}

const statuses = report => report.checks.map(row => row.name + ':' + row.status);

test('paused badge amber, completed badge mint, other task requests pass through untouched', async t => {
  const { report, seen, raw, pageRaw } = await exercise(t, ['c1', 'c2', 'c3']);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.deepEqual(statuses(report), ['sidebar:PASS', 'rewrite:PASS', 'paused:PASS', 'done:PASS']);
  const [sidebar, rewrite, paused, done] = report.checks;
  assert.equal(sidebar.visible, 3);
  // c1 有真任务被改写成暂停，c2 没任务补造一条已完成。
  assert.equal(rewrite.synthesized, 1);
  assert.deepEqual([paused.text, paused.color, paused.background],
    [PAUSED, light('pico-amber'), light('pico-amber-wash')]);
  assert.deepEqual([done.text, done.color, done.background],
    [DONE, light('pico-mint-dark'), light('pico-mint-wash')]);
  assert.deepEqual(pageRaw, raw);
  assert.equal(seen.filter(line => line === 'GET /api/pico/v1/tasks').length, 2);
  assert.ok(seen.every(line => line.startsWith('GET ')));
});

test('a paused badge painted mint fails both the paused and the comparison step', async t => {
  const { report } = await exercise(t, ['c1', 'c2'], {
    palette: { [PAUSED]: [light('pico-mint-dark'), light('pico-mint-wash')] },
  });
  assert.equal(report.exitCode, 1);
  assert.deepEqual(statuses(report), ['sidebar:PASS', 'rewrite:PASS', 'paused:FAIL', 'done:FAIL']);
  assert.equal(report.checks[2].text, PAUSED);
});

test('a failing real task list reaches the page untouched and fails the rewrite step', async t => {
  const { report, raw, pageRaw, pageList } = await exercise(t, ['c1', 'c2'], { listStatus: 500 });
  assert.equal(report.exitCode, 1);
  assert.deepEqual(statuses(report), ['sidebar:PASS', 'rewrite:FAIL', 'paused:FAIL', 'done:FAIL']);
  assert.equal(report.checks[1].error, 'timeout');
  assert.deepEqual(pageList, [500, { detail: '列表出错' }]);
  assert.deepEqual(pageRaw, raw);
});

for (const [conversations, reason] of [[[], /一条会话都没有/], [['c1'], /只有 1 条/]]) {
  test('sidebar with ' + conversations.length + ' conversation(s) fails with its reason, nothing rewritten',
    async t => {
      const { report, seen } = await exercise(t, conversations);
      assert.equal(report.exitCode, 1);
      assert.deepEqual(statuses(report), ['sidebar:FAIL', 'rewrite:FAIL', 'paused:FAIL', 'done:FAIL']);
      assert.match(report.checks[0].reason, reason);
      assert.equal(seen.filter(line => line === 'GET /api/pico/v1/tasks').length, 1);
    });
}
