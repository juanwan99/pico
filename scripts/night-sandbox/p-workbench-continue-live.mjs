#!/usr/bin/env node
/**
 * #1607 · 任务条「继续生成」。正常完成、主动停止真跑；上限、失败、旧 run、在跑各态只在本页改写
 * 这一轮的账本读取（runs / events / 历史），不改生产配置。
 */
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { openChat, prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

const stopPrompt = '帮我写一则三句话的春游通知。';
const donePrompt = '用一句话提醒学生春游带水。';
const pause = reason => '先停在这里 · ' + reason;
const both = ['继续生成', '重新运行'];
const failed = (code, user_message, extra) => ({ status: 'failed', label: '失败：' + user_message, red: true,
  payload: { status: 'failed', code, user_message, ...extra } });
// 暂停原因见 usePicoTaskLedger PAUSE_REASON_BY_CODE；码、retryable、失败原文见 user_errors.py（页面 teacherSafe 会换掉带「模型」等字的）。
const wall = { payload: { status: 'succeeded', code: 'wall.stop' }, label: pause('到了单次时长上限'), buttons: both };
const spend = { payload: { status: 'succeeded', code: 'spend.stop' }, label: pause('到了单次花费上限'), buttons: both };
export const cases = {
  wall,
  spend,
  truncated: { status: 'failed', payload: { status: 'failed', code: 'output.truncated', retryable: false },
    label: pause('回复写到一半'), buttons: both },
  retryable: { ...failed('pi.empty_response', '这次没有生成可见回复。请再试一次。', { retryable: true }), buttons: both },
  final: { ...failed('prompt_too_long', '输入过长', { retryable: false }), buttons: ['重新运行'] },
  // 不带 retryable 的旧事件：码表里可重试也不猜。
  unmarked: { ...failed('true_pi.stream_closed', '执行中途断开，可能是服务维护或重启，请再试一次。'), buttons: ['重新运行'] },
  // older 只追加消息；olderRun 保留末条回复，只在账本前面插入另一条暂停运行。
  older: { ...wall, newer: true, buttons: ['重新运行'] },
  olderRun: { ...spend, previous: wall.payload, buttons: ['重新运行'] },
  running: { status: 'running', payload: { status: 'running', code: 'wall.stop' }, label: '停止任务', buttons: ['停止任务'] },
};
export const real = { stopped: { label: '已停止', buttons: [] }, done: { label: '已完成', buttons: ['再跑一次'] } };

const clear = 'rgba(0, 0, 0, 0)';
export function barOk({ label, buttons, red }, seen) {
  return seen.text.includes(label) && !(label.startsWith('先停在这里') && seen.text.includes('已完成')) &&
    JSON.stringify(seen.buttons) === JSON.stringify(buttons) &&
    // 主按钮实心、次按钮无底色，同 TaskRunBar 的 continueButton / rerunSecondary。
    (buttons[0] !== '继续生成' || (seen.colors[0] !== clear && seen.colors[1] === clear)) &&
    (!red || seen.pill === 'rgb(253, 238, 238)');
}

export function fakeEvents(events, runId, payload) {
  const last = events.findLastIndex(event => event.type === 'run.status' && event.run_id === runId);
  return events.map((event, index) => index === last ? { ...event, payload } : event);
}

const ledgerApi = /\/api\/pico\/v1\/(?:tasks\/[^/]+\/runs|runs\/([^/]+)\/events|usage\/points\?run_id=([^&]+))$/;
export async function rewriteLedger(route, state) {
  const [, runId, pointsId] = route.request().url().match(ledgerApi);
  // PointsMeterProvider 会查询终态积分，只有虚构的运行在服务端查不到。
  if (pointsId) {
    if (pointsId !== state.latest?.id || route.request().method() !== 'GET') return route.fallback();
    return route.fulfill({ json: { phase: 'settled', points: '0.000', wallet: false, run_id: pointsId } });
  }
  const { status, payload, previous } = state.item;
  if (previous && runId && runId === state.latest?.id) {
    return route.fulfill({ json: { events: [
      { id: state.eventId, run_id: runId, seq: 1, type: 'run.status', payload },
    ] } });
  }
  const response = await route.fetch();
  const body = await response.json();
  if (runId) {
    const events = fakeEvents(body.events, runId, previous ?? payload);
    return route.fulfill({ response, json: { ...body, events } });
  }
  const runs = body.runs.map(run => ({ ...run, status: status ?? run.status }));
  if (previous) {
    const old = runs[0];
    // runs 按创建时间倒序。新运行尚无对应回复，重复轮询时沿用同一组标识。
    const at = new Date(Date.parse(old.ended_at + 'Z') + 1000).toISOString();
    state.latest ??= { ...old, id: randomUUID(), request_message_id: randomUUID(),
      created_at: at, started_at: at, ended_at: at };
    state.eventId ??= randomUUID();
    state.oldRequest = old.request_message_id;
    runs.unshift(state.latest);
  }
  return route.fulfill({ response, json: { ...body, runs } });
}

// 在这一轮回复后面接一问一答，回复就不再是对话末条。
export function newerTurn(messages, [userId, replyId]) {
  const user = messages.findLast(message => message.isCreatedByUser);
  const reply = messages.findLast(message => !message.isCreatedByUser);
  return [...messages, { ...user, messageId: userId, parentMessageId: reply.messageId, text: '再写一句' },
    { ...reply, messageId: replyId, parentMessageId: userId }];
}

export const refused = ({ error, enabled, posts }, saved) => error === '没送出去，再点一次' && enabled === true &&
  posts === 0 && !saved.some(message => message.isCreatedByUser && message.text === '继续');

export async function finishContinue(page, cleanup) {
  try {
    await cleanup();
  } finally {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
  }
}

async function continueChecks(page, base, out, token, errors) {
  const created = new Set();
  const bar = page.getByTestId('task-run-bar');
  const reply = page.locator('.agent-turn .message-content').filter({ hasText: /\S/ }).last();
  const title = id => page.getByTestId('sidebar-task-history').getByTestId('convo-item')
    .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') }).getByTestId('convo-title');
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  const turn = [randomUUID(), randomUUID()];
  const state = { posts: 0, held: 0 };
  let id, stopId;

  const check = async (row, item) => {
    const buttons = bar.getByRole('button');
    row.text = await bar.innerText();
    row.buttons = (await buttons.allInnerTexts()).map(text => text.trim());
    row.colors = await buttons.evaluateAll(nodes => nodes.map(node => getComputedStyle(node).backgroundColor));
    row.pill = await bar.getByText(item.label).first()
      .evaluate(node => getComputedStyle(node.parentElement).backgroundColor);
    assert.ok(barOk(item, row));
    for (const button of await buttons.all()) await button.click({ trial: true });
  };
  const rewrite = async route => {
    if (!state.item || new URL(page.url()).pathname !== '/c/' + id) return route.fallback();
    return rewriteLedger(route, state);
  };
  const history = async route => {
    if (state.hold) state.held += 1;
    await state.hold?.promise;
    const response = await route.fetch();
    const json = await response.json();
    if (state.item?.previous) state.tail = json.at(-1);
    await route.fulfill({ response, json: state.item?.newer ? newerTurn(json, turn) : json });
    state.fetched = Date.now();
  };
  // 改写期间不该有任何新提交；万一有，拦下不落库并记数。
  const guard = route => {
    if (route.request().method() !== 'POST') return route.fallback();
    state.posts += 1;
    return route.abort();
  };
  const show = async (row, name) => {
    assert.ok(state.routed);
    state.item = cases[name];
    await page.reload();
    await reply.waitFor();
    if (state.item.newer) await page.locator('[id="' + turn[1] + '"]').waitFor();
    await bar.getByText(state.item.label).first().waitFor();
    if (state.item.previous) {
      assert.equal(state.tail.parentMessageId, state.oldRequest);
      assert.equal(await page.locator('.message-render').last().getAttribute('id'), state.tail.messageId);
    }
    if (state.item.buttons[0] === '继续生成') await bar.getByTestId('task-continue-button').waitFor();
    await check(row, state.item);
  };
  const send = async row => {
    const chat = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
    row.step = 'open';
    await page.waitForURL(url => url.origin === base && url.pathname === '/c/' + chat);
    return chat;
  };

  const actions = {
    async stopped(row) {
      await page.locator('#pico-wb-home-input').fill(stopPrompt);
      const toggle = page.getByTestId('pico-wb-home-composer').getByTestId('composer-plan-toggle');
      await toggle.click();
      assert.equal(await toggle.getAttribute('aria-pressed'), 'true');
      stopId = await send(row);
      const ask = bar.getByTestId('task-waiting-ask');
      row.step = 'ask';
      await ask.or(bar.getByText(/^已完成/)).waitFor({ timeout: 600_000 });
      assert.ok(await ask.isVisible());
      row.step = 'stop';
      const [cancel] = await Promise.all([
        page.waitForResponse(res => /\/api\/pico\/v1\/(?:runs|tasks)\/[^/]+\/cancel/.test(res.url())),
        bar.getByTestId('task-stop-button').filter({ hasText: '停止任务' }).click(),
      ]);
      row.step = 'stopped ' + cancel.status();
      await bar.getByText(/^已停止/).waitFor();
      await bar.getByTestId('task-stop-button').waitFor({ state: 'hidden' });
      await check(row, real.stopped);
    },
    async done(row) {
      await page.getByTestId('new-chat-button').click();
      await page.locator('#pico-wb-home-input').fill(donePrompt);
      id = await send(row);
      await bar.getByText(/^已完成/).waitFor();
      await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
      await reply.waitFor();
      await check(row, real.done);
      await page.route(ledgerApi, rewrite);
      await page.route(base + '/api/messages/' + id, history);
      await page.route(url => /^\/api\/agents\/chat(?:\/[^/]+)?$/.test(url.pathname), guard);
      state.routed = true;
    },
    ...Object.fromEntries(Object.keys(cases).map(name => [name, row => show(row, name)])),
    async sendFailed(row) {
      await show(row, 'wall');
      row.step = 'leave';
      await openChat(page, base, stopId, () => title(stopId).click());
      state.hold = Promise.withResolvers();
      try {
        // useChatFunctions 在历史回读未完成、缓存超过 STALE_SEND_REVALIDATION_MS 时拒发（submitMessage 回 false）。
        assert.ok(state.fetched);
        await delay(Math.max(0, state.fetched + 5500 - Date.now()));
        row.step = 'back';
        await title(id).click();
        await page.waitForURL(base + '/c/' + id);
        const button = bar.getByTestId('task-continue-button');
        await button.click();
        row.step = 'refused';
        row.error = await page.getByTestId('task-continue-error').innerText();
        await button.click({ trial: true });
        row.enabled = await button.isEnabled();
        row.refusal = 'send-refused.png';
        await capture(row.refusal);
        const [response] = await Promise.all([
          page.waitForResponse(base + '/api/messages/' + id), state.hold.resolve(),
        ]);
        const saved = await response.json();
        row.saved = saved.length;
        await button.click({ trial: true });
        assert.ok(refused({ ...row, posts: state.posts }, saved));
      } finally {
        Object.assign(row, { held: state.held, posts: state.posts });
        state.hold.resolve();
        state.hold = null;
      }
    },
  };
  const cleanup = prepareCleanup(page, base, token, created);
  return runChecks(actions, capture, () => finishContinue(page, cleanup), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), continueChecks);
}
