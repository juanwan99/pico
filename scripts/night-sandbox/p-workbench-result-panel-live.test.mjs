import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { detectOpenOfficeIntent, detectOpenWebsiteIntent } from '../../apps/librechat/client/src/utils/picoOpenInPane.ts';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { loadPlaywright } from './lib.mjs';

const entry = new URL('./p-workbench-result-panel-live.mjs', import.meta.url);
const base = 'https://workbench.test';
let browser;
test.after(async () => (await browser)?.close());

function assertResultPanelRegistration(dailyText, agentsText) {
  const daily = dailyText.split('\n');
  const lines = daily.filter(line => line.startsWith('p-workbench-result-panel-live · '));
  assert.equal(lines.length, 1);
  const [name, card, command] = lines[0].split(' · ');
  assert.equal(card, '#1683');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(agentsText.includes('`' + command.replace(' --out /out', '') + '`'));
}

test('手动与每日命令一致，归属 #1683', () => {
  const dailyText = readFileSync(new URL('../acceptance-daily.txt', import.meta.url), 'utf8');
  const agentsText = readFileSync(new URL('../../docs/ACCEPTANCE-DAILY.md', import.meta.url), 'utf8');
  assertResultPanelRegistration(dailyText, agentsText);
});

test('登记校验反例：缺失、多登记、归属不符、与手动命令不一致均须 FAIL', () => {
  const dailyText = readFileSync(new URL('../acceptance-daily.txt', import.meta.url), 'utf8');
  const agentsText = readFileSync(new URL('../../docs/ACCEPTANCE-DAILY.md', import.meta.url), 'utf8');
  const targetLine = dailyText.split('\n').find(line => line.startsWith('p-workbench-result-panel-live · '));
  assert.ok(targetLine);
  const manualCmd = targetLine.split(' · ')[2].replace(' --out /out', '');

  // 1. 登记缺失
  assert.throws(() => assertResultPanelRegistration(
    dailyText.split('\n').filter(line => !line.startsWith('p-workbench-result-panel-live · ')).join('\n'),
    agentsText,
  ));
  // 2. 多登记一条
  assert.throws(() => assertResultPanelRegistration(`${dailyText.trimEnd()}\n${targetLine}\n`, agentsText));
  // 3. 归属不是 #1683
  assert.throws(() => assertResultPanelRegistration(
    dailyText.replace('p-workbench-result-panel-live · #1683 · ', 'p-workbench-result-panel-live · #9999 · '),
    agentsText,
  ));
  // 4. 与手动命令不一致
  assert.throws(() => assertResultPanelRegistration(
    dailyText,
    agentsText.replace(manualCmd, `${manualCmd} --extra-flag`),
  ));
});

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
  browser ??= loadPlaywright().chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(1500);
  const sent = [], deleted = [];
  const events = [{ type: 'sandbox.session', payload: { session_id: 'sbox_browser1' } }];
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
        : /\.txt|\.html/.test(text) ? 'artifact' : 'plain';
      sent.push(id);
      return route.fulfill({ json: { conversationId: id } });
    }
    if (url.pathname === '/api/messages/plain') return route.fulfill({ json: [{ messageId: 'reply' }] });
    if (url.pathname === '/api/pico/v1/runs/run/events') return route.fulfill({ json: { events } });
    if (url.pathname === '/api/pico/v1/artifacts') {
      const artifacts = [{ id: 'summary', kind: 'doc', title: '回复摘要' }];
      const id = url.searchParams.get('conversation_id');
      if (fault === 'slow' && (id === 'website' || id === 'office')) return; // 产物请求一直在途
      const deliver = id === 'artifact' ? fault !== 'summaryOnly' : id === 'office' && fault === 'officeLedger';
      if (deliver || fault === 'hiddenFile') artifacts.push({ id: 'file', run_id: 'run', title: '通知.html', kind: 'html' });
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
        const read = path => fetch('/api/pico/v1/' + path).then(res => res.json());
        if (id === 'plain') {
          await read('artifacts?conversation_id=' + id);
          document.querySelector('nav').innerHTML = '<div data-testid="convo-item"><button id="conversation-menu-plain"></button>' +
            '<button data-testid="convo-title">收到</button></div>';
          document.querySelector('[data-testid=convo-title]').onclick = async () => {
            history.pushState({}, '', '/c/plain');
            await fetch('/api/messages/plain');
            plain(true);
          };
          return plain(false);
        }
        const ledgerOnly = fault === id + 'Ledger';
        main.innerHTML = bar('<span data-testid="task-process-hint">正在检索或作答</span>' +
          '<button data-testid="task-stop-button">停止任务</button>') +
          (id !== 'artifact' && fault !== id && !ledgerOnly ? panel : toggle);
        const hint = main.querySelector('span');
        main.querySelector('[data-testid=task-stop-button]').onclick = () => {
          window.stops.push([id, hint.innerText]);
          hint.parentElement.textContent = fault === 'notStopped' && id === 'office' ? '已完成' : '已停止';
        };
        // 工作区输出随终态入账，直接生成的 HTML 在任务中就能看到。
        const late = id === 'artifact' && (fault === 'lateFile' || !text.includes('generate_html_document'));
        if (late) hint.textContent = '云端继续中';
        const { artifacts } = await read('artifacts?conversation_id=' + id);
        if (late) hint.parentElement.textContent = '已完成';
        else hint.textContent = '云端继续中';
        if (id === 'artifact' && fault !== 'missingFile') main.insertAdjacentHTML('beforeend', file);
        const session = ledgerOnly && id === 'website' && (await read('runs/run/events')).events.length;
        if (id === 'artifact' ? fault !== id : ledgerOnly && (session || artifacts.length > 1)) {
          main.querySelector('[data-testid=result-panel-toggle]').outerHTML = panel;
        }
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
  const active = fault === 'lateFile' ? ['website', 'office'] : ['artifact', 'website', 'office'];
  const expected = active.map(id => [id, fault === 'slow' && id !== 'artifact' ? '正在检索或作答' : '云端继续中']);
  assert.deepEqual(await page.evaluate(() => window.stops), expected, JSON.stringify(report));
  return { report, sent };
}

async function expectPass(t, fault) {
  const { report, sent } = await exercise(t, fault);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.deepEqual(report.checks.map(row => row.name), ['plain', 'reset', 'artifact', 'website', 'office']);
  assert.deepEqual(sent, ['artifact', 'office', 'plain', 'website']);
}
test('五项通过，四次新建，三个展开任务均在绑定后点击停止', t => expectPass(t));
test('网站和办公意图展开后，任务已绑定、产物请求未返回就停止', t => expectPass(t, 'slow'));

for (const [fault, name] of [
  ['plain', 'plain'], ['flash', 'plain'], ['unexpectedFile', 'plain'],
  ['home', 'reset'], ['reset', 'reset'], ['missingFile', 'artifact'],
  ['hiddenFile', 'plain'], ['summaryOnly', 'artifact'], ['notStopped', 'office'],
  ['artifact', 'artifact'], ['website', 'website'], ['office', 'office'],
  ['lateFile', 'artifact'], ['websiteLedger', 'website'], ['officeLedger', 'office'],
]) {
  test('必须 FAIL 并清理本次会话 · ' + fault, async t => {
    const { report } = await exercise(t, fault);
    assert.equal(report.exitCode, 1);
    assert.equal(report.checks.find(row => row.name === name).status, 'FAIL', JSON.stringify(report));
  });
}
