#!/usr/bin/env node
/**
 * #1815 · rename on a drill teacher, two fresh chats A and B (B open):
 * - rename B from the header: header and sidebar show the new name without a
 *   reload, and it is still there after one;
 * - rename B (the open chat) from the sidebar: the header follows at once;
 * - rename A (not open) from the sidebar: the header keeps B's name;
 * - failed save from the header: toast shows, header and sidebar keep the old name;
 * - blank or unchanged title: no save request, header and sidebar unchanged.
 * The chats are deleted at the end.
 */
import path from 'node:path';
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { sendPrompt, shot } from './lib.mjs';
import { expectFailedLoads } from './p-workbench-projects-live.mjs';
import { prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

// zh-Hans com_ui_rename / com_ui_new_conversation_title / com_ui_rename_failed.
export const copy = { rename: '重命名', input: '新对话标题', failed: '重命名对话失败' };

export const isRenameSave = response => response.request().method() === 'POST' &&
  new URL(response.url()).pathname === '/api/convos/update';

export async function checkRename(page, base, token, capture, errors) {
  const created = new Set();
  const tag = 'R1815' + randomBytes(3).toString('hex');
  const names = {
    header: tag + '顶部改名',
    current: tag + '左栏改当前',
    other: tag + '左栏改另一条',
    failed: tag + '失败名字',
  };
  const home = page.locator('#pico-wb-home-input');
  const header = page.getByTestId('chat-title');
  const sidebar = page.getByTestId('sidebar-task-history');
  let a;
  let b;

  const create = async marker => {
    await page.goto(base + '/c/new');
    await home.waitFor();
    const id = await successfulSubmission(page,
      () => sendPrompt(page, marker + ' 请只用纯文本回复一句“收到”，不要生成文件。'), created);
    await page.waitForURL(base + '/c/' + id);
    await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden', timeout: 180000 });
    return id;
  };
  // Header text is what the teacher sees; 5 s is far past one render after the save answers.
  const headerIs = (text, timeout = 5000) => page.waitForFunction(
    t => document.querySelector('[data-testid="chat-title"]')?.textContent.trim() === t, text, { timeout });
  const sidebarHas = text => sidebar.getByTestId('convo-title').getByText(text, { exact: true }).waitFor();
  const saved = async action => {
    const [response] = await Promise.all([page.waitForResponse(isRenameSave), action()]);
    assert.ok(response.ok());
  };
  const renameInSidebar = async (row, id, next) => {
    row.step = 'menu';
    await page.locator('[id="conversation-menu-' + id + '"]').click();
    await page.getByRole('menuitem', { name: copy.rename, exact: true }).click();
    row.step = 'save';
    const input = page.getByRole('textbox', { name: copy.input, exact: true });
    await input.fill(next);
    await saved(() => input.press('Enter'));
  };

  return runChecks({
    async headerRename(row) {
      row.step = 'createA';
      a = await create(tag + '甲');
      row.step = 'createB';
      b = await create(tag + '乙');
      row.step = 'header';
      await header.click();
      await page.getByTestId('chat-title-input').fill(names.header);
      await saved(() => page.getByTestId('chat-title-input').press('Enter'));
      await headerIs(names.header);
      await sidebarHas(names.header);
      row.step = 'reload';
      await page.reload();
      await headerIs(names.header, 60000);
    },
    async sidebarRenameCurrent(row) {
      await renameInSidebar(row, b, names.current);
      row.step = 'header';
      await headerIs(names.current);
      await sidebarHas(names.current);
    },
    async sidebarRenameOther(row) {
      row.step = 'hover';
      await sidebar.getByTestId('convo-item').filter({ hasText: tag + '甲' }).hover();
      await renameInSidebar(row, a, names.other);
      await sidebarHas(names.other);
      row.step = 'header';
      await page.evaluate(() => new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(resolve))));
      assert.equal((await header.textContent()).trim(), names.current);
      assert.equal(new URL(page.url()).pathname, '/c/' + b);
    },
    async headerRenameFailure(row) {
      row.step = 'route';
      const handler = route => route.request().method() === 'POST'
        ? route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ error: 'forced failure' }),
        })
        : route.continue();
      await page.route('**/api/convos/update', handler);
      try {
        row.step = 'header';
        await header.click();
        await page.getByTestId('chat-title-input').fill(names.failed);
        row.step = 'submit';
        await expectFailedLoads(page, errors, base + '/api/convos/update', 500, async () => {
          await page.getByTestId('chat-title-input').press('Enter');
          await page.getByText(copy.failed, { exact: true }).waitFor();
        });
        row.step = 'toast';
        await headerIs(names.current);
        await sidebarHas(names.current);
      } finally {
        await page.unroute('**/api/convos/update', handler);
      }
    },
    async headerRenameBlankOrSame(row) {
      const saves = [];
      const remember = request => {
        if (request.method() === 'POST' &&
          new URL(request.url()).pathname === '/api/convos/update') saves.push(request.url());
      };
      page.on('request', remember);
      try {
        for (const [step, value] of [['blank', '   '], ['same', names.current]]) {
          row.step = step;
          await header.click();
          await page.getByTestId('chat-title-input').fill(value);
          await page.getByTestId('chat-title-input').press('Enter');
          await page.waitForFunction(() => !document.querySelector('[data-testid="chat-title-input"]'));
          assert.equal((await header.textContent()).trim(), names.current);
        }
        await page.evaluate(() => new Promise(resolve =>
          requestAnimationFrame(() => requestAnimationFrame(resolve))));
        await sidebarHas(names.current);
        assert.deepEqual(saves, []);
      } finally {
        page.off('request', remember);
      }
    },
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkRename(page, base, token, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
