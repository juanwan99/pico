#!/usr/bin/env node
/**
 * #1798 · home composer and result panel, on a drill teacher:
 * - IME Enter keeps the draft, Shift+Enter adds a line, Enter sends once and clears;
 * - a refused send (over the length limit) keeps the home input;
 * - the first file and an open-document request each open the panel once.
 */
import path from 'node:path';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { messageInput, sendPrompt, shot } from './lib.mjs';
import { deliveryRun } from './p-workbench-result-switch-live.mjs';
import { prepareCleanup, runChecks, runLive, successfulSubmission, watchReply } from './p-workbench-ui-live.mjs';

const chatPost = /^\/api\/agents\/chat(?:\/[^/]+)?$/;

export async function checkCollapse(page, base, token, capture, errors) {
  const api = base + '/api/pico/v1';
  const created = new Set();
  const home = page.locator('#pico-wb-home-input');
  const panel = page.getByTestId('result-panel');
  const stop = page.getByTestId('stop-generation-button');
  // Keep the simulated turn in flight while checking the UI. Aborting at
  // request start would trigger the client's network retries during the poll.
  const isChat = req => req.method() === 'POST' && chatPost.test(new URL(req.url()).pathname);
  const posts = [];
  const blockChat = route => {
    if (!isChat(route.request())) return route.fallback();
    posts.push(route);
  };
  const release = () => Promise.all(posts.splice(0).map(route => route.abort('aborted')));
  const freshHome = async () => {
    await page.goto(base + '/c/new');
    await release();
    await home.waitFor();
  };
  const painted = () => page.evaluate(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const closeAndWatch = async () => {
    // Watch additions before clicking so even a brief reopen is recorded.
    const watch = await page.evaluateHandle(() => {
      const selector = '[data-testid="result-panel"]';
      let seen = false;
      const observer = new MutationObserver(records => {
        for (const record of records) {
          for (const node of record.addedNodes) {
            if (node.matches?.(selector) || node.querySelector?.(selector)) seen = true;
          }
        }
      });
      observer.observe(document.body, { childList: true, subtree: true });
      return () => {
        observer.disconnect();
        return seen;
      };
    });
    await page.getByTestId('result-panel-close').click();
    await panel.waitFor({ state: 'detached' });
    return watch;
  };
  const filesUrl = api + '/artifacts?conversation_id=';
  const checkPoll = async (id, first) => {
    // Ledger rounds are serial. Listen for files and events together so a
    // fast /events response cannot slip past while we read the files.
    const timeout = { timeout: 30000 };
    const tasks = await page.waitForRequest(api + '/tasks?conversation_id=' + id, timeout);
    const [list, files, events] = await Promise.all([
      tasks.response(),
      page.waitForResponse(filesUrl + id, timeout),
      page.waitForResponse(res => res.url().startsWith(api + '/runs/') &&
        res.url().endsWith('/events'), timeout),
    ]);
    assert.ok(list?.ok());
    const run = (await list.json()).tasks[0].latest_run;
    assert.ok(run.id);
    assert.notEqual(run.id, first.run);
    assert.equal(run.status, 'succeeded');
    assert.ok(files.ok());
    const { artifacts } = await files.json();
    assert.equal(deliveryRun(artifacts, true), first.run);
    deliveryRun(artifacts.filter(item => !first.ids.has(item.id)), false);
    assert.equal(events.url(), api + '/runs/' + run.id + '/events');
    assert.ok(events.ok());
    assert.ok(Array.isArray((await events.json()).events));
    await painted();
    return run.id;
  };
  const assertClosed = async watch => {
    assert.equal(await watch.evaluate(read => read()), false);
    await watch.dispose();
    assert.equal(await panel.count(), 0);
  };

  return runChecks({
    async imeEnter(row) {
      row.step = 'home';
      await page.route('**/api/agents/chat**', blockChat);
      await freshHome();
      await home.fill('请只回复收到');
      row.step = 'composingEnter';
      await home.dispatchEvent('compositionstart');
      await home.evaluate(el => el.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'Enter', code: 'Enter', isComposing: true, bubbles: true, cancelable: true,
      })));
      await painted();
      assert.equal(posts.length, 0);
      assert.equal(await home.inputValue(), '请只回复收到');
      row.step = 'shiftEnter';
      await home.dispatchEvent('compositionend');
      await home.press('Shift+Enter');
      await painted();
      assert.equal(posts.length, 0);
      assert.equal(await home.inputValue(), '请只回复收到\n');
      row.step = 'sendOnce';
      await Promise.all([page.waitForRequest(isChat), home.press('Enter')]);
      await painted();
      // ChatView replaces the home textarea with ChatForm on submission.
      assert.equal(await page.getByTestId('text-input').inputValue(), '');
      assert.equal(posts.length, 1);
    },
    async refusedKeepsText(row) {
      row.step = 'fill';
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
      await freshHome();
      assert.equal(await panel.count(), 0);
      await page.unroute('**/api/agents/chat**', blockChat);
      // Keep the first delivery as seen by the page, before the follow-up
      // can add a new version under the same filename.
      const reads = new Map();
      const remember = res => {
        if (res.url().startsWith(filesUrl)) reads.set(res.url(), res);
      };
      page.on('response', remember);
      const id = await successfulSubmission(page, () =>
        sendPrompt(page, '请写一个可下载的小文件 通知.txt，内容只有一行“明天上午九点开会”。'), created);
      await page.waitForURL(base + '/c/' + id);
      await page.getByTestId('main-delivery-toggle').waitFor({ timeout: 180000 });
      await stop.waitFor({ state: 'hidden', timeout: 180000 });
      row.step = 'firstFileAutoOpen';
      await panel.waitFor();
      page.off('response', remember);
      const initial = reads.get(filesUrl + id);
      assert.ok(initial?.ok());
      const { artifacts } = await initial.json();
      const first = { run: deliveryRun(artifacts, true), ids: new Set(artifacts.map(item => item.id)) };
      row.step = 'close';
      const fileWatch = await closeAndWatch();
      row.step = 'followUp';
      // A short reply can finish before sendPrompt returns.
      const reply = await watchReply(page);
      await sendPrompt(page, '请只用纯文本回复一句“好的”，不要生成文件。');
      await page.waitForFunction(watch => watch.read(), reply, { timeout: 60000 });
      await reply.dispose();
      await stop.waitFor({ state: 'hidden', timeout: 180000 });
      const followUp = await checkPoll(id, first);
      await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor();

      await page.route('**/api/agents/chat**', blockChat);
      try {
        await (await messageInput(page)).fill('打开文档');
        await assertClosed(fileWatch);
        row.step = 'documentAutoOpen';
        await Promise.all([page.waitForRequest(isChat), page.getByTestId('send-button').click()]);
        await panel.waitFor();
        row.step = 'documentClose';
        const intentWatch = await closeAndWatch();
        row.step = 'documentPoll';
        assert.equal(await checkPoll(id, first), followUp);
        await assertClosed(intentWatch);
        assert.equal(posts.length, 1);
      } finally {
        await release();
      }
    },
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkCollapse(page, base, token, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
