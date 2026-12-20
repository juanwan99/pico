import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { detectOpenOfficeIntent, detectOpenWebsiteIntent } from '../../apps/librechat/client/src/utils/picoOpenInPane.ts';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { loadPlaywright } from './lib.mjs';

const entry = new URL('./p-workbench-result-panel-live.mjs', import.meta.url);
const base = 'https://workbench.test';
let browser;
test.after(async () => (await browser)?.close());

test('登录前拒绝非演练校和非演练账号', () => {
  for (const [login, school] of [['teacher', DRILL_SCHOOL_ID], ['drill.t701', 'other']]) {
    const run = spawnSync(process.execPath, [fileURLToPath(entry), '--base-url', base,
      '--edu-login', login, '--edu-school', school], { encoding: 'utf8', env: {} });
    assert.equal(run.status, 1);
    assert.match(run.stderr, /演练校/);
  }
});

async function exercise(t, fault) {
  const { checkResultPanel } = await import(entry);
  const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH;
  browser ??= loadPlaywright().chromium.launch({ executablePath });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(1500);
  const sent = [], deleted = [];
  const ok = data => ({ ok: () => true, json: async () => data });
  t.mock.method(page.request, 'post', async () => ({ ...ok(), text: async () => '{"token":"new"}' }));
  t.mock.method(page.request, 'get', async () => ok({ active: false }));
  t.mock.method(page.request, 'delete', async (_, { data }) => {
    deleted.push(data.arg.conversationId);
    return ok({ conversationIds: [data.arg.conversationId] });
  });
  await page.route('**/*', route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.pathname === '/c/new') return route.fulfill({ contentType: 'text/html', body: '<main></main>' });
    if (url.pathname === '/api/agents/chat') {
      const { text } = req.postDataJSON();
      const id = detectOpenWebsiteIntent(text) ? 'website' : detectOpenOfficeIntent(text) ? 'office'
        : text.includes('.txt') ? 'artifact' : 'plain';
      sent.push(id);
      return route.fulfill({ json: { conversationId: id } });
    }
    if (url.pathname === '/api/messages/plain') return route.fulfill({ json: [{ messageId: 'reply' }] });
    if (url.pathname === '/api/pico/v1/artifacts') {
      const artifacts = [{ id: 'summary', kind: 'doc', title: '回复摘要' }];
      const id = url.searchParams.get('conversation_id');
      if (id === 'artifact' ? fault !== 'summaryOnly' : fault === 'hiddenFile') {
        artifacts.push({ id: 'file', run_id: 'run', title: '通知.txt', kind: 'text' });
      }
      return route.fulfill({ json: { artifacts } });
    }
    return route.abort();
  });
  await page.goto(base + '/c/new');
  await page.evaluate(fault => {
    const main = document.querySelector('main');
    const panel = '<aside data-testid="result-panel">结果区</aside>';
    const toggle = '<button data-testid="result-panel-toggle">展开</button>';
    const bar = content => '<div data-testid="task-run-bar">' + content + '</div>';
    const file = '<button data-testid="main-delivery-toggle">成品</button>';
    window.stops = [];
    const plain = revisit => {
      main.innerHTML = bar('<span>已完成</span>') +
        '<div class="agent-turn"><div class="message-content message-render" id="reply">收到</div></div>' +
        (fault === (revisit ? 'reset' : 'plain') ? panel : toggle);
      const open = main.querySelector('button');
      if (open) open.onclick = () => { open.outerHTML = panel; };
      if (!revisit && fault === 'flash') {
        main.insertAdjacentHTML('beforeend', panel);
        main.lastChild.remove();
      }
      if (!revisit && fault === 'unexpectedFile') main.insertAdjacentHTML('beforeend', file);
    };
    const home = () => {
      const locationBefore = location.pathname;
      history.pushState({}, '', '/c/new');
      main.innerHTML = '<textarea id="pico-wb-home-input"></textarea><button data-testid="send-button">发送</button>';
      if (fault === 'home' && locationBefore === '/c/plain') main.insertAdjacentHTML('beforeend', panel);
      main.querySelector('button').onclick = async () => {
        const text = main.querySelector('textarea').value;
        const res = await fetch('/api/agents/chat', { method: 'POST', body: JSON.stringify({ clientRequestId: text, text }) });
        const { conversationId: id } = await res.json();
        history.pushState({}, '', '/c/' + id);
        await fetch('/api/pico/v1/artifacts?conversation_id=' + id);
        if (id === 'plain') {
          document.querySelector('nav').innerHTML = '<div data-testid="convo-item"><button id="conversation-menu-plain"></button>' +
            '<button data-testid="convo-title">收到</button></div>';
          document.querySelector('[data-testid=convo-title]').onclick = async () => {
            history.pushState({}, '', '/c/plain');
            await fetch('/api/messages/plain');
            plain(true);
          };
          return plain(false);
        }
        main.innerHTML = bar('<span data-testid="task-process-hint">正在检索或作答</span>' +
          '<button data-testid="task-stop-button">停止任务</button>') +
          (id !== 'artifact' && fault !== id ? panel : toggle);
        const hint = main.querySelector('span');
        main.querySelector('[data-testid=task-stop-button]').onclick = () => {
          window.stops.push([id, hint.innerText]);
          hint.parentElement.innerHTML = fault === 'notStopped' && id === 'office'
            ? '<span>已完成</span>' : '<span>已停止</span>';
        };
        requestAnimationFrame(() => {
          hint.textContent = '云端继续中';
          if (id === 'artifact') {
            if (fault !== 'missingFile') main.insertAdjacentHTML('beforeend', file);
            if (fault !== id) main.querySelector('[data-testid=result-panel-toggle]').outerHTML = panel;
          }
        });
      };
    };
    document.body.insertAdjacentHTML('beforeend',
      '<button data-testid="new-chat-button">新对话</button><nav data-testid="sidebar-task-history"></nav>');
    document.querySelector('[data-testid=new-chat-button]').onclick = home;
    home();
  }, fault);
  const report = await checkResultPanel(page, base, 'token', async () => {});
  assert.equal(report.cleanup, 'PASS');
  assert.deepEqual(deleted.sort(), sent.sort());
  const stops = await page.evaluate(() => window.stops);
  assert.deepEqual(stops, ['artifact', 'website', 'office'].map(id => [id, '云端继续中']));
  return { report, sent };
}

test('五项通过，四次新建，三个展开任务均在绑定后点击停止', async t => {
  const { report, sent } = await exercise(t);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.deepEqual(report.checks.map(row => row.name), ['plain', 'reset', 'artifact', 'website', 'office']);
  assert.deepEqual(sent, ['artifact', 'office', 'plain', 'website']);
});

for (const [fault, name] of [
  ['plain', 'plain'], ['flash', 'plain'], ['unexpectedFile', 'plain'],
  ['home', 'reset'], ['reset', 'reset'], ['missingFile', 'artifact'],
  ['hiddenFile', 'plain'], ['summaryOnly', 'artifact'], ['notStopped', 'office'],
  ['artifact', 'artifact'], ['website', 'website'], ['office', 'office'],
]) {
  test('必须 FAIL 并清理本次会话 · ' + fault, async t => {
    const { report } = await exercise(t, fault);
    assert.equal(report.exitCode, 1);
    assert.equal(report.checks.find(row => row.name === name).status, 'FAIL', JSON.stringify(report));
  });
}
