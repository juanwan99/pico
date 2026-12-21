#!/usr/bin/env node
/** #1627 · 停止任务不出红框；上游故障、断流、起始请求失败的气泡逐字照源码原文；页面不漏开发说明。 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { messageInput, observeSse, shot } from './lib.mjs';
import { isReplyStream, prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

const prompt = '帮我写一则三句话的春游通知。';
const source = file => readFileSync(new URL('../../apps/librechat/client/src/' + file, import.meta.url), 'utf8');
// 前端自己的兜底文案从源码读，不手抄。
export const connectionCopy = JSON.parse(source('locales/zh-Hans/translation.json')).com_ui_error_connection;
export const startFailureCopy = source('utils/picoSse.ts').match(/STREAM_START_FAILURE_TEXT = '([^']+)'/)[1];
// frame：上游故障（模型断开、网络错误、403）现网造不出，这是后端 onError 转给浏览器的真实形状（routes/agents/index.js）。
// stream / start：浏览器层真断本轮流、起始请求真断网或真回 403；logged 是 Chromium 为这次注入记的诊断。
export const faults = {
  interrupt: { frame: 'terminated', copy: '本次回复中断，可能是服务维护、重启或连接断开。请刷新查看任务状态，需要的话再发一次。' },
  network: { frame: 'network error', copy: '网络中断，任务可能未跑完。请刷新查看侧栏状态，需要的话再发一次。' },
  forbidden: { frame: '403 status code (no body)', copy: '这次没完成。请再发一次。' },
  drop: { stream: 'connectionclosed', logged: 'net::ERR_CONNECTION_CLOSED', copy: connectionCopy },
  offlineStart: { start: 'internetdisconnected', logged: 'net::ERR_INTERNET_DISCONNECTED', copy: startFailureCopy },
  forbiddenStart: { start: 403, logged: 'status of 403', copy: startFailureCopy },
};

export const errorFree = message => !!message && message.error !== true &&
  ![message.content].flat().some(part => part?.type === 'error');
// 刷新读回的这轮：停下的助手回复要存下来，且全程没有错误消息。
export const savedStop = messages => messages.some(message => message.isCreatedByUser === false) &&
  messages.every(errorFree);

export function cleanStop(events) {
  const final = events.find(event => event.final === true);
  return !!final && errorFree(final.responseMessage) && !events.some(event => typeof event.error === 'string');
}

export const devNote = text => /应一致|侧栏失败说明/.test(text);
export const quotedButtons = text => Array.from(text.matchAll(/「([^」]+)」/g), match => match[1]);
export const errorStream = raw => `event: error\ndata: ${JSON.stringify({ error: raw })}\n\n`;
// 本会话续发的起始请求：断网码 → 断开；状态码 → 空正文；否则给流号。
export function startReply({ start }, id) {
  if (typeof start === 'string') return { abort: start };
  if (start) return { fulfill: { status: start, body: '' } };
  return { fulfill: { json: { streamId: id, conversationId: id } } };
}
// 只抵消我们注入的那个 URL、那种失败的 Chromium 诊断（每条只抵一次），应用自己的报错照旧算不过。
export function injectedDiagnostic(injected, { text, url }) {
  const index = injected.findIndex(([at, logged]) =>
    at === url && text.startsWith('Failed to load resource:') && text.includes(logged));
  if (index >= 0) injected.splice(index, 1);
  return index >= 0;
}
// 假的一轮只接本会话的续发；新会话或别的会话一律拦下，不留清单外的数据。
export const sameTurn = (body, id) => !!id && body?.conversationId === id;

// 只匹配主帧跨文档重新加载提交后新发出的响应，忽略 SPA 同文档路由切换与 reload 前旧页面仍在途的同 URL 响应（#1886）。
export async function reloadAndWaitResponse(page, predicate) {
  let pendingDocCommit = false;
  let navigated = false;
  const fresh = new WeakSet();
  const mainFrame = page.mainFrame();
  const onResponse = (response) => {
    const req = response.request();
    if (typeof req?.isNavigationRequest !== 'function' || !req.isNavigationRequest()) return;
    if (typeof req.frame === 'function' && req.frame() !== mainFrame) return;
    const status = typeof response.status === 'function' ? response.status() : 200;
    if (status !== 204 && status !== 205 && !(status >= 300 && status < 400 && status !== 304)) {
      pendingDocCommit = true;
    }
  };
  const onNavigated = (frame) => {
    if (frame !== mainFrame || !pendingDocCommit) return;
    pendingDocCommit = false;
    navigated = true;
  };
  const onRequest = request => { if (navigated) fresh.add(request); };
  page.on('response', onResponse);
  page.on('framenavigated', onNavigated);
  page.on('request', onRequest);
  try {
    const [response] = await Promise.all([
      page.waitForResponse(res => fresh.has(res.request()) && predicate(res)),
      page.reload(),
    ]);
    return response;
  } finally {
    page.off('response', onResponse);
    page.off('framenavigated', onNavigated);
    page.off('request', onRequest);
  }
}

async function stopChecks(page, base, out, token, errors) {
  const created = new Set();
  const bar = page.getByTestId('task-run-bar');
  const bubbles = page.locator('.agent-turn [role="alert"], .agent-turn [class*="border-red-500/20"]');
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  const clean = async () => {
    assert.equal(await bubbles.count(), 0);
    assert.ok(!devNote(await page.locator('body').innerText()));
  };
  const injected = [];
  const consoleErrors = [];
  // runLive 先记一条 'console'；是本检查注入的诊断就撤掉，其余原文进报告。
  page.on('console', msg => {
    if (msg.type() !== 'error') return;
    if (errors.at(-1) === 'console' && injectedDiagnostic(injected, { text: msg.text(), url: msg.location().url })) {
      errors.pop();
    } else {
      consoleErrors.push(msg.text());
    }
  });
  let id;

  // 每项先刷新：上一项的气泡只在页面内存里，刷新后从 0 个起数。
  const fakeTurn = async (row, fault) => {
    assert.ok(id);
    await page.reload();
    await page.locator('.user-turn').first().waitFor();
    await clean();
    const stream = '/api/agents/chat/stream/' + id;
    let stray = 0;
    const match = url => url.pathname === stream || /^\/api\/agents\/chat\/[^/]+$/.test(url.pathname);
    const handler = route => {
      const request = route.request();
      if (request.method() === 'GET') {
        if (new URL(request.url()).pathname !== stream) return route.fallback();
        if (fault.frame) return route.fulfill({ contentType: 'text/event-stream', body: errorStream(fault.frame) });
        injected.push([request.url(), fault.logged]);
        return route.abort(fault.stream);
      }
      if (!sameTurn(request.postDataJSON(), id)) {
        stray += 1;
        return route.abort();
      }
      if (fault.start) injected.push([request.url(), fault.logged]);
      const { abort, fulfill } = startReply(fault, id);
      return abort ? route.abort(abort) : route.fulfill(fulfill);
    };
    await page.route(match, handler);
    try {
      await (await messageInput(page)).fill('再试一次');
      await page.getByTestId('send-button').click();
      await bubbles.first().waitFor();
      assert.equal(await bubbles.count(), 1);
      row.text = await bubbles.first().innerText();
      row.missingButtons = [];
      for (const name of quotedButtons(row.text)) {
        if (!await page.getByRole('button', { name, exact: true }).first().isVisible()) row.missingButtons.push(name);
      }
      assert.equal(row.text, fault.copy);
      assert.equal(stray, 0);
      assert.ok(!devNote(await page.locator('body').innerText()));
    } finally {
      await page.unroute(match, handler);
    }
  };

  const report = await runChecks({
    async stop(row) {
      row.step = 'plan';
      await page.locator('#pico-wb-home-input').fill(prompt);
      const toggle = page.getByTestId('pico-wb-home-composer').getByTestId('composer-plan-toggle');
      await toggle.click();
      assert.equal(await toggle.getAttribute('aria-pressed'), 'true');
      const monitor = await observeSse(page, base);
      try {
        id = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
        await page.waitForURL(url => url.origin === base && url.pathname === '/c/' + id);
        row.step = 'ask';
        const ask = bar.getByTestId('task-waiting-ask');
        await ask.or(bar.getByText(/^已完成/)).waitFor({ timeout: 600_000 });
        assert.ok(await ask.isVisible());
        row.step = 'stop';
        await Promise.all([
          page.waitForEvent('requestfinished', {
            predicate: request => new URL(request.url()).pathname === '/api/agents/chat/stream/' + id,
          }),
          bar.getByTestId('task-stop-button').filter({ hasText: '停止任务' }).click(),
        ]);
        await bar.getByText(/^已停止/).waitFor();
        assert.ok(cleanStop(await monitor.events((url, type) => isReplyStream(url, type, id))));
        await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
        await clean();
      } finally {
        await monitor.close();
      }
    },
    async reload(row) {
      assert.ok(id);
      const response = await reloadAndWaitResponse(page, res => res.url() === base + '/api/messages/' + id);
      assert.ok(response.ok());
      const messages = await response.json();
      row.saved = messages.length;
      assert.ok(savedStop(messages));
      await page.locator('.user-turn').first().waitFor();
      await bar.getByText(/^已停止/).waitFor();
      await clean();
    },
    async interrupt(row) {
      await fakeTurn(row, faults.interrupt);
      assert.deepEqual(row.missingButtons, []);
    },
    async network(row) {
      await fakeTurn(row, faults.network);
      assert.deepEqual(row.missingButtons, []);
    },
    forbidden: row => fakeTurn(row, faults.forbidden),
    drop: row => fakeTurn(row, faults.drop),
    offlineStart: row => fakeTurn(row, faults.offlineStart),
    forbiddenStart: row => fakeTurn(row, faults.forbiddenStart),
  }, capture, prepareCleanup(page, base, token, created), errors);
  return { ...report, consoleErrors };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), stopChecks);
}
