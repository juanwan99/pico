#!/usr/bin/env node
/** #1733 · one dedicated drill teacher, one browser, one short prompt. */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:net';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { sanitizeHar } from '../pico_deep_eval_browser_lib.mjs';
import {
  ROOT, eduPassword, gotoRetry, loadPlaywright, loginWithEdu, messageInput, shot, writeJson,
} from './lib.mjs';

const usage = 'node scripts/night-sandbox/p-workbench-ui-live.mjs --base-url <工作台地址> --edu-login <drill.*> --edu-school <建校演练校 id> [--out <目录>]';
const homeInput = '#pico-wb-home-input';
const prompt = '只回一个字：好';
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

// #1688: style/pico-workbench.css:3 imports upstream style.css (Tailwind:1–3)
// before these light theme overrides. Values resolved from style/pico-tokens.css.
export const styles = [
  { selector: '#root', property: 'backgroundColor', value: 'rgb(245, 244, 250)' }, // :8, shell :8
  { selector: homeInput, property: 'lineHeight', value: '24.8px' }, // :36, body :105,109
  { selector: homeInput, property: 'color', value: 'rgb(26, 27, 34)' }, // :37, ink :72
  { selector: '.pico-wb-composer', property: 'borderTopColor', value: 'rgba(66, 133, 244, 0.16)' }, // :59
  { selector: homeInput, pseudo: '::placeholder', property: 'color', value: 'rgb(154, 154, 154)' }, // :67 overrides :40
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

// Linux abstract socket: per account across output directories, released on process exit.
export async function acquireAccount(loginName) {
  const lock = createServer();
  await new Promise((resolve, reject) => {
    lock.once('error', error => reject(new Error(error.code === 'EADDRINUSE'
      ? '同一账号正在运行，不能并发。' : '账号锁启动失败。')));
    lock.listen('\0pico-workbench-ui-' + loginName.toLowerCase(), resolve);
  });
  return lock;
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
    checks.push(await record(name, action, capture));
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
  await clickedResponse(page, 'POST', /^\/api\/files$/, () =>
    picker.setFiles({ name: 'workbench.txt', mimeType: 'text/plain', buffer: Buffer.from('Pico') }));
  const chip = form.getByTestId('composer-attached-file');
  await chip.getByText('workbench.txt', { exact: true }).waitFor();
  await chip.locator('.spinner').waitFor({ state: 'hidden' });
  try {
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
    await clickedResponse(page, 'DELETE', /^\/api\/files$/, () =>
      chip.getByRole('button', { name: '移除文件' }).click());
    await chip.waitFor({ state: 'hidden' });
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
      if (link.path === '/c/new') {
        item.step = 'style';
        item.computed = await page.evaluate(rules => rules.map(({ selector, property, pseudo }) =>
          getComputedStyle(document.querySelector(selector), pseudo)[property]), styles);
        assert.ok(matchesStyles(item.computed));
      }
    }, capture);
    row.links.push(result);
  }
  assert.ok(new Set(row.links.map(item => item.path)).size >= 9);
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

async function workbench(page, base, out, token, errors) {
  const created = new Set();
  const streams = new Set();
  page.on('response', response => {
    const url = new URL(response.url());
    if (url.origin === base && response.ok() && url.pathname.startsWith('/api/agents/chat/stream/')) {
      streams.add(response);
    }
  });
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
  let before, current, answer, header;
  const openChat = async id => {
    await byId(id).getByTestId('convo-title').click();
    await page.waitForURL(base + '/c/' + id);
    await page.locator('.message-render').first().waitFor();
  };
  async function openOther() {
    const other = items.filter({ hasNot: menu(current) }).first();
    const id = await other.getByTestId('convo-menu-trigger').getAttribute('id');
    await openChat(id.slice('conversation-menu-'.length));
  }
  async function verifyReturn() {
    await openChat(current);
    await page.locator('.user-turn').filter({ hasText: prompt }).first().waitFor();
    await reply.waitFor();
    assert.equal(await reply.innerText(), answer);
  }

  const actions = {
    async home(row) {
      header = row;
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
        for (const request of unexpected) await trackSubmission(request, created);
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
      const [submission] = await Promise.all([
        page.waitForRequest(req => req.method() === 'POST' && chatPost.test(new URL(req.url()).pathname)),
        page.getByTestId('send-button').click(),
      ]);
      current = await trackSubmission(submission, created);
      row.step = 'stream';
      const stop = page.getByTestId('task-stop-button');
      await stop.waitFor();
      await page.waitForURL(base + '/c/' + current);
      header.chatHeader = await record('header', () =>
        page.getByTestId('chat-header-column').waitFor(), capture);
      row.step = 'finish';
      await reply.waitFor({ timeout: 120000 });
      await stop.waitFor({ state: 'hidden', timeout: 120000 });
      await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor();
      answer = await reply.innerText();
      assert.ok([...streams].some(res => isReplyStream(
        new URL(res.url()).pathname, res.headers()['content-type'], current)));
    },
    async sidebar(row) {
      assert.ok(current);
      await byId(current).locator('[aria-current="page"]').waitFor();
      row.before = before;
      assert.equal(before.status, 'PASS');
      if (before.history === 'empty') {
        assert.equal(await items.count(), 1);
        return;
      }
      await openOther();
      await verifyReturn();
    },
    async reset(row) {
      assert.ok(current);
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
      await verifyReturn();
      await toggle.waitFor();
      assert.ok(!await panel.isVisible());
    },
    projects: row => projects(page, row, capture),
    routes: row => routes(page, base, row, capture),
    async copy(row) {
      row.rawKeyScreens = rawKeys;
      assert.equal(rawKeys.length, 0);
    },
  };
  const result = await runChecks(actions, capture,
    () => deleteCreated(page.request, base, token, created), errors);
  if (header.chatHeader?.status !== 'PASS') {
    header.status = 'FAIL';
    header.step = 'chat-header';
    result.exitCode = 1;
  }
  return result;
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
    console.log(usage + '\n仅演练校，口令从环境变量读取。同一账号不能并发。');
    return 0;
  }
  const base = new URL(values['base-url']).origin;
  const edu = {
    eduBase: 'https://edu.weiyuji.cn', loginName: values['edu-login'], school: values['edu-school'],
  };
  let password, lock;
  try {
    password = eduPassword(edu);
    lock = await acquireAccount(edu.loginName);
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
