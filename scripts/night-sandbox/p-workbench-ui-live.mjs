#!/usr/bin/env node
/** #1733 · one dedicated drill teacher, one browser, one short prompt. */
import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import { readFileSync, realpathSync } from 'node:fs';
import { createServer } from 'node:net';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';
import { sanitizeHar } from '../pico_deep_eval_browser_lib.mjs';
import {
  ROOT, createAuthSync, eduPassword, ensureDir, gotoRetry, loadPlaywright, loginWithEdu, messageInput, observeSse, shot, writeJson,
} from './lib.mjs';

const homeInput = '#pico-wb-home-input';
const prompt = '请按顺序写出十二生肖，用顿号分隔，只写名称。';
export const uploadName = 'workbench.log';
const clientDir = path.join(ROOT, 'apps/librechat/client/src');
const routeFile = name => readFileSync(path.join(clientDir, 'routes', name), 'utf8');

// Upstream teacher pages under the root route, each with a visible, page-specific landmark.
const upstreamLandmarks = {
  loadChatRoute: homeInput,
  loadSearch: '[data-testid="search-idle-hint"]',
  loadProjectsView: '[data-testid="projects-view"] h1',
};

// WorkbenchShell.tsx:47-51: title h1 and subtitle p in the shell header.
const shell = '[data-testid="workbench-shell"] ';
const shellText = (tag, text) => shell + tag + ':text-is(' + JSON.stringify(text) + ')';

// Every lazy route in picoRoutes.tsx needs one; an array passes only when every part is visible.
export const landmarks = {
  loadAssistantPage: 'header h1:text-is("助理")',
  loadCapabilityHub: 'header h1:text-is("技能与连接器")',
  // ConnectorDetailPage.tsx:89 titles the shell with the connector name; resolveLink fills it in.
  loadConnectorDetail: ({ name }) => [shellText('header h1', name), shellText('header p', '连接器')],
  // SkillsView.tsx:60-71 without :skillId; zh-Hans com_ui_skill_no_selection.
  loadSkillsView: 'p:text-is("选择一个技能")',
  loadAutomationPage: 'h1:text-is("自动化")',
  loadMoreHub: 'header h1:text-is("更多")',
  // GatewayAdminPage.tsx:283-288: what a teacher sees, never the owner panel.
  loadGatewayAdmin: [shellText('header h1', '网关管理'), shellText('p', '这页只给所有者，老师账号看不见内容。')],
  loadFilesHub: '[data-testid="sidebar-files-directory"]',
  loadWorkspaceHub: 'header h1:text-is("空间")',
};

const linksIn = (source, marks) => Array.from(source.matchAll(/path:\s*['"]([^'"]+)['"],\s*lazy:\s*(\w+)/g))
  .filter(([, , loader]) => marks[loader])
  .map(([, route, loader]) => ({
    path: '/' + route.replace(':conversationId?', 'new'), selector: marks[loader], loader,
  }));

function splitRoutes(index, pico) {
  const root = index.split('lazy: loadRoot,')[1] ?? '';
  const mounted = root.includes('...picoWorkbenchRoutes');
  return { upstream: root.replace('...picoWorkbenchRoutes', ''), workbench: mounted ? linksIn(pico, landmarks) : [] };
}

export function deepLinks(index = routeFile('index.tsx'), pico = routeFile('picoRoutes.tsx')) {
  const { upstream, workbench } = splitRoutes(index, pico);
  return [...linksIn(upstream, upstreamLandmarks), ...workbench];
}

// Each lazy route in picoRoutes.tsx that produced no deep link, one route at a time.
export function missingLandmarks(index = routeFile('index.tsx'), pico = routeFile('picoRoutes.tsx')) {
  const linked = splitRoutes(index, pico).workbench.map(link => link.loader);
  return Array.from(pico.matchAll(/\blazy:\s*(\w+)/g), ([, loader]) => loader).filter(loader => {
    const at = linked.indexOf(loader);
    if (at >= 0) linked.splice(at, 1);
    return at < 0;
  });
}

// The connectors tab has no list API: CapabilityHubPage.tsx:25 renders this constant for every school.
export function connectorList(source = readFileSync(
  path.join(clientDir, 'components/Workbench/CapabilityHubPage.tsx'), 'utf8')) {
  const list = source.split('const CONNECTORS = [')[1]?.split('\n];')[0] ?? '';
  return Array.from(list.matchAll(/\bid:\s*'([^']+)',\s*name:\s*'([^']+)'/g), ([, id, name]) => ({ id, name }));
}

export const noConnector = '演练校没有连接器，无法覆盖详情页';

export function resolveLink(link, connectors, row = {}) {
  if (!link.path.includes(':connectorId')) return link;
  const [connector] = connectors;
  if (!connector) {
    row.reason = noConnector;
    assert.fail(noConnector);
  }
  return {
    ...link,
    path: link.path.replace(':connectorId', encodeURIComponent(connector.id)),
    selector: link.selector(connector),
  };
}

export function checkRoute(expected, actual, visible) {
  // FilesHubPage opens the files rail on the landing page.
  return visible && actual === (expected === '/more/files' ? '/c/new' : expected);
}

// style/pico-workbench.css, after style.css:3 utilities on the light landing page.
const composerSelector = 'html:not(.dark) .pico-wb-composer';
export const styles = [
  // :51 over flex-1
  { selector: '.pico-wb-stage > .pico-wb-landing-fill', property: 'flexBasis', value: 'auto' },
  // :59 over border-[color:var(--pico-line)]
  { selector: composerSelector, property: 'borderTopColor', value: 'rgba(66, 133, 244, 0.16)' },
  // :67 over :40 and placeholder:text-*
  { selector: composerSelector + ' textarea', pseudo: '::placeholder', property: 'color', value: 'rgb(154, 154, 154)' },
];

export async function checkStyles(page, row) {
  const result = await page.evaluate(rules => {
    const css = Array.from(document.styleSheets)
      .filter(sheet => !sheet.href || new URL(sheet.href).origin === location.origin)
      .flatMap(sheet => Array.from(sheet.cssRules));
    // style.css:2650 and pico-workbench.css:206 have identical specificity.
    // Check source order too: !important can mask a misplaced composer rule.
    const matches = (rule, selector) => rule.selectorText?.split(', ').includes(selector);
    const progress = rule => matches(rule, '.progress-text-wrapper');
    const upstream = css.findIndex(rule => progress(rule) && rule.style.lineHeight);
    const ordered = rules.map(({ selector, pseudo = '', property }) =>
      upstream >= 0 && css.findLastIndex(rule => matches(rule, selector + pseudo) &&
        rule.style[property]) > upstream);
    const computed = rules.map(({ selector, pseudo, property }) =>
      getComputedStyle(document.querySelector(selector), pseudo)[property]);
    return { computed, ordered, progress: css.findLast(progress)?.style.fontSize };
  }, styles);
  Object.assign(row, result);
  assert.ok(matchesStyles(row.computed) && row.ordered.every(Boolean));
  assert.equal(row.progress, '0.875em');
}

export function matchesStyles(values) {
  return styles.every(({ value }, i) => values[i] === value);
}

export function inputBlocked(message, submissions) {
  return submissions === 0 && message ===
    '输入过长（100001 字，上限 100000 字）。请缩短问题后重试；系统不会静默截断后继续执行。';
}

// The sidebar can fetch its first page before loginWithEdu returns.
export function watchHistory(page, base) {
  const matches = res => res.request().method() === 'GET' &&
    res.url() === base + '/api/convos?projectId=unassigned';
  let response;
  const remember = res => {
    if (matches(res)) response = res;
  };
  page.on('response', remember);
  return async () => {
    page.off('response', remember);
    const initial = response ?? await page.waitForResponse(matches);
    assert.ok(initial.ok());
    return (await initial.json()).conversations;
  };
}

export function historyState(count, loading, conversations) {
  assert.ok(!loading);
  assert.ok(Array.isArray(conversations));
  // ReactVirtualized mounts only a window of the loaded conversations.
  const empty = conversations.length === 0;
  assert.equal(count === 0, empty);
  return empty ? 'empty' : 'existing';
}

const rawKey = /\bcom_[a-z0-9_]+/i;
export function hasRawKey(text) {
  return rawKey.test(text);
}

export async function watchPopups(page, copy) {
  copy.rawPopupKeys = [];
  await page.exposeFunction('recordPopupKey', key => {
    if (!copy.rawPopupKeys.includes(key)) copy.rawPopupKeys.push(key);
  });
  const observe = source => {
    const keys = new RegExp(source, 'gi');
    const seen = new Set();
    const scan = () => {
      if (!document.body) return;
      const text = [document.body.innerText];
      for (const el of document.querySelectorAll('[title], [aria-label], :placeholder-shown')) {
        if (!el.checkVisibility({ visibilityProperty: true })) continue;
        text.push(el.getAttribute('title'), el.getAttribute('aria-label'));
        if (el.matches(':placeholder-shown')) text.push(el.placeholder);
      }
      for (const key of text.join('\n').match(keys) ?? []) {
        if (!seen.has(key)) window.recordPopupKey(key);
        seen.add(key);
      }
    };
    new MutationObserver(scan).observe(document, {
      childList: true, characterData: true, subtree: true,
      attributeFilter: ['title', 'aria-label', 'placeholder', 'hidden', 'class', 'style'],
    });
    scan();
  };
  await page.addInitScript(observe, rawKey.source);
  await page.evaluate(observe, rawKey.source);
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
    if (row.rawKeyScreens?.length || row.rawPopupKeys?.length) row.status = 'FAIL';
  }
  report.exitCode = report.cleanup === 'PASS' && checks.every(row => row.status === 'PASS') ? 0 : 1;
  return report;
}

export function prepareCleanup(page, base, token, ids) {
  return prepareCleanupWith(page, base, token, ids, deleteCreated);
}

// Share the existing cleanup session with checks that create projects instead of chats.
export function prepareCleanupWith(page, base, token, ids, remove) {
  const initial = 'Bearer ' + token;
  const headers = { authorization: initial };
  const auth = createAuthSync(page, base, headers);
  return async () => {
    try {
      if (ids.size) await auth.refreshHeaders(initial);
      await remove(page.request, base, headers, ids);
    } finally {
      auth.dispose();
    }
  };
}

export async function deleteCreated(request, base, headers, ids) {
  const get = async url => {
    const response = await request.get(base + url, { headers });
    assert.ok(response.ok());
    return response.json();
  };
  const results = await Promise.allSettled([...ids].map(async conversationId => {
    assert.ok(conversationId && conversationId !== 'new');
    // Cancel at the task, not /chat/abort: that route can select a different
    // active chat and marks the job inactive before BaseClient finishes saving.
    const signal = AbortSignal.timeout(120000);
    let cancelled = false;
    for (;;) {
      const { active } = await get('/api/agents/chat/status/' + conversationId);
      if (active === false) break;
      assert.equal(active, true);
      if (!cancelled) {
        const { tasks } = await get('/api/pico/v1/tasks?conversation_id=' + conversationId);
        for (const task of tasks) {
          assert.equal(task.conversation_id, conversationId);
          const url = base + '/api/pico/v1/tasks/' + task.id + '/cancel-active';
          const stop = await request.post(url, { headers });
          assert.ok(stop.ok());
          cancelled = true;
        }
      }
      await delay(250, undefined, { signal });
    }
    const response = await request.delete(base + '/api/convos', {
      headers,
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

export async function projects(page, row, capture) {
  // ProjectsSection uses the same endpoint with limit=25. ProjectsView omits limit.
  const [response] = await Promise.all([
    page.waitForResponse(res => {
      const { pathname, searchParams } = new URL(res.url());
      return res.request().method() === 'GET' && pathname === '/api/projects' &&
        searchParams.get('sortBy') === 'lastConversationAt' && !searchParams.has('limit');
    }),
    page.locator('button[aria-label="全部项目"]').click(),
  ]);
  assert.ok(response.ok());
  const list = page.getByTestId('projects-view');
  const open = list.getByRole('button', { name: /^打开项目 / }).first();
  const empty = list.getByText('还没有项目', { exact: true });
  await open.or(empty).waitFor();
  if (await empty.isVisible()) {
    assert.deepEqual((await response.json()).projects, []);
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

export async function waitForRoute(page, base, link) {
  const marks = [link.selector].flat().map(selector => page.locator(selector));
  const [landmark] = marks;
  for (const mark of marks) await mark.or(page.getByTestId('login-button')).first().waitFor();
  if (link.path === '/more/files' && await landmark.isVisible()) {
    await page.waitForURL(base + '/c/new');
    await landmark.waitFor();
  }
  const visible = (await Promise.all(marks.map(mark => mark.isVisible()))).every(Boolean);
  const url = new URL(page.url());
  assert.ok(url.origin === base && checkRoute(link.path, url.pathname, visible));
}

// #1819: isolate the injected responses to one visit before the real deep links.
export async function syncLifecycle(page, base, errors, row) {
  const url = base + '/api/pico/task-conversations/sync';
  const history = base + '/api/convos?projectId=unassigned';
  const post = req => req.method() === 'POST' && req.url() === url;
  const items = page.getByTestId('sidebar-task-history').getByTestId('convo-item');
  const title = n => '同步检查 ' + n;
  let reads = 0;
  const list = route => route.fulfill({ json: {
    conversations: [{ conversationId: randomUUID(), title: title(++reads) }], nextCursor: null,
  } });
  const message = 'task-sync-test';
  let step = 'mount', created = 0;
  const sync = async route => {
    if (step === 'offline') return route.abort('internetdisconnected');
    if (step === '500' || step === 'partial') {
      return route.fulfill({ status: 500, json: { message, created } });
    }
    // Only the app can abort this pending POST. A missing listener gets a normal response.
    if (step === 'pagehide') {
      await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent('pagehide')));
    }
    return route.fulfill({ json: { created } });
  };
  await page.route(url, sync);
  await page.route(history, list);
  let rum;
  try {
    row.step = step;
    await Promise.all([
      page.waitForResponse(res => post(res.request()) && res.ok()),
      gotoRetry(page, base + '/c/new'),
    ]);
    await items.filter({ hasText: title(1) }).waitFor();
    // Count the synthetic failures locally, forwarding unrelated events as usual.
    rum = await page.evaluateHandle(() => {
      let push = window.__lcRumPush;
      let count = 0;
      const intercept = (type, attributes) => {
        if (type === 'pico-task-conversation-sync-error') count++;
        else push(type, attributes);
      };
      // useRum can replace the emitter as config and user data arrive after the list.
      Object.defineProperty(window, '__lcRumPush', {
        configurable: true,
        get: () => intercept,
        set(next) { push = next; },
      });
      return {
        count: () => count,
        restore() {
          Object.defineProperty(window, '__lcRumPush', { value: push, writable: true });
        },
      };
    });
    for ([step, created] of [
      ['offline', 0], ['500', 0], ['partial', 1], ['pagehide', 0], ['empty', 0], ['success', 1],
    ]) {
      row.step = step;
      const before = await rum.evaluate(r => r.count());
      const previous = reads;
      const start = errors.length;
      const offline = step === 'offline';
      const failed = offline || step === '500' || step === 'partial';
      const resource = offline ? 'net::ERR_INTERNET_DISCONNECTED' : 'the server responded with a status of 500 ';
      const diagnostics = failed ? [
        page.waitForEvent('console', msg => msg.type() === 'error' && msg.location().url === url &&
          msg.text().startsWith('Failed to load resource: ' + resource)),
        page.waitForEvent('console', msg => msg.type() === 'error' &&
          msg.text().startsWith('Pico task conversation sync failed ') &&
          msg.text().includes(offline ? 'TypeError: Failed to fetch' : message)),
      ] : [];
      const [request] = await Promise.all([
        page.waitForRequest(post), ...diagnostics,
        page.evaluate(() => window.dispatchEvent(new Event('focus'))),
      ]);
      const response = await request.response();
      if (step === 'pagehide' || offline) {
        assert.equal(request.failure()?.errorText, offline ? resource : 'net::ERR_ABORTED');
      } else {
        assert.equal(response.status(), failed ? 500 : 200);
        await response.finished();
      }
      if (created) await items.filter({ hasText: title(previous + 1) }).waitFor();
      await afterPaint(page);
      assert.equal(await rum.evaluate(r => r.count()) - before, Number(failed));
      assert.equal(reads - previous, Number(created > 0));
      // Only discount the verified pair. Preserve earlier errors for the home check.
      assert.deepEqual(errors.slice(start), failed ? ['console', 'console'] : []);
      if (failed) errors.splice(start, 2);
    }
  } finally {
    await page.unroute(url, sync);
    await page.unroute(history, list);
    await rum?.evaluate(r => r.restore());
  }
}

async function routes(page, base, row, capture, errors) {
  row.sync = await record('task-sync', item => syncLifecycle(page, base, errors, item), capture);
  row.links = [];
  const connectors = connectorList();
  for (const template of deepLinks()) {
    const result = await record('route-' + (row.links.length + 1), async item => {
      item.path = template.path;
      item.step = 'resolve';
      const link = resolveLink(template, connectors, item);
      item.path = link.path;
      item.step = 'navigate';
      await gotoRetry(page, base + link.path);
      await waitForRoute(page, base, link);
      if (link.path === '/c/new') {
        item.step = 'style';
        await checkStyles(page, item);
      }
    }, capture);
    row.links.push(result);
  }
  row.missing = missingLandmarks();
  assert.deepEqual(row.missing, []);
  assert.ok(row.links.some(item => item.computed));
  assert.ok(row.links.every(item => item.status === 'PASS'));
  assert.equal(row.sync.status, 'PASS');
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

export function watchReply(page) {
  return page.evaluateHandle(() => {
    let sawStop = false;
    const observer = new MutationObserver(() => {
      sawStop = !!document.querySelector('[data-testid="stop-generation-button"]')
        ?.checkVisibility({ visibilityProperty: true });
      if (sawStop) observer.disconnect();
    });
    observer.observe(document.body, {
      childList: true, subtree: true, attributeFilter: ['class'],
    });
    return { read: () => sawStop, close: () => observer.disconnect() };
  });
}

export function streamed(events, sawStop, answer) {
  const end = events.findIndex(event => event.final === true);
  return sawStop && !!answer.trim() && end > 0 &&
    events[end].aborted !== true && events[end].responseMessage?.unfinished !== true &&
    events.slice(0, end).some(event => event.event === 'on_message_delta' &&
      [event.data?.delta?.content].flat().some(part => part?.type === 'text' && part.text));
}

export function messagesReplaced(previous, ids = Array.from(
  document.querySelectorAll('.message-render'), node => node.id,
)) {
  return ids.length > 0 && ids.every(id => id && !previous.includes(id));
}

const messageIds = page => page.locator('.message-render').evaluateAll(nodes => nodes.map(n => n.id));

// useStreamStatus can reuse its last result across sidebar and reset. A refetch
// supersedes that result as soon as it starts, even before its headers arrive.
export function watchStatuses(page, base) {
  const prefix = base + '/api/agents/chat/status/';
  const requests = new Map();
  page.on('request', request => {
    if (request.url().startsWith(prefix)) requests.set(request.url(), request);
  });
  return async id => {
    const url = prefix + id;
    const request = requests.get(url) ?? await page.waitForRequest(url);
    const status = await request.response();
    assert.ok(status?.ok());
    return status.json();
  };
}

async function checkRenderedMessages(page, previous, messages, statusFor, id) {
  await page.waitForFunction(messagesReplaced, previous);
  const rendered = await messageIds(page);
  const target = new Set(messages.map(message => message.messageId));
  // Only a live history turn can supply IDs outside the refreshed message list.
  if (statusFor && rendered.some(messageId => !target.has(messageId))) {
    const { active, resumeState } = await statusFor(id);
    if (active && resumeState) {
      const userId = resumeState.userMessage?.messageId;
      if (userId) {
        target.add(userId);
        // The resumed client can keep the optimistic `${userId}_` placeholder
        // until the server's response id sync replaces it.
        target.add(`${userId}_`);
      }
      target.add(resumeState.responseMessageId);
    }
  }
  assert.ok(rendered.length && rendered.every(messageId => target.has(messageId)));
}

async function baseline(page) {
  await page.locator('.user-turn').filter({ hasText: prompt }).first().waitFor();
  return { ids: await messageIds(page), answers: await page.locator('.agent-turn .message-content').allInnerTexts() };
}

export async function openOther(page, base, items, statusFor) {
  // Pin the actual title: the first non-current row changes after the click.
  const title = await items.filter({ hasNot: page.locator('[aria-current="page"]') })
    .getByTestId('convo-title').first().elementHandle();
  const id = await title.evaluate(node => node.closest('[data-testid="convo-item"]')
    .querySelector('[id^="conversation-menu-"]')?.id.slice('conversation-menu-'.length));
  await openChat(page, base, id, () => title.click(), { statusFor });
  // Convo replaces the menu with a spinner while generating.
  if (!id) assert.ok(await title.evaluate(node => !!node.closest('[aria-current="page"]')));
}

const afterPaint = page => page.evaluate(() => new Promise(resolve =>
  requestAnimationFrame(() => requestAnimationFrame(resolve))));

export async function openChat(page, base, id, click, { original, statusFor } = {}) {
  const previous = await messageIds(page);
  const from = page.url();
  const navigation = page.waitForURL(url => url.origin === base && url.href !== from &&
    /^\/c\/[^/]+$/.test(url.pathname)).then(() => new URL(page.url()).pathname.slice(3));
  const [request, targetId] = await Promise.all([
    page.waitForRequest(async req => {
      if (req.method() !== 'GET' || !req.url().startsWith(base + '/api/messages/')) return false;
      return req.url() === base + '/api/messages/' + await navigation;
    }),
    navigation, click(),
  ]);
  if (id) assert.equal(targetId, id);
  const response = await request.response();
  assert.ok(response?.ok());
  const messages = await response.json();
  // React Query reconciles the warm cache after the body arrives.
  await afterPaint(page);
  await checkRenderedMessages(page, previous, messages, statusFor, targetId);
  if (original) assert.deepEqual(await baseline(page), original);
}

async function workbench(page, base, out, token, errors, readHistory) {
  const created = new Set();
  const rawKeys = [];
  const copy = { rawKeyScreens: rawKeys };
  await watchPopups(page, copy);
  const capture = async filename => {
    const text = await page.evaluate(() => [
      document.body.innerText,
      ...Array.from(document.querySelectorAll('[placeholder]:placeholder-shown'), el => el.placeholder),
    ].join('\n'));
    if (hasRawKey(text)) rawKeys.push(filename);
    await shot(page, path.join(out, filename), { allowSmall: true });
  };
  const statusFor = watchStatuses(page, base);
  const sidebar = page.getByTestId('sidebar-task-history');
  const list = sidebar.locator('.ReactVirtualized__List');
  const items = list.getByTestId('convo-item');
  const menu = id => page.locator('[id="conversation-menu-' + id + '"]');
  const byId = id => items.filter({ has: menu(id) });
  const panel = page.getByTestId('result-panel');
  const toggle = page.getByTestId('result-panel-toggle');
  const reply = page.locator('.agent-turn .message-content').filter({ hasText: /\S/ }).last();
  let before, current;
  const returnToCurrent = original => openChat(page, base, current,
    () => byId(current).getByTestId('convo-title').click(), { original });

  const actions = {
    async home() {
      await page.locator(homeInput).waitFor();
      assert.equal(new URL(page.url()).pathname, '/c/new');
      await page.locator('.pico-wb-landing h1').filter({ hasText: 'Pico，我帮你' }).waitFor();
      await page.getByTestId('new-chat-button').waitFor();
      // A new chat opens none of these, so its first load must not fetch them (#2019).
      assert.deepEqual(await page.evaluate(() => performance.getEntriesByType('resource')
        .map(({ name }) => new URL(name).pathname)
        .filter(name => /^\/assets\/(mermaid|codemirror|sandpack|code-editor)/.test(name))), []);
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
        const conversations = await readHistory();
        await list.waitFor();
        const loading = list.locator('.animate-pulse');
        await loading.waitFor({ state: 'hidden' });
        snapshot.history = historyState(await items.count(), await loading.isVisible(), conversations);
      }, capture);
      row.step = 'send';
      await page.getByTestId('new-chat-button').click();
      await page.locator(homeInput).fill(prompt);
      const monitor = await observeSse(page, base);
      let live;
      try {
        live = await watchReply(page);
        current = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
        row.step = 'stream';
        await page.waitForURL(base + '/c/' + current);
        await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor({ timeout: 120000 });
        row.step = 'finish';
        await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
        await page.getByTestId('task-stop-button').waitFor({ state: 'hidden' });
        await reply.waitFor();
        const events = await monitor.events((url, type) => isReplyStream(url, type, current));
        assert.ok(streamed(events, await live.evaluate(value => value.read()), await reply.innerText()));
      } finally {
        await Promise.all([monitor.close(), live?.evaluate(value => value.close())]);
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
      const original = await baseline(page);
      await openOther(page, base, items, statusFor);
      await returnToCurrent(original);
    },
    async reset(row) {
      assert.ok(current);
      const original = await baseline(page);
      // A is a copy of our plain-text chat: history rows may auto-open their own rail late (#1733).
      row.step = 'copy';
      await menu(current).click();
      await page.getByRole('menuitem').first().waitFor();
      row.menu = 'copy-menu.png';
      await capture(row.menu);
      const response = await clickedResponse(page, 'POST', /^\/api\/convos\/duplicate$/, () =>
        page.getByRole('menuitem', { name: '复制', exact: true }).click());
      const { conversation, messages } = await response.json();
      const id = conversation.conversationId;
      assert.ok(id && id !== current);
      created.add(id);
      await page.waitForURL(base + '/c/' + id);
      await checkRenderedMessages(page, original.ids, messages);
      await byId(id).locator('[aria-current="page"]').waitFor();
      row.step = 'open';
      await page.locator('.message-render').first().waitFor();
      if (await panel.isVisible()) await page.getByTestId('result-panel-close').click();
      await toggle.click();
      await panel.waitFor();
      row.expanded = 'expanded.png';
      await capture(row.expanded);
      row.step = 'reset';
      await returnToCurrent(original);
      await toggle.waitFor();
      assert.ok(!await panel.isVisible());
    },
    projects: row => projects(page, row, capture),
    routes: row => routes(page, base, row, capture, errors),
    async copy(row) {
      Object.assign(row, copy);
    },
  };
  return runChecks(actions, capture, prepareCleanup(page, base, token, created), errors);
}

async function main(script, beforeLogin, check) {
  const { values } = parseArgs({ options: {
    'base-url': { type: 'string' },
    'edu-login': { type: 'string' },
    'edu-school': { type: 'string' },
    out: { type: 'string', default: path.join(ROOT, '.gpt-out', script.slice(2)) },
    help: { type: 'boolean' },
  } });
  if (values.help) {
    console.log(usage(script) + '\n仅演练校，口令从环境变量读取。同一账号或同一输出目录不能并发。');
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
    const state = beforeLogin(page, base);
    token = await loginWithEdu(page, base, edu);
    stage = 'checks';
    const report = await check(page, base, values.out, token, errors, state, edu);
    stage = 'report';
    writeJson(path.join(values.out, 'REPORT.json'), cleanReport(report, [password, token]));
    const passed = report.checks.filter(row => row.status === 'PASS').length;
    console.log(passed + '/' + report.checks.length + ' ' + (report.exitCode ? 'FAIL' : 'PASS'));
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

function usage(script) {
  return `node scripts/night-sandbox/${script}.mjs --base-url <工作台地址> --edu-login <drill.*> --edu-school <建校演练校 id> [--out <目录>]`;
}

export function runLive(beforeLogin, check) {
  const script = path.basename(process.argv[1], '.mjs');
  main(script, beforeLogin, check).then(status => { process.exitCode = status; }).catch(() => {
    console.error('FAIL ' + usage(script));
    process.exitCode = 1;
  });
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(watchHistory, workbench);
}
