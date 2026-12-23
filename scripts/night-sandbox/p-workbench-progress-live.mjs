#!/usr/bin/env node
/**
 * #1967 · 走表、第几步、计划条。真跑两条最短的活（一条不开计划、一条「先计划」）；其余各态只在
 * 本页改写「先计划」那一轮的账本读取（runs / events），不改生产数据。
 */
import assert from 'node:assert/strict';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { loginWithEdu, shot } from './lib.mjs';
import { finishContinue } from './p-workbench-continue-live.mjs';
import { expectFailedLoads } from './p-workbench-projects-live.mjs';
import { openChat, prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

const plainPrompt = '用一句话提醒学生春游带水。';
const planFiles = ['春游通知.docx', '春游物品.xlsx'];
const planPrompt = '只列两步计划：一，做一份 Word「春游通知.docx」，正文写三句：早上八点在校门口集合，每人自己带一瓶水，下雨天记得带好雨伞；二，做一份 Excel「春游物品.xlsx」，三行：水、帽子、雨伞。';
const AGO = 252; // 开始了 4 分 12 秒
const other = { eduBase: 'https://edu.weiyuji.cn', school: 'dd792255-de1c-4c6e-a750-5b15c7a213c1', loginName: 'drill.t702' };

/** 真实事件的样子：vendored plan-mode 扩展先报「📋 完成数/总数」，再报逐行打勾。 */
export function planEvents(done, total) {
  const lines = Array.from({ length: total }, (_, i) => `${i < done ? '☑' : '☐'} 第 ${i + 1} 件事`);
  return [
    { type: 'plan.progress', payload: { method: 'setStatus', text: `📋 ${done}/${total}` } },
    { type: 'plan.progress', payload: { method: 'setWidget', text: lines.join('\n') } },
  ];
}
const tools = [['read', '正在读 名单.xlsx'], ['write', '正在写 通知.docx'], ['bash', '正在执行：python3 make.py']].flatMap(([tool, line]) => [
  { type: 'tool.call', payload: { tool, step_line: line } }, { type: 'tool.result', payload: { tool, ok: true } },
]); // 真工具事件都带 step_line，「已做 N 步」按它数
const five = '第 5 步 / 共 12 步';
const failure = { status: 'failed', code: 'pi.empty_response', user_message: '这次没有生成可见回复。请再试一次。' };
const running = { status: 'running', events: planEvents(4, 12), hint: five, plan: '计划 · ' + five,
  marks: '☑☑☑☑▶' + '☐'.repeat(7), clock: true };
export const cases = {
  running,
  fastClock: { ...running, skew: 10 * 60_000 },
  long: { ...running, events: planEvents(20, 30), hint: '第 21 步 / 共 30 步', plan: '计划 · 第 21 步 / 共 30 步',
    marks: '☑'.repeat(20) + '▶' + '☐'.repeat(9), scrolls: true },
  failed: { status: 'failed', payload: failure, events: planEvents(4, 12), pill: '失败：' + failure.user_message,
    plan: '计划 · 停在' + five, marks: '☑☑☑☑' + '☐'.repeat(8) },
  cancelled: { status: 'cancelled', events: planEvents(4, 12), pill: '已停止', plan: '计划 · 停在' + five,
    marks: '☑☑☑☑' + '☐'.repeat(8) },
  noPlan: { status: 'running', events: tools, hint: '已做 3 步', clock: true },
  noSteps: { status: 'running', events: [], hint: '云端继续中', clock: true },
  queued: { status: 'running', events: [{ type: 'run.queued', payload: { ahead: 1 } }], hint: '前面还有 1 个任务' },
  hours: { status: 'succeeded', took: 5400, events: [], pill: '已完成 · 用时 1 小时 30 分' },
  seconds: { status: 'succeeded', took: 41, events: [], pill: '已完成 · 用时 41 秒' },
};

/** 「已用 4 分 12 秒」→ 252；没有走表回 null。 */
export function clockSeconds(text) {
  const match = /已用 (?:(\d+) 分)? ?(?:(\d+) 秒)?/.exec(text);
  return match && (match[1] || match[2]) ? Number(match[1] ?? 0) * 60 + Number(match[2] ?? 0) : null;
}

export function stateOk(item, seen) {
  const steps = [...seen.bar.matchAll(/共 (\d+) 步|(\d+)%/g)];
  return (!item.hint || seen.hint.includes(item.hint)) && (!item.pill || seen.bar.includes(item.pill)) &&
    (item.clock ? Math.abs(seen.clock - seen.expected) <= 5 : seen.clock === null) &&
    seen.plan === (item.plan ?? null) && seen.marks === (item.marks ?? null) &&
    // 没有计划的地方不许出现总数或百分比；0 步时连「已做」也不写。
    (Boolean(item.plan) || steps.length === 0) && (item.events.length > 0 || !seen.bar.includes('已做'));
}

/** 真跑那条「先计划」的账本里，最后打了几个勾、一共几步。 */
export function ledgerPlan(events) {
  const plan = events.filter(event => event.type === 'plan.progress').map(event => event.payload);
  const [done, total] = plan.flatMap(({ text }) => {
    const count = /📋\s*(\d+)\/(\d+)/.exec(text ?? '');
    return count ? [[Number(count[1]), Number(count[2])]] : [];
  }).at(-1) ?? [];
  assert.ok(total, '账本里没有计划进度');
  const all = done >= total || plan.some(({ customType }) => customType === 'plan-complete');
  return all ? `计划 · ${total} 步全部完成` : `计划 · 共 ${total} 步，打勾 ${done} 步`;
}

const naive = ms => new Date(ms).toISOString().slice(0, -1);
export function fakeRun(run, item, now) {
  const start = now - (item.took ?? AGO) * 1000;
  return { ...run, status: item.status, cancel_requested: false, started_at: naive(start),
    ended_at: item.status === 'running' ? null : naive(now) };
}
export function fakeEvents(runId, item) {
  const status = { type: 'run.status', payload: item.payload ?? { status: item.status } };
  return [...item.events, ...(item.status === 'running' ? [] : [status])]
    .map((event, index) => ({ id: runId + '-' + index, run_id: runId, seq: index + 1, ...event }));
}

const runsApi = /\/api\/pico\/v1\/tasks\/[^/]+\/runs$/;
const eventsApi = /\/api\/pico\/v1\/runs\/([^/]+)\/events$/;
export async function rewrite(route, state) {
  const { item, runId } = state;
  const id = eventsApi.exec(route.request().url())?.[1];
  if (!item || (id && id !== runId)) return route.fallback();
  const response = await route.fetch();
  const json = await response.json();
  if (id) return route.fulfill({ response, json: { ...json, events: fakeEvents(runId, item) } });
  // 起点按服务器时间倒推，只定一次；之后刷新、切走再回来都用同一个起点。
  if (json.runs.some(run => run.id === runId) && !state.now) {
    state.now = Date.parse(response.headers().date);
    state.local = Date.now();
  }
  return route.fulfill({ response, json: { ...json,
    runs: json.runs.map(run => run.id === runId ? fakeRun(run, item, state.now) : run) } });
}

async function progressChecks(page, base, out, token, errors) {
  const created = new Set();
  const state = {};
  const bar = page.getByTestId('task-run-bar');
  const plan = page.getByTestId('plan-checklist');
  const toggle = plan.getByRole('button');
  const title = id => page.getByTestId('sidebar-task-history').getByTestId('convo-item')
    .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') }).getByTestId('convo-title');
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  let plainId, planId;

  const look = async (row, item) => {
    if (item.hint) await page.getByTestId('task-process-hint').filter({ hasText: item.hint }).waitFor();
    if (item.pill) await bar.getByText(item.pill).first().waitFor();
    if (item.clock) await bar.getByText(/已用 /).waitFor();
    if (item.plan) {
      await plan.getByText(item.plan, { exact: true }).waitFor();
      if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
    }
    row.bar = await bar.innerText();
    row.hint = item.hint ? await page.getByTestId('task-process-hint').innerText() : '';
    row.expected = AGO + (Date.now() - state.local) / 1000;
    row.clock = clockSeconds(row.bar);
    row.plan = item.plan ? await toggle.locator('span').first().innerText() : null;
    row.marks = item.marks ? (await plan.locator('li [role="img"]').allInnerTexts()).join('') : null;
    if (!item.plan) assert.equal(await plan.count(), 0);
    assert.ok(stateOk(item, row));
  };
  const show = async (row, name) => {
    assert.ok(state.runId);
    Object.assign(state, { item: cases[name], now: null });
    await page.evaluate(skew => sessionStorage.setItem('pico-check-skew', String(skew)), cases[name].skew ?? 0);
    await page.reload();
    await look(row, cases[name]);
    if (cases[name].clock) {
      await delay(2000);
      assert.ok(clockSeconds(await bar.innerText()) > row.clock);
    }
    if (cases[name].scrolls) {
      row.list = await plan.locator('ol').evaluate(node => [node.clientHeight, node.scrollHeight, innerHeight]);
      const [height, full, screen] = row.list;
      assert.ok(full > height && height <= screen * 0.3 + 1);
      const send = await page.getByTestId('send-button').boundingBox();
      assert.ok(send && send.y + send.height <= screen);
    }
  };
  const send = async (row, prompt) => {
    await page.locator('#pico-wb-home-input').fill(prompt);
    const chat = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
    row.step = 'open';
    await page.waitForURL(url => url.origin === base && url.pathname === '/c/' + chat);
    return chat;
  };
  const finished = () => bar.getByText(/^已完成 · 用时 /).waitFor({ timeout: 600_000 });

  const actions = {
    async empty() {
      await page.locator('#pico-wb-home-input').waitFor();
      assert.equal(await plan.count(), 0);
      assert.equal(await page.getByText(/已用 \d|用时 \d/).count(), 0);
    },
    async realPlain(row) {
      plainId = await send(row, plainPrompt);
      row.step = 'done';
      await finished();
      assert.equal(await plan.count(), 0);
      assert.doesNotMatch(await bar.innerText(), /共 \d+ 步|%/);
    },
    async realPlan(row) {
      await page.getByTestId('new-chat-button').click();
      await page.getByTestId('pico-wb-home-composer').getByTestId('composer-plan-toggle').click();
      planId = await send(row, planPrompt);
      row.step = 'ask';
      await bar.getByTestId('task-waiting-ask').waitFor({ timeout: 600_000 });
      await page.getByTestId('pico-ask-option').filter({ hasText: '确认执行' }).click();
      row.step = 'live';
      // 第一份做完就打勾、再做第二份：跑的过程中计划条真的走到过第 2 步，不是收尾时一起打勾。
      await plan.getByText('计划 · 第 1 步 / 共 2 步', { exact: true }).waitFor();
      row.step = 'second';
      await plan.getByText('计划 · 第 2 步 / 共 2 步', { exact: true }).waitFor({ timeout: 600_000 });
      row.step = 'done';
      await finished();
      // 换到新页面再等回包：收尾那一刻旧页面还在取数，先等会接到旧页面的回包，刷新后正文就读不到了。
      await page.reload({ waitUntil: 'commit' });
      const [events, files] = await Promise.all([
        page.waitForResponse(res => eventsApi.test(res.url()) && res.ok()),
        page.waitForResponse(base + '/api/pico/v1/artifacts?conversation_id=' + planId),
      ]);
      row.files = (await files.json()).artifacts.map(file => file.title);
      for (const name of planFiles) assert.ok(row.files.includes(name), '缺成品：' + name);
      const body = await events.json();
      assert.ok(body.server_now);
      row.plan = ledgerPlan(body.events);
      await plan.getByText(row.plan, { exact: true }).waitFor();
      // 真做的计划要一步步打勾；打勾记号和「正在按步骤办理」都不许混进答复。
      row.step = 'ticks';
      if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
      row.marks = (await plan.locator('li [role="img"]').allInnerTexts()).join('');
      assert.match(row.marks, /^☑+$/, '有一步没做就收工了');
      row.answer = await page.locator('.agent-turn .message-content').last().innerText();
      assert.doesNotMatch(row.answer, /\[DONE|正在按步骤办理|正在整理步骤/);
      state.runId = eventsApi.exec(events.url())[1];
      await page.route(url => runsApi.test(url.href) || eventsApi.test(url.href), route => rewrite(route, state));
    },
    ...Object.fromEntries(Object.keys(cases).map(name => [name, row => show(row, name)])),
    async switchChat(row) {
      await show(row, 'running');
      row.step = 'other';
      await openChat(page, base, plainId, () => title(plainId).click());
      await finished();
      assert.equal(await plan.count(), 0);
      row.step = 'back';
      await title(planId).click();
      await page.waitForURL(base + '/c/' + planId);
      await look(row, cases.running);
    },
    // 同一个浏览器换一位老师：新对话页、上一位那条会话的地址，都看不到上一位的计划和用时；换回来还在。
    async otherIdentity(row) {
      const context = page.context();
      const cookies = await context.cookies();
      const chat = base + '/c/' + planId;
      const denied = [base + '/api/convos/' + planId, base + '/api/messages/' + planId];
      const clean = async () => {
        await page.waitForURL(base + '/c/new');
        await page.locator('#pico-wb-home-input').waitFor();
        await delay(2000);
        assert.equal(await plan.count(), 0);
        assert.equal(await page.getByText(/已用 \d|用时 \d|第 \d+ 步/).count(), 0);
      };
      try {
        row.step = 'login';
        await Promise.all([
          page.waitForResponse(res => new URL(res.url()).pathname === '/api/convos' && res.ok()), loginWithEdu(page, base, other),
        ]);
        await clean();
        assert.equal(await title(planId).count(), 0);
        row.step = 'foreign';
        await expectFailedLoads(page, errors, denied, 404, async () => {
          const [convo] = await Promise.all([page.waitForResponse(denied[0]), page.goto(chat)]);
          assert.equal(convo.status(), 404);
          await clean();
        });
      } finally {
        // 先换回来：后面的收尾要用上一位的登录删掉这次建的会话
        await context.clearCookies();
        await context.addCookies(cookies);
        await Promise.all([page.waitForResponse(res => res.url() === base + '/api/auth/refresh' && res.ok()), page.goto(chat)]);
      }
      row.step = 'back';
      await look(row, cases.running);
    },
  };
  const cleanup = prepareCleanup(page, base, token, created);
  return runChecks(actions, capture, () => finishContinue(page, cleanup), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => {
    page.setDefaultTimeout(120_000);
    return page.addInitScript(() => {
      const real = Date.now;
      Date.now = () => real() + Number(sessionStorage.getItem('pico-check-skew') ?? 0);
    });
  }, progressChecks);
}
