#!/usr/bin/env node
/**
 * #1762 · 左栏任务徽标：成功但带暂停码的任务显示琥珀「先停在这里」，正常完成的仍是绿「已完成」；
 * 失败、已停止、仍在处理照旧，没有任务或任务没有运行记录的会话不挂徽标，七种摆在同一页、同一次列表里。
 * 只在浏览器里改写左栏那条任务列表 GET 的响应，不发任何写请求；会话 id 现场从左栏读，不写死。
 * 演练校没有真实暂停过的任务（单次时长上限最短 30 分钟），所以用改写响应代替。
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

// 每个目标会话摆一种情形；label 为 null 的不该挂徽标，run 为 undefined 的连任务都没有。
// run 字段照 api.ts 的 labelForLatestRun 取值，标签照它的返回。
export const CASES = [
  { name: 'paused', run: { status: 'succeeded', code: 'wall.stop' }, label: PAUSED },
  { name: 'done', run: { status: 'succeeded' }, label: DONE },
  { name: 'failed', run: { status: 'failed', code: 'true_pi.stream_closed' }, label: '失败' },
  { name: 'stopped', run: { status: 'succeeded', cancel_requested: true }, label: '已停止' },
  { name: 'running', run: { status: 'running', ended_at: null }, label: '仍在处理…' },
  { name: 'noRun', run: null, label: null },
  { name: 'noTask', label: null },
];

// 左栏 usePicoConversationStatusMap 调 listPicoTasks() 不带参数。带 conversation_id 的是会话内账本，
// /v1/tasks/<id>/... 是单个任务，都原样放行。
export function isTaskList(base, method, href) {
  const url = new URL(href);
  return method === 'GET' && url.origin === base && url.pathname === tasksPath &&
    !url.searchParams.has('conversation_id');
}

// 七种情形各占一条可见会话，同一页里才能逐条对照。
export function shortage(ids) {
  if (ids.length === 0) return '演练号左栏一条会话都没有，无从核对任务徽标';
  if (ids.length < CASES.length) {
    return '演练号左栏只有 ' + ids.length + ' 条会话，凑不齐 ' + CASES.length + ' 种徽标对照';
  }
  return null;
}

// 优先挑真列表里已有任务的可见会话（「没有任务」那条才真把徽标拿掉），不够再用没任务的补，均按左栏顺序。
export function pickTargets(visible, tasks) {
  const hasTask = id => tasks.some(task => task.conversation_id === id);
  const ordered = [...visible.filter(hasTask), ...visible.filter(id => !hasTask(id))];
  return Object.fromEntries(CASES.map(({ name }, i) => [name, ordered[i]]));
}

// 目标会话原有的任务全拿掉，按情形各补一条；别的会话的任务原样保留。
export function rewriteTaskList(body, targets, now) {
  const ids = new Set(Object.values(targets));
  const tasks = body.tasks.filter(task => !ids.has(task.conversation_id));
  for (const { name, run } of CASES) {
    if (run === undefined) continue;
    const conversationId = targets[name];
    // 字段名照 api.ts 的 PicoTask / PicoTaskLatestRun。
    tasks.push({
      id: synthetic + conversationId, title: '左栏徽标检查', conversation_id: conversationId,
      workspace_id: null, created_at: now,
      latest_run: run && {
        id: synthetic + 'run-' + conversationId, code: null, cancel_requested: false, model: null,
        error: null, user_message: null, started_at: now, ended_at: now, ...run,
      },
    });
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
  const item = id => items.filter({ has: page.locator('[id="' + menuPrefix + id + '"]') });
  const badge = id => item(id).getByTestId('convo-ledger-status');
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
  const shown = {};
  const steps = {};
  // 按 CASES 顺序核：挂徽标的先等到改写后的标签，最后两条再数徽标，免得读到改写前的样子。
  for (const { name, label } of CASES) {
    steps[name] = async row => {
      assert.ok(state.targets);
      const id = state.targets[name];
      if (label === null) {
        await item(id).waitFor();
        row.badges = await badge(id).count();
        assert.equal(row.badges, 0);
        return;
      }
      await read(row, id, label);
      shown[name] = row;
      const green = isGreen(row.color) && isGreen(row.background);
      assert.ok(name === 'done' ? green : !isGreen(row.color) && !isGreen(row.background));
      if (name === 'done') {
        const paused = shown.paused;
        assert.ok(paused?.color && paused.background);
        assert.ok(row.color !== paused.color && row.background !== paused.background);
      }
    };
  }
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
    ...steps,
  // 收尾先撤拦截：关浏览器时还在路上的轮询不再触发 route.fetch（#1762 第 2 轮验收）。
  }, capture, () => page.unrouteAll({ behavior: 'ignoreErrors' }), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(watchLedger, (page, base, out, token, errors, state) => checkLedgerStatus(
    page, base, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors, state));
}
