#!/usr/bin/env node
/** #1627 · 停止任务不出红框；断流、网络错误、403 的气泡照组件测试原文；页面不漏开发说明。 */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { messageInput, observeSse, shot } from './lib.mjs';
import { isReplyStream, prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

const prompt = '帮我写一则三句话的春游通知。';
// 上游原始报错 → 气泡原文，见 picoChatError.spec.ts、Error.pico.spec.tsx。
export const failures = {
  interrupt: ['An error occurred while processing the request: terminated',
    '本次回复中断，可能是服务维护、重启或连接断开。请刷新查看任务状态，需要的话再发一次。'],
  network: ['network error', '网络中断，任务可能未跑完。请刷新查看侧栏状态，必要时点「重新运行」。'],
  forbidden: ['403 status code (no body)', '这次没完成。请再发一次。'],
};

export const errorFree = message => message?.error !== true &&
  ![message?.content].flat().some(part => part?.type === 'error');

export function cleanStop(events) {
  const final = events.find(event => event.final === true);
  return !!final && errorFree(final.responseMessage) && !events.some(event => typeof event.error === 'string');
}

export const devNote = text => /应一致|侧栏失败说明/.test(text);
export const quotedButtons = text => Array.from(text.matchAll(/「([^」]+)」/g), match => match[1]);
// 同 routes/agents/index.js 的 onError，不带 final。
export const errorStream = raw => `event: error\ndata: ${JSON.stringify({ error: raw })}\n\n`;
// 假的一轮只接本会话的续发；新会话或别的会话一律拦下，不留清单外的数据。
export const sameTurn = (body, id) => !!id && body?.conversationId === id;

async function stopChecks(page, base, out, token, errors) {
  const created = new Set();
  const bar = page.getByTestId('task-run-bar');
  const bubbles = page.locator('.agent-turn [role="alert"], .agent-turn [class*="border-red-500/20"]');
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  const clean = async () => {
    assert.equal(await bubbles.count(), 0);
    assert.ok(!devNote(await page.locator('body').innerText()));
  };
  let id;

  const fakeTurn = async (row, [raw, copy], index) => {
    assert.ok(id);
    const stream = '/api/agents/chat/stream/' + id;
    let stray = 0;
    const match = url => url.pathname === stream || /^\/api\/agents\/chat\/[^/]+$/.test(url.pathname);
    const handler = route => {
      const request = route.request();
      if (request.method() === 'GET') {
        return new URL(request.url()).pathname === stream
          ? route.fulfill({ contentType: 'text/event-stream', body: errorStream(raw) }) : route.fallback();
      }
      if (sameTurn(request.postDataJSON(), id)) return route.fulfill({ json: { streamId: id, conversationId: id } });
      stray += 1;
      return route.abort();
    };
    await page.route(match, handler);
    try {
      await (await messageInput(page)).fill('再试一次');
      await page.getByTestId('send-button').click();
      await bubbles.nth(index).waitFor();
      assert.equal(await bubbles.count(), index + 1);
      row.text = await bubbles.nth(index).innerText();
      row.missingButtons = [];
      for (const name of quotedButtons(row.text)) {
        if (!await page.getByRole('button', { name, exact: true }).first().isVisible()) row.missingButtons.push(name);
      }
      assert.equal(row.text, copy);
      assert.equal(stray, 0);
      assert.ok(!devNote(await page.locator('body').innerText()));
    } finally {
      await page.unroute(match, handler);
    }
  };

  return runChecks({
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
      const [response] = await Promise.all([
        page.waitForResponse(res => res.url() === base + '/api/messages/' + id), page.reload(),
      ]);
      assert.ok(response.ok());
      const messages = await response.json();
      row.saved = messages.length;
      assert.ok(messages.length > 0 && messages.every(errorFree));
      await page.locator('.user-turn').first().waitFor();
      await bar.getByText(/^已停止/).waitFor();
      await clean();
    },
    async interrupt(row) {
      await fakeTurn(row, failures.interrupt, 0);
      assert.deepEqual(row.missingButtons, []);
    },
    network: row => fakeTurn(row, failures.network, 1),
    forbidden: row => fakeTurn(row, failures.forbidden, 2),
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), stopChecks);
}
