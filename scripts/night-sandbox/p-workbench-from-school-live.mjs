#!/usr/bin/env node
/**
 * #1983 / #1994 · work handed over from the school side (drill teacher):
 * - a spreadsheet and one sentence go in through the school API, as the sidebar does;
 * - the school's link lands on that very conversation: the sentence, "附件 1 个", the reply;
 * - another teacher with the same conversation id, and an id that does not exist, land on a new chat.
 * One short model turn. The conversation is deleted at the end.
 */
import path from 'node:path';
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { ROOT, schoolApi, shot } from './lib.mjs';
import { prepareCleanup, runChecks, runLive } from './p-workbench-ui-live.mjs';

export const attached = '（附件 1 个）';
const otherTeacher = 'drill.t702';
const nowhere = '00000000-0000-4000-8000-000000000000';
const json = body => ({ headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });

/** Open the workbench the way the school's link does; returns the path it lands on. */
async function land(page, base, call, conversationId) {
  const { ticket } = await call('/pico/web-ticket', json({ conversation_id: conversationId }));
  const url = new URL('/api/auth/edu-sso', base);
  url.searchParams.set('ticket', ticket);
  const landing = await page.goto(url.href, { waitUntil: 'domcontentloaded' });
  assert.ok(landing.ok());
  return new URL(landing.url()).pathname;
}

export async function checkFromSchool(page, base, token, capture, errors, edu) {
  const created = new Set();
  const tag = 'R1983' + randomBytes(3).toString('hex');
  const mine = await schoolApi(edu);
  const home = page.locator('#pico-wb-home-input');
  let id;

  return runChecks({
    async handOver(row) {
      row.step = 'upload';
      const form = new FormData();
      form.append('file', new Blob([readFileSync(path.join(ROOT, 'testdata/pico-ruler/fixtures/r08_scores.xlsx'))]), tag + '.xlsx');
      const file = await mine('/ai/files', { body: form });
      row.step = 'task';
      const { task } = await mine('/pico/tasks', json({
        from: 'sidebar', title: tag, upload_ids: [file.id],
        prompt: tag + ' 请只用纯文本回复一句“收到”，不用读附件，不要生成文件。',
      }));
      id = task.conversation_id;
      created.add(id);
      row.step = 'finish';
      const signal = AbortSignal.timeout(180_000);
      const list = '/pico/tasks?source=mobile&limit=20&conversation_id=' + encodeURIComponent(id);
      for (let status; status !== 'succeeded';) {
        await delay(3000, undefined, { signal });
        const { tasks } = await mine(list, { method: 'GET' });
        status = tasks.find(t => t.id === task.id).latest_run.status;
        assert.ok(!['failed', 'cancelled'].includes(status));
      }
    },
    async landOnIt(row) {
      row.step = 'path';
      assert.equal(await land(page, base, mine, id), '/c/' + id);
      row.step = 'text';
      await page.getByText(attached).first().waitFor();
      assert.ok(await page.getByText(tag + ' 请只用纯文本回复').count());
      await page.locator('.agent-turn .message-content').filter({ hasText: '收到' }).first().waitFor();
    },
    async otherTeacherCannot(row) {
      const theirs = await schoolApi({ ...edu, loginName: otherTeacher });
      const context = await page.context().browser().newContext({ locale: 'zh-CN' });
      try {
        const tab = await context.newPage();
        row.step = 'path';
        assert.equal(await land(tab, base, theirs, id), '/c/new');
        await tab.locator('#pico-wb-home-input').waitFor();
        assert.equal(await tab.getByText(tag).count(), 0);
      } finally {
        await context.close();
      }
    },
    async unknownConversation(row) {
      row.step = 'path';
      assert.equal(await land(page, base, mine, nowhere), '/c/new');
      await home.waitFor();
    },
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(60_000), (page, base, out, token, errors, _state, edu) =>
    checkFromSchool(page, base, token, name => shot(page, path.join(out, name), { allowSmall: true }), errors, edu));
}
