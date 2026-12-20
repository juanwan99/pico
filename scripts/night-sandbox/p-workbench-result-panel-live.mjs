#!/usr/bin/env node
/** #1683 · 建校演练校，纯文字会话重进，三种新任务自动展开即停。 */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { deliveryRun } from './p-workbench-result-switch-live.mjs';
import { openChat, prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

// 只看结束时的页面会漏掉生成中短暂弹出的结果区。
async function expectClosed(page, action) {
  const watch = await page.evaluateHandle(() => {
    const selector = '[data-testid="result-panel"]';
    let seen = false;
    const observer = new MutationObserver(records => {
      seen ||= records.some(record => [...record.addedNodes].some(node =>
        node.matches?.(selector) || node.querySelector?.(selector)));
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
      return seen || !!document.querySelector(selector);
    };
  });
  let opened;
  try {
    await action();
  } finally {
    opened = await watch.evaluate(read => read());
    await watch.dispose();
  }
  assert.equal(opened, false);
}

export async function checkResultPanel(page, base, token, capture, errors) {
  const created = new Set();
  const home = page.locator('#pico-wb-home-input');
  const panel = page.getByTestId('result-panel');
  const toggle = page.getByTestId('result-panel-toggle');
  const file = page.getByTestId('main-delivery-toggle');
  const bar = page.getByTestId('task-run-bar');
  const completed = bar.getByText(/^已完成/);
  let plainId;
  const filesUrl = base + '/api/pico/v1/artifacts?conversation_id=';
  const reads = new Map();
  const bound = new Set();
  page.on('request', req => { if (req.url().startsWith(filesUrl)) bound.add(req.url()); });
  page.on('response', res => { if (res.url().startsWith(filesUrl)) reads.set(res.url(), res); });
  const checkFiles = async (response, expected) => {
    assert.ok(response?.ok());
    deliveryRun((await response.json()).artifacts, expected);
  };
  const clear = async () => {
    await page.getByTestId('new-chat-button').click();
    await page.waitForURL(base + '/c/new');
    await home.waitFor();
    assert.equal(await panel.count(), 0);
  };
  const send = async text => {
    await home.fill(text);
    return successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
  };
  const autoOpen = text => async row => {
    row.step = 'newChat';
    await clear();
    row.step = 'send';
    const artifact = row.name === 'artifact';
    // usePicoChatViewState 先看本轮消息。暂缓账本读取，避免文件或沙箱会话代替意图展开。
    const ledger = /\/api\/pico\/v1\/((tasks|artifacts)\?conversation_id=|runs\/[^/]+\/events$)/;
    const render = { timeout: 2000 };
    const intent = !artifact && panel.waitFor(render).then(() => null, error => error);
    const hold = route => intent.then(() => route.fallback());
    if (!artifact) await page.route(ledger, hold);
    const [id, intentError] = await Promise.all([send(text), intent])
      .finally(() => !artifact && page.unroute(ledger, hold));
    row.step = 'active';
    // usePicoTaskLedger 在发起产物请求前就绑定了 taskRef，此时可按任务 ID 停止。
    if (!bound.has(filesUrl + id)) await page.waitForRequest(filesUrl + id);
    const ended = bar.getByText(/^(已完成|失败|已停止|先停在这里)/);
    row.step = 'autoOpen';
    let files;
    try {
      if (intentError) throw intentError;
      if (artifact) await file.or(panel).or(ended).first().waitFor();
      await panel.waitFor(render);
      files = reads.get(filesUrl + id);
      if (artifact) assert.ok(await file.isVisible());
      row.step = 'stop';
    } finally {
      if (artifact) assert.ok(await bar.getByTestId('task-process-hint').filter({ hasText: /^云端继续中/ })
        .or(bar.getByTestId('task-waiting-ask')).isVisible());
      await bar.getByTestId('task-stop-button').click();
      await bar.getByText(/^已停止/).waitFor();
    }
    await page.waitForURL(base + '/c/' + id);
    if (artifact) await checkFiles(files, true);
  };

  return runChecks({
    async plain(row) {
      row.step = 'home';
      await home.waitFor();
      assert.equal(await panel.count(), 0);
      row.step = 'plainReply';
      await expectClosed(page, async () => {
        plainId = await send('请只用纯文本回复一句“收到”，不要生成文件。');
        await page.waitForURL(base + '/c/' + plainId);
        await completed.waitFor();
        await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
        await page.locator('.agent-turn .message-content').filter({ hasText: /\S/ }).last().waitFor();
        assert.equal(await file.count(), 0);
        await checkFiles(reads.get(filesUrl + plainId), false);
      });
    },
    async reset(row) {
      row.step = 'expand';
      assert.ok(plainId);
      await toggle.click();
      await panel.waitFor();
      row.step = 'clear';
      await clear();
      row.step = 'reenter';
      const item = page.getByTestId('sidebar-task-history').getByTestId('convo-item')
        .filter({ has: page.locator('[id="conversation-menu-' + plainId + '"]') });
      await expectClosed(page, async () => {
        await openChat(page, base, plainId, () => item.getByTestId('convo-title').click());
        await completed.waitFor();
        assert.ok(await toggle.isVisible());
      });
    },
    artifact: autoOpen('请先用 generate_html_document 生成可下载的通知.html，内容只有“明天上午九点开会”，生成文件后再分五点说明会前准备。'),
    website: autoOpen('打开 https://example.com/'),
    office: autoOpen('打开文档'),
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkResultPanel(page, base, token, name => shot(page, path.join(out, name), { allowSmall: true }), errors));
}
