#!/usr/bin/env node
/** #1684 · one temporary drill project: workspace tabs, list filter, missing project, delete confirm / failure. */
import assert from 'node:assert/strict';
import { randomBytes, randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { gotoRetry, shot } from './lib.mjs';
import { createProjects, deleteProjects } from './p-workbench-sidebar-live.mjs';
import { prepareCleanupWith, runChecks, runLive } from './p-workbench-ui-live.mjs';

// PicoProjectWorkspace.tsx TABS: label, then what the tab shows for a new, empty project.
export const tabs = {
  dynamic: ['动态', '暂无与你相关的动态。发起任务或发布留言后会出现在此。'],
  plan: ['计划', '点击 + 新建任务；首次保存后自动归入此列'],
  tasks: ['任务', '你的任务是私密的，除非你共享它们', '暂无项目任务'],
  assets: ['资产', '空目录', '项目任务产生文件后会在此汇总'],
};

// zh-Hans com_ui_project_not_found / com_ui_no_projects / com_ui_search_projects; the rest is literal in Projects/.
export const copy = {
  notFound: '未找到项目', noProjects: '还没有项目', search: '搜索项目',
  why: '该项目可能已删除，或当前账号没有访问权限。', back: '返回项目列表', confirm: '确认删除', cancel: '取消',
};

// Chrome logs each failed request once. Discount exactly those; any other error still fails the run.
export async function expectFailedLoads(page, errors, url, status, action) {
  const start = errors.length;
  const prefix = 'Failed to load resource: the server responded with a status of ' + status + ' ';
  let failed = 0;
  const count = msg => {
    if (msg.type() === 'error' && [url].flat().includes(msg.location().url) && msg.text().startsWith(prefix)) failed++;
  };
  page.on('console', count);
  try {
    await action();
  } finally {
    page.off('console', count);
  }
  assert.ok(failed > 0);
  assert.deepEqual(errors.slice(start), Array(failed).fill('console'));
  errors.splice(start, failed);
}

// Browser-side only: the project DELETE answers 500, every other request reaches the server.
export function failDelete(route) {
  if (route.request().method() !== 'DELETE') return route.fallback();
  return route.fulfill({ status: 500, json: { error: 'Error deleting project' } });
}

async function projectChecks(page, base, out, token, errors) {
  const ids = new Set();
  const name = 'P1684-' + randomUUID();
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  const view = page.getByTestId('projects-view');
  const openName = { name: '打开项目 ' + name, exact: true };
  const open = view.getByRole('button', openName);
  const card = view.locator('article').filter({ has: page.getByRole('button', openName) });
  const trash = card.getByRole('button', { name: '删除项目 ' + name, exact: true });
  const confirm = card.getByRole('button', { name: copy.confirm, exact: true });
  const cancel = card.getByRole('button', { name: copy.cancel, exact: true });
  const deleteError = view.getByRole('alert');
  const deletes = [];
  let id, projectUrl;
  page.on('request', request => {
    if (request.method() === 'DELETE' && request.url() === projectUrl) deletes.push(request);
  });
  const openMissing = async projectId => {
    const alert = page.getByRole('alert').filter({ hasText: copy.notFound });
    await expectFailedLoads(page, errors, base + '/api/projects/' + projectId, 404, async () => {
      await gotoRetry(page, base + '/projects/' + projectId);
      await alert.waitFor();
    });
    await alert.getByText(copy.why, { exact: true }).waitFor();
    return alert;
  };

  return runChecks({
    async tabs(row) {
      row.step = 'create';
      await createProjects(page, base, ids, [name]);
      [id] = ids;
      projectUrl = base + '/api/projects/' + id;
      await page.getByRole('heading', { name, exact: true, level: 1 }).waitFor();
      for (const [tab, [label, ...texts]] of Object.entries(tabs)) {
        row.step = tab;
        // The 任务 tab carries the task count; a new project has none.
        const tabName = tab === 'tasks' ? new RegExp('^' + label + '\\s*0$') : label;
        await page.getByRole('button', { name: tabName, exact: true }).click();
        for (const text of texts) await page.getByText(text, { exact: true }).first().waitFor();
        for (const [other, [, ...hidden]] of Object.entries(tabs)) {
          if (other === tab) continue;
          for (const text of hidden) assert.equal(await page.getByText(text, { exact: true }).count(), 0, text);
        }
        await capture('tab-' + tab + '.png');
      }
    },
    async filter(row) {
      assert.ok(id);
      await page.locator('button[aria-label="全部项目"]').click();
      await open.waitFor();
      const query = 'missing-' + name;
      const search = view.getByPlaceholder(copy.search, { exact: true });
      const [response] = await Promise.all([
        page.waitForResponse(res => {
          const { pathname, searchParams } = new URL(res.url());
          return res.request().method() === 'GET' && pathname === '/api/projects' &&
            searchParams.get('search') === query;
        }),
        search.fill(query),
      ]);
      assert.ok(response.ok());
      assert.deepEqual((await response.json()).projects, []);
      const empty = view.getByText(copy.noProjects, { exact: true });
      await empty.waitFor();
      assert.equal(await open.count(), 0);
      await capture('filter-no-match.png');
      row.step = 'clear';
      await search.fill('');
      await open.waitFor();
      assert.ok(!await empty.isVisible());
    },
    async missing(row) {
      const alert = await openMissing(randomBytes(12).toString('hex'));
      await capture('missing.png');
      row.step = 'back';
      await alert.getByRole('button', { name: copy.back, exact: true }).click();
      await page.waitForURL(base + '/projects');
      await view.waitFor();
    },
    async deleteConfirm(row) {
      assert.ok(id);
      const sent = deletes.length;
      await trash.click();
      await confirm.waitFor();
      await cancel.waitFor();
      await capture('delete-confirm.png');
      row.step = 'cancel';
      await cancel.click();
      await trash.waitFor();
      assert.equal(await confirm.count(), 0);
      assert.ok(await open.isVisible());
      assert.equal(deletes.length, sent);
    },
    async deleteFail(row) {
      assert.ok(id);
      const sent = deletes.length;
      const target = url => url.href === projectUrl;
      await page.route(target, failDelete);
      try {
        await trash.click();
        await expectFailedLoads(page, errors, projectUrl, 500, async () => {
          await confirm.click();
          await deleteError.waitFor();
        });
        row.alert = (await deleteError.innerText()).trim();
        assert.ok(row.alert);
        assert.equal(deletes.length, sent + 1);
        assert.ok(await open.isVisible());
        await capture('delete-failed.png');
        row.step = 'cancel';
        await cancel.click();
        await trash.waitFor();
      } finally {
        await page.unroute(target, failDelete);
      }
    },
    async delete(row) {
      assert.ok(id);
      const sent = deletes.length;
      await trash.click();
      await deleteError.waitFor({ state: 'hidden' });
      const [response] = await Promise.all([
        page.waitForResponse(res => res.url() === projectUrl && res.request().method() === 'DELETE'),
        confirm.click(),
      ]);
      assert.equal(response.status(), 200);
      assert.equal((await response.json()).deletedCount, 1);
      ids.delete(id);
      await card.waitFor({ state: 'detached' });
      assert.equal(deletes.length, sent + 1);
      row.step = 'gone';
      await openMissing(id);
    },
  }, capture, prepareCleanupWith(page, base, token, ids, deleteProjects), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), projectChecks);
}
