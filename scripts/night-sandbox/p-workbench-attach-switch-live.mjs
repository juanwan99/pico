#!/usr/bin/env node
/**
 * #1756 · drill teacher with at least one earlier chat (B). A file added while
 * a new chat's first turn is still running stays with that chat:
 * - a second new chat (C) started while A's first turn is still running keeps its own file;
 * - switching to B shows only B's own draft file, then A and C each show their own;
 * - after A's first turn ends, A's file is still there on reload.
 * C starts right after A, while A's long reply (about two minutes) is still running. A's turn then
 * ends while C is open: a chat opened just as its stream ends answers 404 (a console error).
 * Answer-box (ask_user_question) drafts stay covered by useAutoSave.spec.ts.
 */
import path from 'node:path';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { sendPrompt, shot } from './lib.mjs';
import {
  openChat, prepareCleanup, runChecks, runLive, successfulSubmission, watchStatuses,
} from './p-workbench-ui-live.mjs';
import { removeUploads, trackUploads, upload } from './p-workbench-composer-live.mjs';

// Each first turn opens with its own tag: a running chat's sidebar row has a spinner instead of
// its menu (which carries the id), so A and C are picked by title.
const longTurn = tag => tag + '：请写一篇约 8000 字的长文，分二十段介绍学校秋季运动会的筹备过程，不要生成文件。';

export async function checkAttachSwitch(page, base, token, capture, errors) {
  const filesUrl = base + '/api/files';
  const uploads = new Map();
  const created = new Set();
  const items = page.getByTestId('sidebar-task-history').getByTestId('convo-item');
  const tags = new Map();
  const title = id => items.filter(tags.has(id) ? { hasText: tags.get(id) } :
    { has: page.locator('[id="conversation-menu-' + id + '"]') }).getByTestId('convo-title');
  const statusFor = watchStatuses(page, base);
  const stop = page.getByTestId('stop-generation-button');
  const chips = page.getByTestId('composer-attached-file');
  const chip = name => chips.filter({ hasText: name });
  const only = async name => {
    await chip(name).waitFor({ timeout: 30000 });
    await chip(name).locator('.spinner').waitFor({ state: 'hidden' });
    assert.equal(await chips.count(), 1);
  };
  // The address bar moves to /c/<id>?<search> mid-run (replaceState) and only drops the search at
  // the end of the run, so match the path alone.
  const at = path => url => url.pathname === path;
  const firstTurn = async name => {
    await page.getByTestId('new-chat-button').click();
    await page.waitForURL(at('/c/new'));
    const tag = name + '-' + Date.now().toString(36);
    const id = await successfulSubmission(page, () => sendPrompt(page, longTurn(tag)), created);
    tags.set(id, tag);
    await stop.waitFor();
    await page.waitForURL(at('/c/' + id));
    return id;
  };
  const frame = () => page.evaluate(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(resolve))));
  // The sidebar list is virtualized and new chats push older rows down: scroll from the top
  // until the chat's row is rendered.
  const pick = async id => {
    await items.first().hover();
    await page.mouse.wheel(0, -100000);
    await frame();
    for (let i = 0; i < 50 && !await title(id).count(); i++) {
      await page.mouse.wheel(0, 200);
      await frame();
    }
    await openChat(page, base, id, () => title(id).click(), { statusFor });
  };
  // The page only shows the open chat's stop button; ask the server about the other first turn.
  const active = async id => {
    const response = await page.request.get(base + '/api/agents/chat/status/' + id,
      { headers: { authorization: 'Bearer ' + token } });
    assert.ok(response.ok());
    return (await response.json()).active;
  };
  let b;
  let a;
  let c;
  await trackUploads(page, filesUrl, uploads);

  return runChecks({
    async draftB(row) {
      await page.goto(base + '/c/new');
      await page.locator('#pico-wb-home-input').waitFor();
      // The oldest loaded chat: other checks' short-lived chats on this account sit at the top.
      b = await items.last().evaluate(node => node.querySelector('[id^="conversation-menu-"]')
        ?.id.slice('conversation-menu-'.length));
      assert.ok(b);
      await pick(b);
      assert.equal(await chips.count(), 0);
      row.step = 'beta';
      await upload(page, filesUrl, 'beta.log', uploads);
      await only('beta.log');
    },
    async runningFirstTurns(row) {
      a = await firstTurn('甲');
      row.step = 'alpha';
      await upload(page, filesUrl, 'alpha.log', uploads);
      row.step = 'gamma';
      c = await firstTurn('丙');
      await upload(page, filesUrl, 'gamma.log', uploads);
      row.cRunning = await stop.isVisible();
      row.aRunning = await active(a);
      assert.ok(row.cRunning && row.aRunning);
    },
    async switchBetween(row) {
      row.step = 'toB';
      await pick(b);
      await only('beta.log');
      row.step = 'toA';
      await pick(a);
      await only('alpha.log');
      row.step = 'toC';
      await pick(c);
      await only('gamma.log');
    },
    async confirmedKeepsFile(row) {
      // A's row gets its menu back (instead of the spinner) once the page knows A has ended.
      await items.filter({ hasText: tags.get(a) }).locator('[id="conversation-menu-' + a + '"]')
        .waitFor({ state: 'attached', timeout: 300000 });
      await pick(a);
      assert.equal(await stop.isVisible(), false);
      row.step = 'reload';
      await page.reload();
      await only('alpha.log');
    },
  }, capture, async () => {
    try {
      await removeUploads(page, filesUrl, 'Bearer ' + token, uploads);
    } finally {
      await prepareCleanup(page, base, token, created)();
    }
  }, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.context().setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkAttachSwitch(page, base, token, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
