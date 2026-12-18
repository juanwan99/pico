import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { loadPlaywright } from './lib.mjs';
import {
  CASES, DONE, PAUSED, checkLedgerStatus, isGreen, isTaskList, pickTargets, rewriteTaskList, shortage,
  watchLedger,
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

test('fewer visible conversations than cases fails with a written reason', () => {
  assert.equal(CASES.length, 7);
  assert.match(shortage([]), /一条会话都没有/);
  assert.match(shortage(['c1']), /只有 1 条会话，凑不齐 7 种/);
  assert.match(shortage(['c1', 'c2', 'c3', 'c4', 'c5', 'c6']), /只有 6 条会话/);
  assert.equal(shortage(['c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7']), null);
});

test('targets prefer visible conversations with real tasks, in sidebar order', () => {
  const visible = ['x', 'a', 'y', 'b', 'v', 'w', 'u', 't'];
  const tasks = ['b', 'a', 'hidden'].map(id => ({ id: 't-' + id, conversation_id: id }));
  assert.deepEqual(pickTargets(visible, tasks), {
    paused: 'a', done: 'b', failed: 'x', stopped: 'y', running: 'v', noRun: 'w', noTask: 'u',
  });
});

test('rewrite replaces every task of the targets with one per case and leaves other conversations alone', () => {
  const targets = {
    paused: 'a', done: 'b', failed: 'c', stopped: 'd', running: 'e', noRun: 'f', noTask: 'g',
  };
  const old = (id, conversation, run) => ({ id, title: id, conversation_id: conversation, latest_run: run });
  const elsewhere = old('elsewhere', 'z', { id: 'r9', status: 'failed', code: 'wall.stop', error: 'boom' });
  const body = {
    tasks: [
      old('a1', 'a', { id: 'r1', status: 'running', cancel_requested: true }),
      old('a0', 'a', { id: 'r0', status: 'failed', code: 'true_pi.stream_closed' }),
      old('b1', 'b', { id: 'r2', status: 'succeeded', code: 'spend.stop', cancel_requested: true }),
      old('g1', 'g', { id: 'r3', status: 'succeeded' }),
      elsewhere,
    ],
    next: 'cursor',
  };
  const original = structuredClone(body);
  const result = rewriteTaskList(body, targets, now);
  assert.deepEqual(body, original);
  assert.equal(result.next, 'cursor');
  assert.deepEqual(result.tasks[0], elsewhere);
  const run = (conversation, fields) => ({
    id: 'ledger-check-run-' + conversation, code: null, cancel_requested: false, model: null, error: null,
    user_message: null, started_at: now, ended_at: now, ...fields,
  });
  const task = (conversation, latest) => ({
    id: 'ledger-check-' + conversation, title: '左栏徽标检查', conversation_id: conversation,
    workspace_id: null, created_at: now, latest_run: latest,
  });
  assert.deepEqual(result.tasks.slice(1), [
    task('a', run('a', { status: 'succeeded', code: 'wall.stop' })),
    task('b', run('b', { status: 'succeeded' })),
    task('c', run('c', { status: 'failed', code: 'true_pi.stream_closed' })),
    task('d', run('d', { status: 'succeeded', cancel_requested: true })),
    task('e', run('e', { status: 'running', ended_at: null })),
    task('f', null),
  ]);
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

// 本机假工作台：route.fetch 要打到真服务，用 127.0.0.1 起一个。标签照 labelForLatestRun、徽标按标签上色，
// 模仿 ConvoLink；ghost 是没有标签的会话也挂上的徽标文字（模拟空状态坏了）。
async function exercise(t, conversations, { palette = {}, listStatus = 200, ghost = null } = {}) {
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
    已停止: [light('pico-ink-2'), light('pico-surface-2')],
    '仍在处理…': [light('pico-violet-dark'), light('pico-violet-wash')],
    ...palette,
  };
  const html = `<!doctype html><meta charset="utf-8"><nav data-testid="sidebar-task-history"></nav><script>
    const colors = ${JSON.stringify(colors)};
    const ghost = ${JSON.stringify(ghost)};
    const live = ['queued', 'preparing', 'running'];
    const label = run => !run ? null
      : run.cancel_requested && live.includes(run.status) ? '停止中'
      : live.includes(run.status) ? '仍在处理…'
      : run.status === 'cancelled' ? '已停止'
      : run.cancel_requested ? (run.status === 'succeeded' ? '已停止' : '失败')
      : ['wall.stop', 'spend.stop', 'output.truncated'].includes(run.code) ? '先停在这里'
      : run.status === 'succeeded' ? '已完成' : '失败';
    const time = task => Date.parse(task.latest_run?.ended_at || task.latest_run?.started_at || task.created_at);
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
        // 同 buildConversationStatusMap：没有标签的任务不算，取最新一条。
        const mine = tasks.filter(task => task.conversation_id === id && label(task.latest_run));
        const text = mine.length ? label(mine.reduce((a, b) => time(b) > time(a) ? b : a).latest_run) : null;
        if (text || ghost) {
          const badge = document.createElement('span');
          badge.dataset.testid = 'convo-ledger-status';
          badge.textContent = text || ghost;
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
  const listed = seen.slice();
  // 检查收尾撤了拦截：之后页面再取列表拿到的是真列表。
  const after = await page.evaluate(async () => (await (await fetch('/api/pico/v1/tasks')).json()).tasks);
  return { report, seen: listed, raw, pageRaw, pageList, after };
}

const statuses = report => report.checks.map(row => row.name + ':' + row.status);
const steps = (sidebar, rewrite, cases = {}) => ['sidebar:' + sidebar, 'rewrite:' + rewrite,
  ...CASES.map(({ name }) => name + ':' + (cases[name] ?? (rewrite === 'PASS' ? 'PASS' : 'FAIL')))];
const eight = ['c1', 'c2', 'c3', 'c4', 'c5', 'c6', 'c7', 'c8'];

test('seven badges side by side: paused amber, done mint, failed / stopped / running as before, empty ones bare',
  async t => {
    const { report, seen, raw, pageRaw, after } = await exercise(t, eight);
    assert.equal(report.exitCode, 0, JSON.stringify(report));
    assert.deepEqual(statuses(report), steps('PASS', 'PASS'));
    const row = Object.fromEntries(report.checks.map(check => [check.name, check]));
    assert.equal(row.sidebar.visible, 8);
    // 除「没有任务」外每种情形补造一条；c1 的真任务被换掉。
    assert.equal(row.rewrite.synthesized, 6);
    const look = name => [row[name].text, row[name].color, row[name].background];
    assert.deepEqual(look('paused'), [PAUSED, light('pico-amber'), light('pico-amber-wash')]);
    assert.deepEqual(look('done'), [DONE, light('pico-mint-dark'), light('pico-mint-wash')]);
    assert.deepEqual(look('failed'), ['失败', light('pico-red'), light('pico-red-wash')]);
    assert.deepEqual(look('stopped'), ['已停止', light('pico-ink-2'), light('pico-surface-2')]);
    assert.deepEqual(look('running'), ['仍在处理…', light('pico-violet-dark'), light('pico-violet-wash')]);
    assert.deepEqual([row.noRun.badges, row.noTask.badges], [0, 0]);
    assert.deepEqual(pageRaw, raw);
    assert.equal(seen.filter(line => line === 'GET /api/pico/v1/tasks').length, 2);
    assert.ok(seen.every(line => line.startsWith('GET ')));
    assert.deepEqual(after.map(task => task.id), ['t1', 't9']);
  });

test('a paused badge painted mint fails both the paused and the comparison step', async t => {
  const { report } = await exercise(t, eight, {
    palette: { [PAUSED]: [light('pico-mint-dark'), light('pico-mint-wash')] },
  });
  assert.equal(report.exitCode, 1);
  assert.deepEqual(statuses(report), steps('PASS', 'PASS', { paused: 'FAIL', done: 'FAIL' }));
  assert.equal(report.checks[2].text, PAUSED);
});

test('a failed or stopped badge painted mint fails its own step only', async t => {
  const mint = [light('pico-mint-dark'), light('pico-mint-wash')];
  const { report } = await exercise(t, eight, { palette: { 失败: mint, 已停止: mint } });
  assert.equal(report.exitCode, 1);
  assert.deepEqual(statuses(report), steps('PASS', 'PASS', { failed: 'FAIL', stopped: 'FAIL' }));
});

test('a badge on a conversation without a task or without a run fails the empty steps', async t => {
  const { report } = await exercise(t, eight, { ghost: DONE });
  assert.equal(report.exitCode, 1);
  assert.deepEqual(statuses(report), steps('PASS', 'PASS', { noRun: 'FAIL', noTask: 'FAIL' }));
  assert.deepEqual([report.checks.at(-2).badges, report.checks.at(-1).badges], [1, 1]);
});

test('a failing real task list reaches the page untouched and fails the rewrite step', async t => {
  const { report, raw, pageRaw, pageList } = await exercise(t, eight, { listStatus: 500 });
  assert.equal(report.exitCode, 1);
  assert.deepEqual(statuses(report), steps('PASS', 'FAIL'));
  assert.equal(report.checks[1].error, 'timeout');
  assert.deepEqual(pageList, [500, { detail: '列表出错' }]);
  assert.deepEqual(pageRaw, raw);
});

for (const [conversations, reason] of [[[], /一条会话都没有/], [['c1'], /只有 1 条/], [eight.slice(0, 6), /只有 6 条/]]) {
  test('sidebar with ' + conversations.length + ' conversation(s) fails with its reason, nothing rewritten',
    async t => {
      const { report, seen } = await exercise(t, conversations);
      assert.equal(report.exitCode, 1);
      assert.deepEqual(statuses(report), steps('FAIL', 'FAIL'));
      assert.match(report.checks[0].reason, reason);
      assert.equal(seen.filter(line => line === 'GET /api/pico/v1/tasks').length, 1);
    });
}
