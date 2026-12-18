#!/usr/bin/env node
/**
 * #1756 · drill teacher with at least one earlier chat (B). A file added while
 * a new chat's first turn is still running stays with that chat:
 * - switching to B shows only B's own draft file, coming back shows A's;
 * - a second new chat running at the same time keeps its own file;
 * - after A's first turn ends, A's file is still there on reload.
 * Answer-box (ask_user_question) drafts stay covered by useAutoSave.spec.ts.
 */
import path from 'node:path';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { sendPrompt, shot } from './lib.mjs';
import {
  openChat, openOther, prepareCleanup, runChecks, runLive, successfulSubmission, watchStatuses,
} from './p-workbench-ui-live.mjs';
import { removeUploads, trackUploads, upload } from './p-workbench-composer-live.mjs';

// Long enough that the first turn is still running while files are added and chats switched.
const longTurn = '请写一篇约 3000 字的短文，分十段介绍学校秋季运动会的筹备过程，不要生成文件。';

export async function checkAttachSwitch(page, base, token, capture, errors) {
  const filesUrl = base + '/api/files';
  const uploads = new Map();
  const created = new Set();
  const items = page.getByTestId('sidebar-task-history').getByTestId('convo-item');
  const title = id => items.filter({ has: page.locator('[id="conversation-menu-' + id + '"]') })
    .getByTestId('convo-title');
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
  // the end of the run, so match the path alone; history then returns to it.
  const at = path => url => url.pathname === path;
  const firstTurn = async () => {
    await page.getByTestId('new-chat-button').click();
    await page.waitForURL(at('/c/new'));
    const id = await successfulSubmission(page, () => sendPrompt(page, longTurn), created);
    await stop.waitFor();
    await page.waitForURL(at('/c/' + id));
    return id;
  };
  const back = async id => {
    await page.goBack();
    await page.waitForURL(at('/c/' + id));
  };
  const pick = id => openChat(page, base, id, () => title(id).click(), { statusFor });
  let b;
  let a;
  let c;
  await trackUploads(page, filesUrl, uploads);

  return runChecks({
    async draftB(row) {
      await page.goto(base + '/c/new');
      await page.locator('#pico-wb-home-input').waitFor();
      await openOther(page, base, items, statusFor);
      b = new URL(page.url()).pathname.slice(3);
      assert.equal(await chips.count(), 0);
      row.step = 'beta';
      await upload(page, filesUrl, 'beta.log', uploads);
      await only('beta.log');
    },
    async runningFirstTurn(row) {
      a = await firstTurn();
      row.step = 'alpha';
      await upload(page, filesUrl, 'alpha.log', uploads);
      assert.ok(await stop.isVisible());
      row.step = 'toB';
      await pick(b);
      await only('beta.log');
      row.step = 'backToA';
      await back(a);
      await only('alpha.log');
    },
    async secondFirstTurn(row) {
      c = await firstTurn();
      row.step = 'gamma';
      await upload(page, filesUrl, 'gamma.log', uploads);
      row.bothRunning = await stop.isVisible();
      row.step = 'toA';
      await pick(a);
      await only('alpha.log');
      row.step = 'toC';
      await pick(c);
      await only('gamma.log');
      assert.ok(row.bothRunning);
    },
    async confirmedKeepsFile(row) {
      await pick(a);
      await stop.waitFor({ state: 'hidden', timeout: 300000 });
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
