import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { loadPlaywright } from './lib.mjs';

test('daily #1799 and the manual command use the same drill teacher as the workbench', () => {
  const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const name = 'p-workbench-failpaths-live';
  const cmd = daily.find(line => line.startsWith('p-workbench-ui-live · ')).split(' · ')[2]
    .replace('p-workbench-ui-live', name);
  assert.deepEqual(daily.filter(line => line.startsWith(name + ' · ')), [name + ' · #1799 · ' + cmd]);
  assert.ok(read('AGENTS.md').includes(cmd.replace(' --out /out', '')));
});

// Drive the real interceptors and assertions offline. The broken page still shows all the
// expected notices but drops drafts, claims there are no files, leaks JSON and keeps a stale title.
const workspace = `
  <textarea placeholder="发布与项目相关的留言"></textarea><button id="publish">发布</button>
  <p id="toast"></p><button id="assets">资产</button><button id="retry">从任务收集产物</button>
  <div id="list"></div><p id="notice"></p>
  <script>
    fetch('/api/pico/task-conversations/sync', {method: 'POST'});
    publish.onclick = () => {
      const draft = document.querySelector('textarea');
      try { localStorage.setItem('pico:projectNotes:' + location.pathname.split('/').pop(), draft.value); }
      catch (e) {
        if (e.name !== 'QuotaExceededError') throw e;
        toast.textContent = '没存上：浏览器存储写不进（可能已满或被禁用）';
        if (broken) draft.value = '';
      }
    };
    assets.onclick = retry.onclick = async () => {
      const url = '/api/pico/v1/tasks';
      const {tasks} = await (await fetch(url)).json();
      const results = await Promise.all(tasks.map(task => fetch(url + '/' + task.id)));
      const files = await Promise.all(results.filter(r => r.ok).map(r => r.json()));
      const failed = results.some(r => r.status === 503);
      list.innerHTML = files.map(f => '<div data-testid="workspace-asset-row">' + f.artifacts[0].title + '</div>').join('');
      notice.textContent = failed ? '有 1 个任务的产物没读出来，可点「从任务收集产物」重试'
        : '已从 ' + tasks.length + ' 个项目任务刷新 ' + list.childElementCount + ' 个产物';
      if (broken && failed && !list.childElementCount) list.innerHTML += '<p>暂无文件产物</p>';
    };
  </script>`;

const chat = `
  <div id="project-landing-select"></div><textarea id="pico-wb-home-input"></textarea>
  <button id="send">发送</button><div class="agent-turn"><div role="alert" id="bubble"></div></div>
  <div data-testid="chat-title" id="header"></div><div data-testid="sidebar-task-history">
    <div data-testid="convo-item"><button id="menu"></button><span data-testid="convo-title" id="side"></span></div>
  </div><div id="toast"></div>
  <script>
    const project = new URLSearchParams(location.search).get('projectId');
    if (project) fetch('/api/projects/' + project).then(r => r.json()).then(p =>
      document.querySelector('#project-landing-select').textContent = p.name);
    send.onclick = async () => {
      const input = document.querySelector('textarea');
      try { if (project) localStorage.getItem('pico:projectInstruction:' + project); }
      catch (e) {
        if (e.name !== 'SecurityError') throw e;
        alert('浏览器存储读不出来，项目指令等上下文拼不上，这条没发出去，可调整浏览器设置后重发。');
        if (broken) input.value = '';
        return;
      }
      const post = (url, body) => fetch(url, {method: 'POST', body: JSON.stringify(body)});
      const title = input.value;
      const {conversationId} = await (await post('/api/agents/chat/agents', {text:title})).json();
      const pending = 'pending_' + crypto.randomUUID();
      const tasks = '/api/pico/v1/tasks';
      const binding = post(tasks + '/rebind-conversation', {from_conversation_id: pending, to_conversation_id: conversationId});
      const list = async id => (await fetch(tasks + '?conversation_id=' + id)).json();
      if (!(await list(conversationId)).tasks.length) await list(pending);
      await binding;
      history.replaceState({}, '', '/c/' + conversationId);
      menu.id = 'conversation-menu-' + conversationId;
      header.textContent = side.textContent = title;
      post('/api/convos/update', {arg:{conversationId, title}}).then(r => {
        if (r.status !== 500) return;
        toast.textContent = '对话标题没存上，已改回未命名，可点标题重新命名';
        header.textContent = '新对话';
        if (!broken) side.textContent = 'New Chat';
      });
      const sse = await (await fetch('/api/agents/chat/stream/' + conversationId)).text();
      const raw = JSON.parse(sse.split('event: error\\ndata: ')[1]).error;
      bubble.textContent = JSON.parse(raw).error.message + (broken ? raw : '');
    };
  </script>`;

for (const broken of [false, true]) {
  test(broken ? 'rejects each misleading result' : 'all five injected failures and retry are observed', async t => {
    const { checkFailpaths, interceptSync } = await import('./p-workbench-failpaths-live.mjs');
    const browser = await loadPlaywright().chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
    t.after(() => browser.close());
    const page = await browser.newPage();
    page.setDefaultTimeout(2000);
    const errors = [], leaks = [];
    page.on('console', msg => { if (msg.type() === 'error') errors.push('console'); });
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (!route.request().isNavigationRequest()) {
        leaks.push(url.pathname + url.search);
        return route.abort();
      }
      const body = url.pathname.startsWith('/projects/') ? workspace : chat;
      return route.fulfill({ contentType: 'text/html; charset=utf-8', body: '<script>const broken=' + broken + '</script>' + body });
    });
    const base = 'https://pico.invalid';
    await interceptSync(page, base);
    const report = await checkFailpaths(page, base, async () => {}, errors);
    assert.deepEqual([leaks, errors], [[], []]);
    assert.equal(report.checks.length, 5);
    for (const row of report.checks) assert.equal(row.status, broken ? 'FAIL' : 'PASS', JSON.stringify(row));
    assert.equal(report.exitCode, Number(broken));
  });
}
