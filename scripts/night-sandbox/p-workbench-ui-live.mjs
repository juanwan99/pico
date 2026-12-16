#!/usr/bin/env node
/** #1733 · one dedicated drill teacher, one browser, one short prompt. */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync, realpathSync } from 'node:fs';
import { createServer } from 'node:net';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { sanitizeHar } from '../pico_deep_eval_browser_lib.mjs';
import {
  ROOT, eduPassword, ensureDir, gotoRetry, loadPlaywright, loginWithEdu, messageInput, observeSse, shot, writeJson,
} from './lib.mjs';

const usage = 'node scripts/night-sandbox/p-workbench-ui-live.mjs --base-url <工作台地址> --edu-login <drill.*> --edu-school <建校演练校 id> [--out <目录>]';
const homeInput = '#pico-wb-home-input';
const prompt = '请按顺序写出十二生肖，用顿号分隔，只写名称。';
export const uploadName = 'workbench.log';
const routesDir = path.join(ROOT, 'apps/librechat/client/src/routes');
const routeFile = name => readFileSync(path.join(routesDir, name), 'utf8');

// Match only teacher pages with a visible, page-specific landmark.
const landmarks = {
  loadChatRoute: homeInput,
  loadSearch: '[data-testid="search-idle-hint"]',
  loadProjectsView: '[data-testid="projects-view"] h1',
  loadAssistantPage: 'header h1:text-is("助理")',
  loadCapabilityHub: 'header h1:text-is("技能与连接器")',
  loadAutomationPage: 'h1:text-is("自动化")',
  loadMoreHub: 'header h1:text-is("更多")',
  loadFilesHub: '[data-testid="sidebar-files-directory"]',
  loadWorkspaceHub: 'header h1:text-is("空间")',
};

export function deepLinks(index = routeFile('index.tsx'), pico = routeFile('picoRoutes.tsx')) {
  const root = index.split('lazy: loadRoot,')[1] ?? '';
  const source = root.replace('...picoWorkbenchRoutes', pico);
  const links = [];
  for (const [, route, loader] of source.matchAll(/path:\s*['"]([^'"]+)['"],\s*lazy:\s*(\w+)/g)) {
    if (landmarks[loader]) {
      links.push({ path: '/' + route.replace(':conversationId?', 'new'), selector: landmarks[loader] });
    }
  }
  return links;
}

export function checkRoute(expected, actual, visible) {
  // FilesHubPage opens the files rail on the landing page.
  return visible && actual === (expected === '/more/files' ? '/c/new' : expected);
}

// style/pico-workbench.css:2–3 imports tokens then upstream style.css:3 (@tailwind utilities).
// AssistantPage.tsx:144,126 applies these equal-specificity utilities over the token defaults.
const badge = '.pico-card .pico-icon-medallion.size-12';
export const styles = [
  { selector: badge, property: 'width', value: '48px' }, // size-12 vs pico-tokens.css:398
  { selector: badge, property: 'height', value: '48px' }, // size-12 vs pico-tokens.css:399
  { selector: '.pico-panel svg.pico-icon', property: 'color', value: 'rgb(90, 93, 107)' }, // ink-2 vs :373
];

export function matchesStyles(values) {
  return styles.every(({ value }, i) => values[i] === value);
}

export function inputBlocked(message, submissions) {
  return submissions === 0 && message ===
    '输入过长（100001 字，上限 100000 字）。请缩短问题后重试；系统不会静默截断后继续执行。';
}

export function historyState(count, loading) {
  assert.ok(!loading);
  return count ? 'existing' : 'empty';
}

export function hasRawKey(text) {
  return /\bcom_[a-z0-9_]+/i.test(text);
}

// Linux abstract sockets release on process exit, including an interrupted run.
async function acquireLock(key, label) {
  const lock = createServer();
  await new Promise((resolve, reject) => {
    lock.once('error', error => reject(new Error(error.code === 'EADDRINUSE'
      ? '同一' + label + '正在运行，不能并发。' : label + '锁启动失败。')));
    lock.listen('\0pico-workbench-ui-' + key, resolve);
  });
  return lock;
}

export async function acquireAccount(loginName, out) {
  ensureDir(out);
  const key = createHash('sha256').update(realpathSync(out)).digest('hex');
  const account = await acquireLock(loginName.toLowerCase(), '账号');
  try {
    const directory = await acquireLock('out-' + key, '输出目录');
    return { close() { directory.close(); account.close(); } };
  } catch (error) {
    account.close();
    throw error;
  }
}

export function cleanReport(report, secrets) {
  return sanitizeHar(report, secrets);
}

// Only fixed step names go into diagnostics. Playwright errors may include URLs and input.
async function record(name, action, capture) {
  const row = { name, status: 'PASS', screenshot: name + '.png' };
  try {
    await action(row);
    delete row.step;
  } catch (error) {
    row.status = 'FAIL';
    row.error = error.name === 'TimeoutError' ? 'timeout' : 'assertion';
  }
  try {
    await capture(row.screenshot);
  } catch (error) {
    row.status = 'FAIL';
    row.screenshot = null;
    row.captureError = error.name === 'TimeoutError' ? 'timeout' : 'capture';
  }
  return row;
}

export async function runChecks(actions, capture, cleanup, errors = []) {
  const checks = [];
  for (const [name, action] of Object.entries(actions)) {
    const row = await record(name, action, capture);
    if (name === 'chatHeader') {
      checks[0].chatHeader = row;
      if (row.status === 'FAIL') checks[0].status = 'FAIL';
    } else {
      checks.push(row);
    }
  }
  const report = { checks };
  try {
    await cleanup?.();
    report.cleanup = 'PASS';
  } catch {
    report.cleanup = 'FAIL';
  }
  if (errors.length) {
    checks[0].errors = errors;
    checks[0].status = 'FAIL';
  }
  for (const row of checks) {
    if (row.rawKeyScreens?.length) row.status = 'FAIL';
  }
  report.exitCode = report.cleanup === 'PASS' && checks.every(row => row.status === 'PASS') ? 0 : 1;
  return report;
}

export async function deleteCreated(request, base, token, ids) {
  const results = await Promise.allSettled([...ids].map(async conversationId => {
    assert.ok(conversationId && conversationId !== 'new');
    const response = await request.delete(base + '/api/convos', {
      headers: { authorization: 'Bearer ' + token },
      data: { arg: { conversationId } },
    });
    assert.ok(response.ok());
    assert.deepEqual((await response.json()).conversationIds, [conversationId]);
  }));
  assert.ok(results.every(result => result.status === 'fulfilled'));
}

async function clickedResponse(page, method, pathname, click) {
  const [response] = await Promise.all([
    page.waitForResponse(res => res.request().method() === method &&
      pathname.test(new URL(res.url()).pathname)),
    click(),
  ]);
  assert.ok(response.ok());
  return response;
}

export async function checkRemoval(fileId, response) {
  assert.ok(fileId);
  assert.deepEqual(response.request().postDataJSON().files.map(file => file.file_id), [fileId]);
  assert.equal(response.status(), 200);
  assert.equal((await response.json()).message, 'Files deleted successfully');
}

async function composer(page, row, capture) {
  const form = page.getByTestId('pico-wb-home-composer');
  const input = await messageInput(page);
  row.step = 'type';
  await input.pressSequentially('Pico');
  assert.equal(await input.inputValue(), 'Pico');
  row.step = 'upload';
  const [picker] = await Promise.all([
    page.waitForEvent('filechooser'), form.getByTestId('composer-plus').click(),
  ]);
  const upload = await clickedResponse(page, 'POST', /^\/api\/files$/, () =>
    picker.setFiles({ name: uploadName, mimeType: 'text/plain', buffer: Buffer.from('Pico') }));
  const chip = form.getByTestId('composer-attached-file');
  try {
    await chip.getByText(uploadName, { exact: true }).waitFor();
    await chip.locator('.spinner').waitFor({ state: 'hidden' });
    row.step = 'paste';
    await input.focus();
    await input.press('End');
    await page.evaluate(() => navigator.clipboard.writeText('纯文本'));
    await input.press('Control+v');
    assert.equal(await input.inputValue(), 'Pico纯文本');
    row.attachment = 'attachment.png';
    await capture(row.attachment);
    row.step = 'remove-file';
  } finally {
    const removed = await clickedResponse(page, 'DELETE', /^\/api\/files$/, () =>
      chip.getByRole('button', { name: '移除文件' }).click());
    await chip.waitFor({ state: 'hidden' });
    const file = upload.headers()['content-type'].startsWith('text/event-stream')
      ? JSON.parse((await upload.text()).match(/^event:data\nid:.*\ndata:(.+)$/m)[1])
      : await upload.json();
    await checkRemoval(file.file_id, removed);
  }

  row.step = 'limit';
  await input.fill('字'.repeat(100001));
  const [message] = await Promise.all([
    page.waitForEvent('dialog').then(async dialog => {
      await dialog.accept();
      return dialog.message();
    }),
    form.getByTestId('send-button').click(),
  ]);
  await input.waitFor();
  assert.ok(inputBlocked(message, row.submissions));
}

async function projects(page, row, capture) {
  await page.locator('button[aria-label="全部项目"]').click();
  const list = page.getByTestId('projects-view');
  const open = list.getByRole('button', { name: /^打开项目 / }).first();
  const empty = list.getByText('还没有项目', { exact: true });
  await open.or(empty).waitFor();
  if (await empty.isVisible()) {
    row.projects = 'empty';
    return;
  }
  row.projects = 'existing';
  row.list = 'project-list.png';
  await capture(row.list);
  const title = (await open.getAttribute('aria-label')).slice('打开项目 '.length);
  await open.click();
  await page.waitForURL(/\/projects\/[^/]+$/);
  await page.getByRole('heading', { name: title, exact: true, level: 1 }).waitFor();
}

async function routes(page, base, row, capture) {
  row.links = [];
  for (const link of deepLinks()) {
    const result = await record('route-' + (row.links.length + 1), async item => {
      item.path = link.path;
      item.step = 'navigate';
      await gotoRetry(page, base + link.path);
      const landmark = page.locator(link.selector);
      await landmark.or(page.getByTestId('login-button')).first().waitFor();
      const url = new URL(page.url());
      assert.ok(url.origin === base && checkRoute(link.path, url.pathname, await landmark.isVisible()));
      if (link.path === '/assistants') {
        item.step = 'style';
        item.computed = await page.evaluate(rules => rules.map(({ selector, property }) =>
          getComputedStyle(document.querySelector(selector))[property]), styles);
        assert.ok(matchesStyles(item.computed));
      }
    }, capture);
    row.links.push(result);
  }
  assert.ok(new Set(row.links.map(item => item.path)).size >= 9);
  assert.ok(row.links.some(item => item.computed));
  assert.ok(row.links.every(item => item.status === 'PASS'));
}

const chatPost = /^\/api\/agents\/chat(?:\/[^/]+)?$/;

export function newChatId(request, response) {
  // agents/request.js only allocates a conversation for a fresh submission.
  assert.ok(!request.conversationId || request.conversationId === 'new');
  assert.ok(response.conversationId && response.conversationId !== 'new');
  return response.conversationId;
}

export async function trackSubmission(request, created) {
  const response = await request.response();
  assert.ok(response?.ok());
  const id = newChatId(request.postDataJSON(), await response.json());
  created.add(id);
  return id;
}

export function isReplyStream(pathname, type, conversationId) {
  return pathname === '/api/agents/chat/stream/' + conversationId && /^text\/event-stream\b/.test(type);
}

export async function successfulSubmission(page, click, created) {
  let id;
  const isPost = req => req.method() === 'POST' && chatPost.test(new URL(req.url()).pathname);
  const remember = req => {
    if (isPost(req)) id ??= req.postDataJSON().clientRequestId;
  };
  page.on('request', remember);
  try {
    const [res] = await Promise.all([
      page.waitForResponse(res => id && res.ok() && isPost(res.request()) &&
        res.request().postDataJSON().clientRequestId === id, { timeout: 150000 }),
      click(),
    ]);
    return await trackSubmission(res.request(), created);
  } finally {
    page.off('request', remember);
  }
}

export function streamed(events, partial, answer) {
  const end = events.findIndex(event => event.final === true);
  return !!partial && partial !== answer && answer.startsWith(partial) && end > 0 &&
    events.slice(0, end).some(event => event.event === 'on_message_delta' &&
      [event.data?.delta?.content].flat().some(part => part?.type === 'text' && part.text));
}

export function messagesReplaced(previous, ids = Array.from(
  document.querySelectorAll('.message-render'), node => node.id,
)) {
  return ids.length > 0 && ids.every(id => id && !previous.includes(id));
}

async function workbench(page, base, out, token, errors) {
  const created = new Set();
  const rawKeys = [];
  const capture = async filename => {
    const text = await page.evaluate(() => [
      document.body.innerText,
      ...Array.from(document.querySelectorAll('[placeholder]:placeholder-shown'), el => el.placeholder),
    ].join('\n'));
    if (hasRawKey(text)) rawKeys.push(filename);
    await shot(page, path.join(out, filename), { allowSmall: true });
  };
  const sidebar = page.getByTestId('sidebar-task-history');
  const list = sidebar.locator('.ReactVirtualized__List');
  const items = list.getByTestId('convo-item');
  const menu = id => page.locator('[id="conversation-menu-' + id + '"]');
  const byId = id => items.filter({ has: menu(id) });
  const panel = page.getByTestId('result-panel');
  const toggle = page.getByTestId('result-panel-toggle');
  const reply = page.locator('.agent-turn .message-content').filter({ hasText: /\S/ }).last();
  let before, current;
  const messageIds = () => page.locator('.message-render').evaluateAll(nodes => nodes.map(n => n.id));
  async function baseline() {
    await page.locator('.user-turn').filter({ hasText: prompt }).first().waitFor();
    return { ids: await messageIds(), answers: await page.locator('.agent-turn .message-content').allInnerTexts() };
  }
  const openChat = async id => {
    const previous = await messageIds();
    await byId(id).getByTestId('convo-title').click();
    await page.waitForURL(base + '/c/' + id);
    await page.waitForFunction(messagesReplaced, previous);
  };
  async function openOther() {
    const other = items.filter({ hasNot: menu(current) }).first();
    const id = await other.getByTestId('convo-menu-trigger').getAttribute('id');
    await openChat(id.slice('conversation-menu-'.length));
  }
  async function verifyReturn(original) {
    await openChat(current);
    assert.deepEqual(await baseline(), original);
  }

  const actions = {
    async home() {
      await page.locator(homeInput).waitFor();
      assert.equal(new URL(page.url()).pathname, '/c/new');
      await page.locator('.pico-wb-landing h1').filter({ hasText: 'Pico，我帮你' }).waitFor();
      await page.getByTestId('new-chat-button').waitFor();
    },
    async composer(row) {
      const unexpected = [];
      row.submissions = 0;
      const count = request => {
        if (request.method() === 'POST' && chatPost.test(new URL(request.url()).pathname)) {
          row.submissions = unexpected.push(request);
        }
      };
      page.on('request', count);
      try {
        await composer(page, row, capture);
      } finally {
        page.off('request', count);
        const attempts = await Promise.allSettled(unexpected.map(req => trackSubmission(req, created)));
        assert.ok(attempts.every(result => result.status === 'fulfilled'));
      }
    },
    async stream(row) {
      before = await record('history-before', async snapshot => {
        await list.waitFor();
        const loading = list.locator('.animate-pulse');
        await loading.waitFor({ state: 'hidden' });
        snapshot.history = historyState(await items.count(), await loading.isVisible());
      }, capture);
      row.step = 'send';
      await page.getByTestId('new-chat-button').click();
      await page.locator(homeInput).fill(prompt);
      const monitor = await observeSse(page, base);
      let first;
      try {
        // Start before clicking: a short reply can finish before Playwright reads the POST body.
        first = await page.evaluateHandle(() => {
          let partial = '';
          const observer = new MutationObserver(() => {
            const stop = document.querySelector('[data-testid="stop-generation-button"]');
            const text = document.querySelector('.agent-turn .message-content');
            if (stop?.checkVisibility() && text?.checkVisibility()) partial = text.innerText.trim();
            if (partial) observer.disconnect();
          });
          observer.observe(document.body, { childList: true, characterData: true, subtree: true });
          return { read: () => partial, close: () => observer.disconnect() };
        });
        current = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
        row.step = 'stream';
        await page.waitForURL(base + '/c/' + current);
        await reply.waitFor({ timeout: 120000 });
        row.step = 'finish';
        await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden', timeout: 120000 });
        await page.getByTestId('task-stop-button').waitFor({ state: 'hidden' });
        await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor();
        const events = await monitor.events((url, type) => isReplyStream(url, type, current));
        assert.ok(streamed(events, await first.evaluate(value => value.read()), (await reply.innerText()).trim()));
      } finally {
        await Promise.all([monitor.close(), first?.evaluate(value => value.close())]);
      }
    },
    chatHeader: () => page.getByTestId('chat-header-column').waitFor(),
    async sidebar(row) {
      assert.ok(current);
      await byId(current).locator('[aria-current="page"]').waitFor();
      row.before = before;
      assert.equal(before.status, 'PASS');
      if (before.history === 'empty') {
        assert.equal(await items.count(), 1);
        return;
      }
      const original = await baseline();
      await openOther();
      await verifyReturn(original);
    },
    async reset(row) {
      assert.ok(current);
      const original = await baseline();
      // A may have artifacts which auto-open its own rail. B is our plain-text chat.
      if (before.history === 'empty') {
        row.step = 'copy';
        await menu(current).click();
        const response = await clickedResponse(page, 'POST', /^\/api\/convos\/duplicate$/, () =>
          page.getByRole('menuitem', { name: '复制', exact: true }).click());
        const { conversation } = await response.json();
        const id = conversation.conversationId;
        assert.ok(id && id !== current);
        created.add(id);
        await page.waitForURL(base + '/c/' + id);
        await page.waitForFunction(messagesReplaced, original.ids);
        await byId(id).locator('[aria-current="page"]').waitFor();
      } else {
        await openOther();
      }
      row.step = 'open';
      await page.locator('.message-render').first().waitFor();
      if (await panel.isVisible()) await page.getByTestId('result-panel-close').click();
      await toggle.click();
      await panel.waitFor();
      row.expanded = 'expanded.png';
      await capture(row.expanded);
      row.step = 'reset';
      await verifyReturn(original);
      await toggle.waitFor();
      assert.ok(!await panel.isVisible());
    },
    projects: row => projects(page, row, capture),
    routes: row => routes(page, base, row, capture),
    async copy(row) {
      row.rawKeyScreens = rawKeys;
    },
  };
  return runChecks(actions, capture,
    () => deleteCreated(page.request, base, token, created), errors);
}

async function main() {
  const { values } = parseArgs({ options: {
    'base-url': { type: 'string' },
    'edu-login': { type: 'string' },
    'edu-school': { type: 'string' },
    out: { type: 'string', default: path.join(ROOT, '.gpt-out/workbench-ui-live') },
    help: { type: 'boolean' },
  } });
  if (values.help) {
    console.log(usage + '\n仅演练校，口令从环境变量读取。同一账号或同一输出目录不能并发。');
    return 0;
  }
  const base = new URL(values['base-url']).origin;
  const edu = {
    eduBase: 'https://edu.weiyuji.cn', loginName: values['edu-login'], school: values['edu-school'],
  };
  let password, lock;
  try {
    password = eduPassword(edu);
    lock = await acquireAccount(edu.loginName, values.out);
  } catch (error) {
    console.error(error.message);
    return 1;
  }
  let browser, token;
  let stage = 'browser';
  try {
    const { chromium } = loadPlaywright();
    browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
    const page = await browser.newPage({
      viewport: { width: 1440, height: 960 }, locale: 'zh-CN', colorScheme: 'light',
      permissions: ['clipboard-read', 'clipboard-write'],
    });
    const errors = [];
    page.on('pageerror', () => errors.push('pageerror'));
    page.on('console', msg => {
      if (msg.type() === 'error') errors.push('console');
    });
    stage = 'login';
    token = await loginWithEdu(page, base, edu);
    stage = 'checks';
    const report = await workbench(page, base, values.out, token, errors);
    stage = 'report';
    writeJson(path.join(values.out, 'REPORT.json'), cleanReport(report, [password, token]));
    const passed = report.checks.filter(row => row.status === 'PASS').length;
    console.log(passed + '/8 ' + (report.exitCode ? 'FAIL' : 'PASS'));
    return report.exitCode;
  } catch {
    if (stage !== 'report') writeJson(path.join(values.out, 'REPORT.json'), { stage, exitCode: 1 });
    console.error('FAIL ' + stage);
    return 1;
  } finally {
    lock.close();
    await browser?.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().then(status => { process.exitCode = status; }).catch(() => {
    console.error('FAIL ' + usage);
    process.exitCode = 1;
  });
}
