import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import path from 'node:path';
import test from 'node:test';
import { conversationFiles } from '../../apps/librechat/client/src/utils/picoLatestArtifacts.ts';
import { ROOT, loadPlaywright } from './lib.mjs';
import {
  checkButtons, checkMentions, clickForPreview, mention, parseOptions, readBody, renderMs,
  rewrite, rewriteBody, rewriteKind, signOut,
} from './p-workbench-body-file-link-live.mjs';

const button = text => ({ text, button: true });
const plain = text => ({ text, button: false });
const files = conversationFiles([], [
  { id: 'new', user_label: '单元教案.docx', title: '内部名' },
  { id: 'old', title: '单元教案.docx' },
  { id: 'practice', title: '课堂练习.docx' },
  { id: 'plan', title: '计划.md', kind: 'plan' },
  { id: 'summary', title: '回复摘要', kind: 'doc' },
]).byFilename;

test('match a delivered filename or its relative or absolute output path', () => {
  assert.deepEqual(checkButtons([
    button(' 单元教案.DOCX '),
    button('outputs/单元教案.docx'),
    button('/workspace/outputs/课堂练习.docx'),
    plain('旧版教案.docx'), plain('print()'),
  ], files), ['单元教案.docx', '单元教案.docx', '课堂练习.docx']);
});

test('match directories with spaces or punctuation only for the delivered path', () => {
  const nested = conversationFiles([], [
    { id: 'lesson', title: 'Unit 1/单元教案.docx' },
    { id: 'practice', user_label: '一、二年级/课堂练习.docx' },
    { id: 'sheet', title: 'lesson plans/课表.xlsx' },
  ]).byFilename;
  assert.deepEqual(checkButtons([
    button('outputs/Unit 1/单元教案.docx'),
    button('outputs\\一、二年级\\课堂练习.Docx'),
    button('lesson plans/课表.xlsx'),
    button('课表.xlsx'),
  ], nested), ['单元教案.docx', '课堂练习.docx', '课表.xlsx', '课表.xlsx']);
  assert.throws(() => checkButtons([button('outputs/Unit 2/单元教案.docx')], nested),
    assert.AssertionError);
});

for (const text of [
  '已保存到 outputs/单元教案.docx', 'open outputs/单元教案.docx',
  '已生成 outputs/单元教案.docx', '请查看 outputs\\课堂练习.docx', '文档：outputs/单元教案.docx',
  'python outputs/单元教案.docx', 'sh scripts/课堂练习.docx',
  '课堂练习.docx/单元教案.docx', '旧版.docx / 单元教案.docx',
]) {
  test('reject a whole button ending in a known filename: ' + text, () => {
    assert.throws(() => checkButtons([button('单元教案.docx'), button(text)], files),
      assert.AssertionError);
  });
}

test('check every button against this conversation, including extra names and code', () => {
  for (const text of ['旧版教案.docx', 'print()', '单元教案.docx.bak', '目录/', '计划.md', '回复摘要']) {
    assert.throws(() => checkButtons([
      button('单元教案.docx'), button('课堂练习.docx'), button(text),
    ], files), assert.AssertionError);
  }
});

test('the same text stays plain in an empty conversation, even after checking A', () => {
  const empty = conversationFiles([]).byFilename;
  const text = '单元教案.docx';
  assert.deepEqual(checkButtons([button(text)], files), [text]);
  assert.deepEqual(checkButtons([plain(text), plain('print()')], empty), []);
  assert.throws(() => checkButtons([button(text)], empty), assert.AssertionError);
});

test('options keep the default output and a second drill teacher unless given', () => {
  const args = ['--base-url', 'https://pico.test/c/new', '--edu-login', 'drill.t701', '--edu-school', 's'];
  const { base, edu, edu2, out } = parseOptions(args);
  assert.equal(base, 'https://pico.test');
  assert.deepEqual(edu2, { ...edu, loginName: 'drill.t702' });
  assert.equal(out, path.join(ROOT, '.gpt-out/workbench-body-file-link-live'));
  const given = parseOptions([...args, '--out', '/out', '--edu-login2', 'drill.t703']);
  assert.deepEqual([given.out, given.edu2.loginName], ['/out', 'drill.t703']);
  assert.throws(() => parseOptions([...args, '--output', '/out']));
});

test('rewrite only GET reads of this conversation or share', () => {
  const kind = (href, method = 'GET') => rewriteKind('https://p.test', 'c1', method, href);
  assert.equal(kind('https://p.test/api/messages/c1'), 'messages');
  assert.equal(kind('https://p.test/api/share/c1'), 'share');
  assert.equal(kind('https://p.test/api/pico/v1/artifacts?conversation_id=c1'), 'artifacts');
  for (const href of [
    'https://p.test/api/messages/c2', 'https://p.test/api/share/c1/config',
    'https://p.test/api/pico/v1/artifacts?conversation_id=c2',
    'https://p.test/api/pico/v1/artifacts?conversation_id=c1&mine=true',
    'https://p.test/api/pico/v1/tasks?conversation_id=c1', 'https://other.test/api/messages/c1',
  ]) assert.equal(kind(href), null, href);
  assert.equal(kind('https://p.test/api/messages/c1', 'POST'), null);
});

test('rewritten bodies replace only the last reply and put fixture files first', () => {
  const messages = [
    { isCreatedByUser: true, text: '问' }, { isCreatedByUser: false, text: '旧', content: [] },
    { isCreatedByUser: true, text: '再问' },
  ];
  const reply = rewriteBody('messages', messages, { reply: '新' });
  assert.deepEqual(reply[1], { isCreatedByUser: false, text: '新', content: [{ type: 'text', text: '新' }] });
  assert.deepEqual([reply[0], reply[2], messages[1].text], [messages[0], messages[2], '旧']);
  const share = rewriteBody('share', { shareId: 's', messages }, { reply: '新' });
  assert.deepEqual(share, { shareId: 's', messages: reply });
  assert.throws(() => rewriteBody('messages', [messages[0]], { reply: '新' }), assert.AssertionError);
  const { artifacts } = rewriteBody('artifacts', { count: 1, artifacts: [{ id: 'real', title: 'a.docx' }] },
    { files: ['b.xlsx', { title: '计划.md', kind: 'plan' }] });
  assert.deepEqual(artifacts, [
    { id: 'link-check-0', kind: 'xlsx', title: 'b.xlsx', run_id: null },
    { id: 'link-check-1', kind: 'plan', title: '计划.md', run_id: null },
    { id: 'real', title: 'a.docx' },
  ]);
});

test('mentions alternate bold and inline code and are checked per name', () => {
  assert.equal(mention(['a.docx', 'b.docx', 'c.md']), '- **a.docx**\n- `b.docx`\n- **c.md**');
  const nodes = [button('本会话.docx'), plain('本会话.docx'), plain('单元教案.docx'), plain('计划.md')];
  checkMentions(nodes, ['本会话.docx'], ['单元教案.docx', '计划.md']);
  for (const [buttons, plainNames] of [
    [['单元教案.docx'], []], [[], ['本会话.docx']], [[], ['未提到.docx']],
  ]) {
    assert.throws(() => checkMentions(nodes, buttons, plainNames), assert.AssertionError);
  }
});

test('render time starts at the last rewritten response the page could have used', () => {
  assert.equal(renderMs({ messages: { at: [100] }, artifacts: { at: [250] } }, 400), 150);
  // A finished chat reads again on its short tail; an earlier read can be dropped and only a later one shows.
  assert.equal(renderMs({ messages: { at: [100] }, artifacts: { at: [250, 380, 450] } }, 400), 20);
  assert.equal(renderMs({ messages: { at: [100, 390] }, artifacts: { at: [250] } }, 400), 10);
  assert.throws(() => renderMs({ messages: { at: [100] } }, 400), assert.AssertionError);
});

let browser;
test.after(async () => (await browser)?.close());

async function localPage(t) {
  browser ??= loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  return page;
}

test('code toolbar controls are ignored but wrapped bold and inline code are checked', async t => {
  const page = await localPage(t);
  const render = html => page.setContent(
    `<div class="agent-turn"><div class="message-content">${html}</div></div>`,
  );
  await render(`
    <button data-testid="pico-artifact-file-link"><span>单元教案.docx</span></button>
    <strong>未制作.docx</strong><code>print()</code>
    <pre><div><button>复制代码</button><code>print(1)\nprint(2)</code></div></pre>
  `);
  assert.deepEqual(checkButtons(await readBody(page), files), ['单元教案.docx']);
  for (const extra of [
    '<button data-testid="pico-artifact-file-link">不存在.docx</button>',
    '<button><strong>未制作.docx</strong></button>',
    '<span role="button"><code>print()</code></span>',
    '<button>已生成 <strong>outputs/单元教案.docx</strong></button>',
    '<span role="button">python <code>outputs/课堂练习.docx</code></span>',
    '<button data-testid="pico-artifact-file-link">已保存到 outputs/单元教案.docx</button>',
    '<button>open <code>outputs/单元教案.docx</code></button>',
  ]) {
    await render(extra);
    const nodes = await readBody(page);
    assert.throws(() => checkButtons(nodes, files), assert.AssertionError);
  }
});

test('narrow auto-preview cannot replace the clicked file ID', async t => {
  const page = await localPage(t);
  await page.setViewportSize({ width: 900, height: 960 });
  await page.setContent(`
    <button data-id="new">new</button>
    <button>expand only</button>
    <button data-id="old">old</button>
    <aside hidden>latest content</aside>
    <script>
      document.onclick = event => {
        const detail = event.target.dataset.id;
        if (detail) window.dispatchEvent(new CustomEvent('pico:pending-preview', { detail }));
        document.querySelector('aside').hidden = false;
      };
    </script>
  `);
  const latest = files.get('单元教案.docx').id;
  const click = name => clickForPreview(page.getByRole('button', { name }), latest);
  await click('new');
  for (const name of ['expand only', 'old']) {
    await page.locator('aside').evaluate(el => el.hidden = true);
    await assert.rejects(click(name), assert.AssertionError);
    assert.ok(await page.locator('aside').isVisible());
  }
});

test('the route rewrites only target reads, passes failures through and can be removed', async t => {
  const answer = [{ isCreatedByUser: true, text: '问' }, { isCreatedByUser: false, text: '旧' }];
  const server = createServer((req, res) => {
    const body = req.url.startsWith('/api/pico/') ? { artifacts: [{ id: 'real', title: 'a.docx' }] } : answer;
    res.writeHead(req.url.startsWith('/api/share/') ? 500 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify(body));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const base = 'http://127.0.0.1:' + server.address().port;
  const page = await localPage(t);
  await page.goto(base + '/');
  const read = (...urls) => page.evaluate(list => Promise.all(list.map(async url => {
    const response = await fetch(url);
    return [response.status, await response.json()];
  })), urls);
  const { seen, stop } = await rewrite(page, base, 'c1', { reply: '新', files: ['b.docx'] });
  const [mine, other, files, share] = await read('/api/messages/c1', '/api/messages/c2',
    '/api/pico/v1/artifacts?conversation_id=c1', '/api/share/c1');
  assert.deepEqual(mine[1].map(message => message.text), ['问', '新']);
  assert.deepEqual(other, [200, answer]);
  assert.deepEqual(files[1].artifacts.map(file => file.title), ['b.docx', 'a.docx']);
  assert.deepEqual(share, [500, answer]);
  assert.deepEqual(Object.keys(seen).sort(), ['artifacts', 'messages']);
  assert.deepEqual(seen.artifacts.body, files[1]);
  await stop();
  assert.deepEqual(await read('/api/messages/c1'), [[200, answer]]);
});

test('signing out also waits for the session check that follows, so the next sign-in cannot take its reply', async t => {
  const server = createServer((req, res) => {
    if (req.url === '/') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(`<button data-testid="nav-user">我</button>
        <div role="menu"><div role="menuitem">退出登录</div></div>
        <script>
          document.querySelector('[role=menuitem]').onclick = async () => {
            await fetch('/api/auth/logout', { method: 'POST' });
            setTimeout(() => fetch('/api/auth/refresh', { method: 'POST' }), 50);
          };
        </script>`);
      return;
    }
    const delay = req.url === '/api/auth/refresh' ? 300 : 0;
    setTimeout(() => {
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.end(req.url === '/api/auth/refresh' ? 'Refresh token not provided' : 'ok');
    }, delay);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const base = 'http://127.0.0.1:' + server.address().port;
  const page = await localPage(t);
  await page.goto(base + '/');
  await signOut(page, base);
  const next = await page.waitForResponse(
    res => res.url() === base + '/api/auth/refresh' && res.request().method() === 'POST',
    { timeout: 1500 },
  ).then(() => 'stale reply', () => 'none');
  assert.equal(next, 'none');
});
