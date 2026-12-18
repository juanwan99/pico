#!/usr/bin/env node
/**
 * #1798 · home composer and result panel, on a drill teacher:
 * - Enter while an IME is composing does not send or clear the home input;
 * - a refused send (over the length limit) keeps the home input;
 * - after a manual close, a plain follow-up in the same chat does not pop
 *   the result panel back for the old file.
 */
import path from 'node:path';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { sendPrompt, shot } from './lib.mjs';
import { prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

const chatPost = /^\/api\/agents\/chat(?:\/[^/]+)?$/;

export async function checkCollapse(page, base, token, capture, errors) {
  const api = base + '/api/pico/v1';
  const created = new Set();
  const home = page.locator('#pico-wb-home-input');
  const panel = page.getByTestId('result-panel');
  const toggle = page.getByTestId('result-panel-toggle');
  const stop = page.getByTestId('stop-generation-button');
  // The two home checks must not create a chat even when the old code sends:
  // block chat POSTs while they run and count them.
  const posts = [];
  const blockChat = route => {
    const req = route.request();
    if (req.method() === 'POST' && chatPost.test(new URL(req.url()).pathname)) {
      posts.push(req.url());
      return route.abort();
    }
    return route.fallback();
  };
  const freshHome = async () => {
    await page.goto(base + '/c/new');
    await home.waitFor();
  };
  const painted = () => page.evaluate(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(resolve))));

  return runChecks({
    async imeEnter(row) {
      row.step = 'home';
      await page.route('**/api/agents/chat**', blockChat);
      await freshHome();
      await home.fill('请只回复收到');
      row.step = 'composingEnter';
      await home.evaluate(el => el.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'Enter', code: 'Enter', isComposing: true, bubbles: true, cancelable: true,
      })));
      await painted();
      assert.equal(posts.length, 0);
      assert.equal(await home.inputValue(), '请只回复收到');
    },
    async refusedKeepsText(row) {
      row.step = 'fill';
      posts.length = 0;
      await freshHome();
      const long = '材'.repeat(100001);
      await home.fill(long);
      row.step = 'enter';
      // The alert blocks the key press until it is closed: accept it from the event.
      const alerted = page.waitForEvent('dialog').then(dialog => {
        row.dialog = dialog.message().slice(0, 40);
        return dialog.accept();
      });
      await home.press('Enter');
      await alerted;
      await painted();
      assert.equal(posts.length, 0);
      assert.equal((await home.inputValue()).length, long.length);
    },
    async collapseSticks(row) {
      row.step = 'createWithFile';
      await page.unroute('**/api/agents/chat**', blockChat);
      await freshHome();
      const id = await successfulSubmission(page, () =>
        sendPrompt(page, '请写一个可下载的小文件 通知.txt，内容只有一行“明天上午九点开会”。'), created);
      await page.waitForURL(base + '/c/' + id);
      await page.getByTestId('main-delivery-toggle').waitFor({ timeout: 180000 });
      await stop.waitFor({ state: 'hidden', timeout: 180000 });
      if (!await panel.isVisible()) await toggle.click();
      await panel.waitFor();
      row.step = 'close';
      await page.getByTestId('result-panel-close').click();
      await panel.waitFor({ state: 'detached' });
      await page.evaluate(() => {
        window.__resultPanelSeen = false;
        window.__resultPanelWatch = new MutationObserver(() => {
          if (document.querySelector('[data-testid="result-panel"]')) window.__resultPanelSeen = true;
        });
        window.__resultPanelWatch.observe(document.body, { childList: true, subtree: true });
      });
      row.step = 'followUp';
      await sendPrompt(page, '请只用纯文本回复一句“好的”，不要生成文件。');
      await stop.waitFor({ timeout: 60000 });
      await stop.waitFor({ state: 'hidden', timeout: 180000 });
      // Old code reopened at the follow-up run start; the stream end also
      // queues tail reads (0 / 500 / 1000 ms). Watch one of them land.
      await page.waitForResponse(api + '/tasks?conversation_id=' + id, { timeout: 30000 });
      await painted();
      const seen = await page.evaluate(() => {
        window.__resultPanelWatch.disconnect();
        return window.__resultPanelSeen;
      });
      assert.equal(seen, false);
      assert.equal(await panel.count(), 0);
    },
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkCollapse(page, base, token, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
