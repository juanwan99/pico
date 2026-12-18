#!/usr/bin/env node
/**
 * #1762 · 左栏任务徽标：成功但带暂停码的任务显示琥珀「先停在这里」，正常完成的仍是绿「已完成」。
 * 只在浏览器里改写左栏那条任务列表 GET 的响应，不发任何写请求；会话 id 现场从左栏读，不写死。
 */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { runChecks, runLive, watchHistory } from './p-workbench-ui-live.mjs';

const tasksPath = '/api/pico/v1/tasks';
const menuPrefix = 'conversation-menu-';
const synthetic = 'ledger-check-';
export const PAUSED = '先停在这里';
export const DONE = '已完成';

// 左栏 usePicoConversationStatusMap 调 listPicoTasks() 不带参数。带 conversation_id 的是会话内账本，
// /v1/tasks/<id>/... 是单个任务，都原样放行。
export function isTaskList(base, method, href) {
  const url = new URL(href);
  return method === 'GET' && url.origin === base && url.pathname === tasksPath &&
    !url.searchParams.has('conversation_id');
}

// 同一页里要同时摆出暂停与已完成两条，才能比颜色。
export function shortage(ids) {
  if (ids.length === 0) return '演练号左栏一条会话都没有，无从核对任务徽标';
  if (ids.length === 1) return '演练号左栏只有 1 条会话，凑不齐「先停在这里」与「已完成」两条对照';
  return null;
}

// 照 usePicoConversationStatusMap.ts 的 taskSortTime：每个会话只显示最新一条任务的标签。
function sortTime(task) {
  const run = task.latest_run;
  const n = Date.parse(run?.ended_at || run?.started_at || task.created_at || '');
  return Number.isNaN(n) ? 0 : n;
}

// 同时刻取列表里靠前的那条，与 buildConversationStatusMap 的严格大于一致。
function newest(tasks, conversationId) {
  let index = -1;
  tasks.forEach((task, i) => {
    if (task.conversation_id !== conversationId) return;
    if (index < 0 || sortTime(task) > sortTime(tasks[index])) index = i;
  });
  return index;
}

// 优先挑真列表里已有任务的可见会话，不够再用没任务的可见会话补，均按左栏顺序。
export function pickTargets(visible, tasks) {
  const hasTask = id => tasks.some(task => task.conversation_id === id);
  const [paused, done] = [...visible.filter(hasTask), ...visible.filter(id => !hasTask(id))];
  return { paused, done };
}

// 只改两个目标会话各自最新那条任务的 latest_run，其余任务原样保留；没任务的会话补造一条。
export function rewriteTaskList(body, targets, now) {
  const tasks = [...body.tasks];
  for (const [conversationId, code] of [[targets.paused, 'wall.stop'], [targets.done, null]]) {
    // labelForLatestRun 先看 cancel_requested，要显式清掉。
    const run = { status: 'succeeded', code, cancel_requested: false };
    const index = newest(tasks, conversationId);
    if (index >= 0) {
      tasks[index] = { ...tasks[index], latest_run: { ...tasks[index].latest_run, ...run } };
    } else {
      // 字段名照 api.ts 的 PicoTask / PicoTaskLatestRun。
      tasks.push({
        id: synthetic + conversationId, title: '左栏徽标检查', conversation_id: conversationId,
        workspace_id: null, created_at: now,
        latest_run: {
          id: synthetic + 'run-' + conversationId, ...run, model: null, error: null, user_message: null,
          started_at: now, ended_at: now,
        },
      });
    }
  }
  return { ...body, tasks };
}

// getComputedStyle 回 rgb()/rgba()；认不出的写法直接判失败，不猜。
export function isGreen(css) {
  const match = /^rgba?\((\d+), (\d+), (\d+)/.exec(css);
  assert.ok(match);
  const [r, g, b] = match.slice(1).map(Number);
  return g > r && g > b;
}

async function serve(route, base, state) {
  const request = route.request();
  // check 读到左栏会话之前（含登录时那几次）原样放行。
  if (!state.visible || !isTaskList(base, request.method(), request.url())) return route.fallback();
  const response = await route.fetch();
  // 真列表出错就原样回给页面、不算改写，rewrite 那步等不到改写过的列表会超时判失败。
  if (!response.ok()) return route.fulfill({ response });
  const body = await response.json();
  state.targets ??= pickTargets(state.visible, body.tasks);
  state.rewritten.add(request);
  return route.fulfill({
    status: response.status(),
    json: rewriteTaskList(body, state.targets, new Date().toISOString()),
  });
}

// runLive 的 beforeLogin：登录前挂好拦截，目标会话等 check 读完左栏再定。
export function watchLedger(page, base) {
  page.setDefaultTimeout(120_000);
  const state = {
    readHistory: watchHistory(page, base), visible: null, targets: null, rewritten: new WeakSet(),
  };
  state.ready = page.route(url => url.pathname === tasksPath, route => serve(route, base, state));
  return state;
}

export async function checkLedgerStatus(page, base, capture, errors, state) {
  const items = page.getByTestId('sidebar-task-history').getByTestId('convo-item');
  const badge = id => items.filter({ has: page.locator('[id="' + menuPrefix + id + '"]') })
    .getByTestId('convo-ledger-status');
  const read = async (row, id, label) => {
    const node = badge(id);
    await node.filter({ hasText: label }).waitFor();
    row.text = await node.innerText();
    Object.assign(row, await node.evaluate(el => {
      const style = getComputedStyle(el);
      return { color: style.color, background: style.backgroundColor };
    }));
    assert.equal(row.text, label);
  };
  let paused;
  return runChecks({
    async sidebar(row) {
      await state.ready;
      row.history = (await state.readHistory()).length;
      if (row.history) await items.first().waitFor();
      // 生成中的会话没有菜单按钮，读不到 id，不算可用。
      const ids = await items.locator('[id^="' + menuPrefix + '"]').evaluateAll(
        (nodes, prefix) => nodes.map(node => node.id.slice(prefix.length)), menuPrefix);
      row.visible = ids.length;
      const reason = shortage(ids);
      if (reason) row.reason = reason;
      assert.ok(!reason);
      state.visible = ids;
    },
    async rewrite(row) {
      assert.ok(state.visible);
      // 只认这次改写过的那条，不认改写前就在路上的轮询。
      const [response] = await Promise.all([
        page.waitForResponse(res => state.rewritten.has(res.request())),
        page.reload(),
      ]);
      const { tasks } = await response.json();
      row.synthesized = tasks.filter(task => task.id.startsWith(synthetic)).length;
    },
    async paused(row) {
      assert.ok(state.targets);
      paused = row;
      await read(row, state.targets.paused, PAUSED);
      assert.ok(!isGreen(row.color) && !isGreen(row.background));
    },
    async done(row) {
      assert.ok(state.targets);
      await read(row, state.targets.done, DONE);
      assert.ok(isGreen(row.color) && isGreen(row.background));
      assert.ok(paused?.color && paused.background);
      assert.ok(row.color !== paused.color && row.background !== paused.background);
    },
  }, capture, undefined, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(watchLedger, (page, base, out, token, errors, state) => checkLedgerStatus(
    page, base, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors, state));
}
