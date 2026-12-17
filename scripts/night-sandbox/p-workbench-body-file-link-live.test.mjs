import assert from 'node:assert/strict';
import test from 'node:test';
import { conversationFiles } from '../../apps/librechat/client/src/utils/picoLatestArtifacts.ts';
import { loadPlaywright } from './lib.mjs';
import { checkButtons, clickForPreview, readBody } from './p-workbench-body-file-link-live.mjs';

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
