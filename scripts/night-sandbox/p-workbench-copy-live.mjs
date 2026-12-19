#!/usr/bin/env node
/** #1808 · Chinese workbench copy on the drill teacher: empty project folder + settings clear chats. */
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { createProjects, deleteProjects } from './p-workbench-sidebar-live.mjs';
import { prepareCleanupWith, runChecks, runLive } from './p-workbench-ui-live.mjs';

// zh-Hans com_ui_no_project_chats / com_nav_clear_all_chats / com_ui_settings_tab_data.
export const copy = {
  emptyProjectChats: '暂无对话',
  clearChats: '清空全部对话',
  dataTab: '数据与隐私',
  oldEmptyProjectChats: '暂无chats',
  oldClearChats: '清空全部 chats',
};

export async function checkCopy(page, base, token, capture, errors) {
  const ids = new Set();
  const name = 'C1808' + randomBytes(3).toString('hex');
  const sidebar = page.getByTestId('sidebar-task-history');
  const dialog = page.getByRole('dialog');
  return runChecks({
    async emptyProjectChats(row) {
      row.step = 'create';
      await createProjects(page, base, ids, [name]);
      row.step = 'home';
      await page.goto(base + '/c/new');
      await page.locator('#pico-wb-home-input').waitFor();
      row.step = 'folder';
      const search = sidebar.getByRole('textbox', { name: '搜索项目', exact: true });
      await search.or(sidebar.getByRole('button', { name: '项目夹', exact: true, expanded: false })).waitFor();
      if (!(await search.isVisible())) {
        await sidebar.getByRole('button', { name: '项目夹', exact: true }).click();
      }
      await search.fill(name);
      const folder = sidebar.getByRole('button', { name, exact: true });
      await folder.waitFor();
      if ((await folder.getAttribute('aria-expanded')) !== 'true') await folder.click();
      row.step = 'copy';
      await sidebar.getByText(copy.emptyProjectChats, { exact: true }).waitFor();
      assert.equal(await sidebar.getByText(copy.oldEmptyProjectChats, { exact: true }).count(), 0);
    },
    async settingsClearChats(row) {
      row.step = 'settings';
      await page.getByTestId('nav-user').click();
      await page.getByTestId('nav-settings').click();
      await dialog.waitFor();
      row.step = 'data';
      await dialog.getByRole('tab', { name: copy.dataTab, exact: true }).click();
      row.step = 'copy';
      await dialog.getByText(copy.clearChats, { exact: true }).waitFor();
      assert.equal(await dialog.getByText(copy.oldClearChats, { exact: true }).count(), 0);
    },
  }, capture, prepareCleanupWith(page, base, token, ids, deleteProjects), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkCopy(page, base, token, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
