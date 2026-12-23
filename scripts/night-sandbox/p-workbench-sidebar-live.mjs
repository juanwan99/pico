#!/usr/bin/env node
/** #1685 · workbench sidebar, using the same drill account lock and report as #1733. */
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import {
  deepLinks, historyState, prepareCleanupWith, projects, runChecks, runLive, waitForRoute, watchHistory,
} from './p-workbench-ui-live.mjs';

const sidebar = page => page.getByTestId('sidebar-task-history');
const button = (parent, name) => parent.getByRole('button', { name, exact: true });
export const projectRows = rail => rail.locator('li button[aria-expanded][aria-label]:not([aria-haspopup])');
const search = rail => rail.getByRole('textbox', { name: '搜索项目', exact: true });

export function createdProjectId(name, status, project) {
  assert.equal(status, 201);
  assert.equal(project.name, name);
  assert.ok(project._id);
  return project._id;
}

export async function deleteProjects(request, base, headers, ids) {
  const results = await Promise.allSettled([...ids].map(async id => {
    const response = await request.delete(base + '/api/projects/' + encodeURIComponent(id), { headers });
    assert.ok(response.ok());
    assert.equal((await response.json()).deletedCount, 1);
  }));
  assert.ok(results.every(result => result.status === 'fulfilled'));
}

// Existing projects stay visible when unfiltered. A search must narrow the entire list.
export function checkRows(rows, pair, expected) {
  const actual = expected.length === pair.length ? rows.filter(name => pair.includes(name)) : rows;
  assert.deepEqual(actual, expected);
}

export async function createProjects(page, base, ids, pair) {
  const rail = sidebar(page);
  // While the first GET is pending the section is expanded without a search box.
  await search(rail).or(rail.getByRole('button', { name: '项目夹', exact: true, expanded: false })).waitFor();
  for (const name of pair) {
    await rail.locator('button[aria-label="新建项目"]').click();
    const dialog = page.getByRole('dialog');
    await dialog.getByLabel('项目名称', { exact: true }).fill(name);
    const [response] = await Promise.all([
      page.waitForResponse(res => res.status() === 201 && res.url() === base + '/api/projects' &&
        res.request().method() === 'POST' && res.request().postDataJSON().name === name),
      button(dialog, '创建项目').click(),
    ]);
    const id = createdProjectId(name, response.status(), await response.json());
    ids.add(id);
    await page.waitForURL(base + '/projects/' + id);
    await button(rail, name).waitFor();
  }
}

async function projectControls(page, base, ids, pair, row, capture) {
  row.step = 'create';
  await createProjects(page, base, ids, pair);
  const rail = sidebar(page);
  const rows = projectRows(rail);
  const verify = async expected => checkRows(await rows.allInnerTexts(), pair, expected);
  for (const [label, ascending] of [['名称', pair.toReversed()], ['更新时间', pair]]) {
    row.step = label;
    for (const [direction, order] of [['升序', ascending], ['降序', ascending.toReversed()]]) {
      await rail.getByRole('button', { name: new RegExp('^' + label + '排序') }).click();
      await button(rail, label + '排序（' + direction + '）').waitFor();
      await verify(order);
    }
  }
  row.step = 'filter';
  await search(rail).fill(pair[0]);
  await button(rail, pair[1]).waitFor({ state: 'hidden' });
  await verify([pair[0]]);
  await capture('project-hit.png');
  await search(rail).fill('missing-' + pair[0]);
  await rail.getByRole('status').filter({ hasText: '暂无符合筛选的记录' }).waitFor();
  await verify([]);
  await capture('project-no-match.png');
  row.step = 'clear';
  await button(rail, '清除筛选').last().click();
  await button(rail, pair[1]).waitFor();
  assert.equal(await search(rail).inputValue(), '');
  await verify(pair.toReversed());
}

export async function directories(page, base, capture) {
  const files = deepLinks().find(link => link.path === '/more/files');
  const school = page.getByTestId('sidebar-school-directory').getByTestId('school-files-directory');
  for (let i = 1; i <= 2; i++) {
    await page.getByTestId('nav-files').click();
    await waitForRoute(page, base, files);
    await page.getByTestId('my-files-tree').getByTestId('my-files-root').waitFor();
    assert.ok(!await page.getByTestId('files-directory').getByRole('alert').isVisible());
    assert.ok(!await school.isVisible());
    await capture('files-' + i + '.png');

    await page.getByTestId('nav-school').click();
    await school.locator('section').or(school.getByText('还没有有权的部门')).first().waitFor();
    await waitForRoute(page, base, { path: '/c/new', selector: '[data-testid="sidebar-school-directory"]' });
    assert.ok(!await page.locator(files.selector).isVisible());
    await capture('school-' + i + '.png');
  }
}

// #2000 · the panel says 部门, never 场. Department and document names are data (运动场 is fine), so drop only them.
const ownText = panel => panel.evaluate(el => {
  const copy = el.cloneNode(true);
  copy.querySelectorAll('section > button, section li').forEach(node => node.remove());
  return copy.textContent;
});
const allKinds = [
  { id: 'a', name: '甲', type: 'semi_permanent' }, { id: 'b', name: '乙', type: 'personal' },
  { id: 'c', name: '丙', type: 'temporary' }, { id: 'd', name: '丁', type: 'semi_permanent', followed: true },
];

export async function departmentWords(page, base, row, capture) {
  const url = base + '/api/pico/v1/edu/fields';
  const school = page.getByTestId('sidebar-school-directory').getByTestId('school-files-directory');
  const filter = page.getByRole('dialog', { name: '按列筛选' });
  async function open(fields) {
    await page.getByTestId('nav-files').click();
    await page.getByTestId('my-files-tree').waitFor();
    if (fields) await page.route(url, route => route.fulfill({ json: { fields } }), { times: 1 });
    await Promise.all([page.waitForResponse(res => res.url() === url), page.getByTestId('nav-school').click()]);
    await school.getByPlaceholder('筛部门或文档…', { exact: true }).waitFor();
    await school.locator('section').or(school.getByText('还没有有权的部门', { exact: true })).first().waitFor();
    assert.doesNotMatch(await ownText(school), /场/);
  }
  async function filterWords() {
    await button(school, '筛选').click();
    await filter.getByText('部门类型', { exact: true }).waitFor();
    const words = await filter.locator('legend, label').allInnerTexts();
    assert.ok(words.every(word => !word.includes('场')));
    return words;
  }
  async function closeFilter() {
    await filter.locator(':focus').waitFor(); // Escape is ignored until the popover has taken focus.
    await page.keyboard.press('Escape');
    await filter.waitFor({ state: 'hidden' });
  }
  row.step = 'real departments';
  await open();
  assert.ok((await filterWords()).includes('我的部门'));
  await capture('school-words.png');
  await closeFilter();
  row.step = 'composer materials';
  await page.getByTestId('composer-materials-toggle').click();
  await page.getByText('默认可搜负责的部门 · 未勾选不读正文', { exact: true }).waitFor();
  await page.getByTestId('composer-materials-toggle').click();
  row.step = 'every kind';
  await open(allKinds);
  assert.deepEqual((await filterWords()).toSorted(),
    ['归属', '关注的部门', '我的部门', '部门类型', '长期部门', '我的资料', '临时小组'].toSorted());
  await closeFilter();
  row.step = 'open departments';
  await page.route(/\/v1\/edu\/materials\?field_id=[ab]$/, route => route.fulfill({ json: {
    items: route.request().url().endsWith('b') ? [{ id: 'm', title: '教案', kind: 'material' }] : [],
  } }));
  await school.getByTestId('school-dir-folder-toggle-a').click();
  await school.getByText('这里没有文档', { exact: true }).waitFor();
  await school.getByTestId('school-dir-folder-toggle-b').click();
  await school.getByRole('listitem').filter({ hasText: '教案' }).waitFor();
  assert.doesNotMatch(await ownText(school), /场/);
  await capture('school-words-open.png');
  row.step = 'no departments';
  await open([]);
  assert.equal(await school.locator('section').count(), 0);
  await capture('school-words-empty.png');
}

const unassigned = '/api/convos?projectId=unassigned';

export function emptyAndUnmountChecks(page, base) {
  let cachedAt;
  async function doubleEmpty() {
    await page.getByTestId('new-chat-button').click();
    await sidebar(page).waitFor();
    const folders = url => url.origin === base && url.pathname === '/api/projects' && url.searchParams.has('limit');
    await page.route(folders, route => route.fulfill({ json: { projects: [], nextCursor: null } }));
    await page.route(base + unassigned, route => {
      cachedAt = performance.now();
      return route.fulfill({ json: { conversations: [], nextCursor: null } });
    });
    const readHistory = watchHistory(page, base);
    const [response] = await Promise.all([
      page.waitForResponse(res => folders(new URL(res.url())) && res.request().method() === 'GET'),
      page.reload(),
    ]);
    assert.deepEqual((await response.json()).projects, []);
    await checkEmptyLists(page, await readHistory());
  }
  return { doubleEmpty, unmount: () => unmount(page, base, cachedAt) };
}

async function checkEmptyLists(page, conversations) {
  const rail = sidebar(page);
  const create = button(rail, '新建项目').filter({ hasText: '新建项目' });
  const list = rail.locator('.ReactVirtualized__List');
  // Projects collapse by default when empty. Chats start expanded.
  const toggle = async (name, body, expanded) => {
    const control = button(rail, name);
    await control.click();
    await body.waitFor({ state: expanded ? 'visible' : 'hidden' });
    assert.equal(await control.getAttribute('aria-expanded'), String(expanded));
  };
  await rail.getByRole('button', { name: '项目夹', expanded: false }).waitFor();
  await toggle('项目夹', create, true);
  assert.equal(await projectRows(rail).count(), 0);
  assert.equal(await search(rail).count(), 0);
  await create.click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('项目名称', { exact: true }).waitFor();
  await page.keyboard.press('Escape');
  await dialog.waitFor({ state: 'hidden' });
  await toggle('项目夹', create, false);
  await list.waitFor();
  const loading = list.locator('.animate-pulse');
  await loading.waitFor({ state: 'hidden' });
  assert.equal(historyState(await list.getByTestId('convo-item').count(),
    await loading.isVisible(), conversations), 'empty');
  await toggle('未分组', list, false);
  await toggle('未分组', list, true);
}

const syncPath = '/api/pico/task-conversations/sync';
const focus = page => page.evaluate(() => window.dispatchEvent(new Event('focus')));

export function prepareSidebar(page, base) {
  return page.route(base + syncPath, route => route.fulfill({ json: { created: 0 } }));
}

export async function syncFailure(page, base, errors, pair) {
  const url = base + syncPath;
  const message = 'sidebar-focus-test';
  const handled = msg => msg.type() === 'error' &&
    msg.text().startsWith('Pico task conversation sync failed ') && msg.text().includes(message);
  const resource = msg => msg.type() === 'error' && msg.location().url === url &&
    msg.text().startsWith('Failed to load resource: the server responded with a status of 500 ');

  // pageerror alone misses unhandled rejections when another listener calls preventDefault.
  await page.exposeFunction('reportSidebarRejection', () => errors.push('unhandledrejection'));
  const listen = () => window.addEventListener('unhandledrejection', () => window.reportSidebarRejection());
  await page.addInitScript(listen);
  await page.evaluate(listen);
  await page.route(url, route => route.fulfill({ status: 500, json: { message } }), { times: 1 });
  const start = errors.length;
  await Promise.all([
    page.waitForResponse(res => res.url() === url && res.request().method() === 'POST' && res.status() === 500),
    page.waitForEvent('console', resource),
    page.waitForEvent('console', handled),
    focus(page),
  ]);
  await button(sidebar(page), '项目夹').waitFor();
  for (const name of pair) {
    const project = button(sidebar(page), name);
    assert.ok(await project.isVisible() && await project.isEnabled());
    const original = await project.getAttribute('aria-expanded');
    await project.click();
    assert.equal(await project.getAttribute('aria-expanded'), String(original !== 'true'));
    await project.click();
    assert.equal(await project.getAttribute('aria-expanded'), original);
  }
  await button(sidebar(page), '未分组').waitFor();
  // Only discount the two verified diagnostics for the injected 500. Any other
  // console error, page exception or rejection fails this check and the report.
  assert.deepEqual(errors.slice(start), ['console', 'console']);
  errors.splice(start, 2);
}

export async function unmount(page, base, cachedAt) {
  const url = base + syncPath;
  const release = Promise.withResolvers();
  await page.route(url, async route => {
    await release.promise;
    await route.fulfill({ json: { created: 1 } });
  }, { times: 1 });
  let pending;
  try {
    [pending] = await Promise.all([
      page.waitForRequest(req => req.url() === url && req.method() === 'POST'), focus(page),
    ]);
    // Stay inside AuthLayout but leave Root. Remounting AuthLayout would refresh
    // the session and clear every query. A pending redirect keeps this view open.
    await page.evaluate(() => {
      history.pushState({}, '', '/login/2fa?redirect_to=/c/new');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await sidebar(page).waitFor({ state: 'detached' });
    await page.getByRole('heading', { level: 1 }).waitFor();
  } finally {
    release.resolve();
  }
  const response = await pending.response();
  assert.ok(response?.ok());
  await response.finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));

  // Reuse the same QueryClient. A late invalidation forces a fresh GET on remount
  // even within the 30s staleTime of the unassigned conversation query.
  let reads = 0;
  const count = req => {
    if (req.method() === 'GET' && req.url() === base + unassigned) reads++;
  };
  page.on('request', count);
  try {
    await Promise.all([
      page.waitForResponse(res => res.url() === url && res.request().method() === 'POST'),
      page.evaluate(() => history.back()),
    ]);
    await sidebar(page).locator('.ReactVirtualized__List').waitFor();
    assert.ok(performance.now() - cachedAt < 30_000);
    assert.equal(reads, 0);
  } finally {
    page.off('request', count);
  }
}

// Close each error window after runChecks has also captured that row's screenshot.
export function runSidebarChecks(actions, capture, cleanup, errors) {
  let current;
  const finish = () => {
    if (current && errors.length) {
      current.errors = errors.splice(0);
      current.status = 'FAIL';
    }
  };
  const tracked = Object.fromEntries(Object.entries(actions).map(([name, action]) => [name, row => {
    finish();
    current = row;
    return action(row);
  }]));
  return runChecks(tracked, capture, () => {
    finish();
    return cleanup();
  }, errors);
}

async function checkSidebar(page, base, out, token, errors, interception) {
  await interception;
  const ids = new Set();
  const run = randomUUID();
  const pair = ['Z-' + run, 'A-' + run]; // oldest first, opposite to name order
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  return runSidebarChecks({
    projectControls: row => projectControls(page, base, ids, pair, row, capture),
    syncFailure: () => syncFailure(page, base, errors, pair),
    projects: row => projects(page, row, capture),
    directories: () => directories(page, base, capture),
    departmentWords: row => departmentWords(page, base, row, capture),
    ...emptyAndUnmountChecks(page, base),
  }, capture, prepareCleanupWith(page, base, token, ids, deleteProjects), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(prepareSidebar, checkSidebar);
}
