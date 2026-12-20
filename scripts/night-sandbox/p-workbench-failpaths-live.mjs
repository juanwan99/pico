#!/usr/bin/env node
/** #1799 · 演练校工作台。项目、任务、会话和写回都在浏览器内模拟。 */
import assert from 'node:assert/strict';
import { randomBytes, randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { gotoRetry, sendPrompt, shot } from './lib.mjs';
import { expectFailedLoads } from './p-workbench-projects-live.mjs';
import { errorStream } from './p-workbench-stop-live.mjs';
import { runChecks, runLive } from './p-workbench-ui-live.mjs';

// 登录落到 /c/new 就会同步任务，须在首次导航前注册。
export function interceptSync(page, base) {
  return page.route(base + '/api/pico/task-conversations/sync',
    route => route.fulfill({ json: { created: 0 } }));
}

export async function checkFailpaths(page, base, capture, errors) {
  const pid = randomBytes(12).toString('hex');
  const project = { _id: pid, name: '演练项目 #1799', conversationCount: 1 };
  const projectChat = randomUUID();
  const tasks = ['教案', '课表'].map(title =>
    ({ id: randomUUID(), title, conversation_id: projectChat, workspace_id: null }));
  const taskList = base + '/api/pico/v1/tasks';
  const detail = taskList + '/' + tasks[1].id;
  const json = data => route => route.fulfill({ json: data });
  await page.route(base + '/api/projects/' + pid, json(project));
  await page.route(url => url.origin === base && url.pathname === '/api/projects',
    json({ projects: [project], nextCursor: null }));
  await page.route(base + '/api/convos?projectId=unassigned', json({ conversations: [], nextCursor: null }));
  await page.route(url => url.origin === base && url.pathname === '/api/convos' && url.searchParams.get('projectId') === pid,
    json({ conversations: [{ conversationId: projectChat, title: '备课', chatProjectId: pid }], nextCursor: null }));
  // 只有项目会话列表就绪后的收集才会匹配这两条任务。
  const projectTasks = { tasks };
  await page.route(taskList, json(projectTasks));
  for (const task of tasks) {
    const artifacts = [{ id: randomUUID(), title: task.title + '.pdf', kind: 'pdf' }];
    await page.route(taskList + '/' + task.id, json({ task, artifacts }));
  }

  const conversationId = randomUUID();
  const prompt = '帮我整理备课计划';
  const description = '上游拒绝了这次请求';
  const raw = JSON.stringify({ error: { message: description } });
  const update = base + '/api/convos/update';
  const writes = [];
  let starts = 0;
  await page.route(url => url.origin === base && /^\/api\/agents\/chat(?:\/[^/]+)?$/.test(url.pathname), route => {
    if (route.request().method() !== 'POST') return route.fallback();
    starts++;
    return route.fulfill({ json: { streamId: conversationId, conversationId } });
  });
  await page.route(base + '/api/messages/' + conversationId, json([]));
  // 正式会话先读到空列表时，绑定完成前还会查这次发送的草稿。
  const emptyTasks = id => page.route(taskList + '?conversation_id=' + encodeURIComponent(id), json({ tasks: [] }));
  await emptyTasks(conversationId);
  await page.route(taskList + '/rebind-conversation', async route => {
    const { from_conversation_id, to_conversation_id } = route.request().postDataJSON();
    if (to_conversation_id === conversationId) await emptyTasks(from_conversation_id);
    return route.fulfill({ json: { updated: 0 } });
  });
  await page.route(base + '/api/share/link/' + conversationId, json({ conversationId, success: false }));
  await page.route(url => url.pathname === '/api/agents/tools/calls' &&
    url.searchParams.get('conversationId') === conversationId, json([]));
  // created 之后才发 error，否则客户端会移除还没建好的侧栏会话。
  await page.route(url => url.pathname === '/api/agents/chat/stream/' + conversationId, route =>
    route.fulfill({ contentType: 'text/event-stream', body:
      'event: message\ndata: ' + JSON.stringify({ created: true, message: { conversationId } }) + '\n\n' + errorStream(raw) }));
  // 先看到两处首句再让写回失败，防止初始的空标题蒙混过关。
  const gate = Promise.withResolvers();
  await page.route(update, async route => {
    writes.push(route.request().postDataJSON().arg);
    await gate.promise;
    await route.fulfill({ status: 500, json: { error: 'title save failed' } });
  });

  const home = page.locator('#pico-wb-home-input');
  const text = value => page.getByText(value, { exact: true });
  const button = name => page.getByRole('button', { name, exact: true });
  return runChecks({
    async noteWrite() {
      await gotoRetry(page, base + '/projects/' + pid);
      const box = page.getByPlaceholder('发布与项目相关的留言');
      await box.fill(prompt);
      await page.evaluate(id => {
        const save = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
          if (key === 'pico:projectNotes:' + id) throw new DOMException('quota', 'QuotaExceededError');
          return save.call(this, key, value);
        };
      }, pid);
      await button('发布').click();
      await text('没存上：浏览器存储写不进（可能已满或被禁用）').waitFor();
      assert.equal(await box.inputValue(), prompt);
      assert.equal(await page.getByTestId('workspace-note-item').count(), 0);
    },
    async detailRetry(row) {
      await button('资产').click();
      const rows = page.getByTestId('workspace-asset-row');
      const asset = task => rows.getByText(task.title + '.pdf', { exact: true });
      const collect = button('从任务收集产物');
      const notice = text('有 1 个任务的产物没读出来，可点「从任务收集产物」重试');
      row.step = 'initial';
      for (const task of tasks) await asset(task).waitFor();
      for (const batch of [tasks, tasks.slice(1)]) {
        projectTasks.tasks = batch;
        const n = batch.length;
        row.step = n === 1 ? 'empty' : 'partial';
        await page.route(detail, route => route.fulfill({ status: 503, json: { message: 'unavailable' } }), { times: 1 });
        await expectFailedLoads(page, errors, detail, 503, async () => {
          await collect.click();
          await notice.waitFor();
        });
        assert.equal(await rows.count(), n - 1);
        if (n === 2) await asset(tasks[0]).waitFor();
        assert.doesNotMatch(await page.locator('body').innerText(), /暂无文件产物/);
        await capture('detail-' + row.step + '.png');
        row.step += '-retry';
        await collect.click();
        await text(`已从 ${n} 个项目任务刷新 ${n} 个产物`).waitFor();
        for (const task of batch) await asset(task).waitFor();
        assert.equal(await notice.count(), 0);
      }
    },
    async storageRead(row) {
      await page.evaluate(id => sessionStorage.setItem('pico:activeProjectId', id), pid);
      await gotoRetry(page, base + '/c/new?projectId=' + pid);
      await page.locator('#project-landing-select').filter({ hasText: project.name }).waitFor();
      await page.evaluate(id => {
        const read = Storage.prototype.getItem;
        Storage.prototype.getItem = function (key) {
          if (key === 'pico:projectInstruction:' + id) throw new DOMException('blocked', 'SecurityError');
          return read.call(this, key);
        };
      }, pid);
      await Promise.all([
        page.waitForEvent('dialog').then(async dialog => {
          row.alert = dialog.message();
          await dialog.accept();
        }),
        sendPrompt(page, prompt),
      ]);
      assert.match(row.alert, /浏览器存储读不出来.*没发出去/);
      assert.equal(await home.inputValue(), prompt);
      assert.equal(starts, 0);
    },
    async objectError() {
      await gotoRetry(page, base + '/c/new');
      await home.waitFor();
      await sendPrompt(page, prompt);
      const bubble = page.locator('.agent-turn [role="alert"]');
      await bubble.waitFor();
      assert.equal(starts, 1);
      assert.equal((await bubble.innerText()).trim(), description);
      assert.ok(!(await page.locator('body').innerText()).includes(raw));
    },
    async titleSave(row) {
      const header = page.getByTestId('chat-title');
      const side = page.getByTestId('sidebar-task-history').getByTestId('convo-item')
        .filter({ has: page.locator('[id="conversation-menu-' + conversationId + '"]') }).getByTestId('convo-title');
      row.step = 'optimistic';
      await header.and(text(prompt)).waitFor();
      await side.and(text(prompt)).waitFor();
      row.step = 'rollback';
      await expectFailedLoads(page, errors, update, 500, async () => {
        gate.resolve();
        await text('对话标题没存上，已改回未命名，可点标题重新命名').waitFor();
      });
      assert.deepEqual(writes, [{ conversationId, title: prompt }]);
      await header.and(text('新对话')).waitFor();
      await side.and(text('New Chat')).waitFor();
    },
  }, capture, () => gate.resolve(), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(interceptSync, async (page, base, out, token, errors, ready) => {
    await ready;
    return checkFailpaths(page, base, name => shot(page, path.join(out, name), { allowSmall: true }), errors);
  });
}
