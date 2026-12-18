#!/usr/bin/env node
/**
 * #1606 · 追问超时后仍可回答。演练号交一个先追问、再做几份讲义的活，不答，真等 3 分钟超时
 * （不加测试钩子、不改产品超时），再点迟答卡片：卡片标题与说明、任务条、步骤框回执、run.steer、成品。
 * 截图顺序 ask → late → answer → result；结束删除本次会话。
 */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

// PicoAskBar.tsx、TaskRunBar.tsx 与 ask_user.py 的原文，单测逐字对源码。
export const copy = {
  title: '需要你选一项',
  lateTitle: '之前问过你，现在也可以回答',
  lateNote: 'AI 没等到回答，先按自己的判断往下做了；现在选，会把你的答案送过去让它调整。',
  waiting: '在等你选',
  received: '已收到回答，正在按你的选择调整',
};
export const ASK_TIMEOUT_SEC = 180;
export const options = ['A4 竖版', 'A3 横版'];
// 先问、后干几分钟的活：超时后这轮还在跑，迟答才是送进在跑的这轮。
export const prompt = '请严格按顺序做。第一步：先调用 ask_user 工具问我「讲义用哪种纸张版式？」，' +
  `选项只给两个：「${options[0]}」「${options[1]}」，问之前不做别的。` +
  '第二步：不管我答没答，都为初一数学「有理数」单元做 2 份课时讲义，每份单独生成一个 Word 文件，' +
  '每份 800 字左右，含知识点、例题和练习，做完一份再做下一份。第三步：用一句话说明做了哪些文件、用的什么版式。';

const askAnswer = /^\/api\/pico\/v1\/runs\/([^/]+)\/ask-answer$/;
const runEvents = /^\/api\/pico\/v1\/runs\/[^/]+\/events$/;

// ask_user.py：同一问从 begin 到 pending 收尾就是那 3 分钟，按服务端时刻算，不受页面轮询早晚影响。
export function askTimeout(events) {
  const end = events.findLast(event => event.type === 'ui.prompt.end' && event.payload?.pending === true);
  const begin = events.findLast(event => event.type === 'ui.prompt.begin' && event.seq < end.seq);
  return { asked: begin.created_at, waited: (Date.parse(end.created_at) - Date.parse(begin.created_at)) / 1000 };
}

// runtime.py _record_steer：迟答送进 Pi 记一条 run.steer，带被答那问的 id，文字含老师选的那项。
export const steered = (events, eventId, choice) => events.some(event => event.type === 'run.steer' &&
  event.payload?.ask_event_id === eventId && event.payload.text.includes(choice));

async function askLateChecks(page, base, out, token, errors) {
  const created = new Set();
  const bar = page.getByTestId('task-run-bar');
  const card = page.getByTestId('pico-ask-main');
  const steps = page.getByTestId('pico-thinking-chain-body');
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  let chosen, late, runId;
  // 账本每 2 秒读一次本轮事件，只认页面自己读到、满足条件的那份。
  const ledger = (done, url = res => runEvents.test(new URL(res.url()).pathname)) => page.waitForResponse(
    async res => url(res) && res.ok() && done((await res.json()).events));

  return runChecks({
    async ask(row) {
      row.step = 'submit';
      await page.locator('#pico-wb-home-input').fill(prompt);
      const id = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
      await page.waitForURL(url => url.origin === base && url.pathname === '/c/' + id);
      row.step = 'ask';
      const title = card.getByText(copy.title, { exact: true });
      await title.or(bar.getByText(/^(已完成|失败|已停止|先停在这里)/)).waitFor({ timeout: 300_000 });
      assert.ok(await title.isVisible());
      row.seen = new Date().toISOString();
      row.options = (await card.getByTestId('pico-ask-option').allInnerTexts()).map(text => text.trim());
      assert.ok(row.options.length >= 2);
      row.step = 'bar';
      const waiting = bar.getByTestId('task-waiting-ask');
      await waiting.waitFor();
      assert.equal(await waiting.innerText(), copy.waiting);
      chosen = row.options[1];
    },
    async late(row) {
      assert.ok(chosen);
      row.step = 'timeout';
      await card.getByText(copy.lateTitle, { exact: true }).waitFor({ timeout: (ASK_TIMEOUT_SEC + 60) * 1000 });
      late = true;
      const pending = events => events.some(event => event.type === 'ui.prompt.end' && event.payload?.pending === true);
      const response = await ledger(pending);
      Object.assign(row, askTimeout((await response.json()).events));
      assert.ok(row.waited >= ASK_TIMEOUT_SEC - 1);
      assert.ok(await card.getByText(copy.lateNote, { exact: true }).isVisible());
      row.step = 'bar';
      // 任务条照常运行中：不显示「在等你选」，停止按钮与「云端继续中」进度都在。
      assert.equal(await bar.getByTestId('task-waiting-ask').count(), 0);
      row.bar = await bar.innerText();
      assert.ok(!row.bar.includes(copy.waiting));
      assert.ok(await bar.getByTestId('task-stop-button').isVisible());
      assert.match(await bar.getByTestId('task-process-hint').innerText(), /^云端继续中/);
    },
    async answer(row) {
      assert.ok(late);
      row.step = 'click';
      const [response] = await Promise.all([
        page.waitForResponse(res => res.request().method() === 'POST' && askAnswer.test(new URL(res.url()).pathname)),
        card.getByRole('button', { name: chosen, exact: true }).click(),
      ]);
      row.http = response.status();
      assert.equal(row.http, 200);
      assert.equal((await response.json()).late, true);
      const body = response.request().postDataJSON();
      assert.equal(body.answer, chosen);
      runId = new URL(response.url()).pathname.match(askAnswer)[1];
      row.step = 'card';
      await card.waitFor({ state: 'hidden' });
      row.step = 'receipt';
      await steps.getByText('▸ ' + copy.received, { exact: true }).waitFor();
      row.step = 'steer';
      await ledger(events => steered(events, body.event_id, chosen),
        res => res.url() === base + '/api/pico/v1/runs/' + runId + '/events');
    },
    async result(row) {
      assert.ok(runId);
      row.step = 'done';
      const end = bar.getByText(/^(已完成|失败|已停止|先停在这里)/);
      await end.waitFor({ timeout: 600_000 });
      row.label = await end.innerText();
      assert.match(row.label, /^已完成.* \d+ 个可下载文件/);
      await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
      // 成品是否按所选版式改写由模型决定，只留证不判。
      const reply = await page.locator('.agent-turn .message-content').last().innerText();
      row.replyMentionsChoice = reply.includes(chosen);
    },
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), askLateChecks);
}
