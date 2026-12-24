#!/usr/bin/env node
/** #1799 · 演练校工作台。项目、任务、会话和写回都在浏览器内模拟。 */
import assert from 'node:assert/strict';
import { randomBytes, randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { gotoRetry, sendPrompt, shot } from './lib.mjs';
import { expectFailedLoads } from './p-workbench-projects-live.mjs';
import { copy as renameCopy, isRenameSave } from './p-workbench-rename-live.mjs';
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
  const defaultChat = id => ({ conversationId: id, title: 'New Chat', endpoint: 'openAI',
    model: 'pico-fast', updatedAt: new Date().toISOString() });
  const other = defaultChat(randomUUID());
  await page.route(base + '/api/convos?projectId=unassigned', json({ conversations: [other], nextCursor: null }));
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
  const task = { id: randomUUID(), title: '三班数学备课', conversation_id: conversationId };
  const prompt = '帮我整理备课计划';
  const description = '上游拒绝了这次请求';
  const instruction = '先给结论，再列风险';
  const update = base + '/api/convos/update';
  const writes = [];
  const submissions = [];
  let activeId;
  await page.route(url => url.origin === base && /^\/api\/agents\/chat(?:\/[^/]+)?$/.test(url.pathname), route => {
    if (route.request().method() !== 'POST') return route.fallback();
    submissions.push(route.request().postDataJSON().text);
    return route.fulfill({ json: { streamId: activeId, conversationId: activeId } });
  });
  // 正式会话先读到空列表时，绑定完成前还会查这次发送的草稿。
  const emptyTasks = id => page.route(taskList + '?conversation_id=' + encodeURIComponent(id), json({ tasks: [] }));
  await page.route(taskList + '/rebind-conversation', async route => {
    const { from_conversation_id, to_conversation_id } = route.request().postDataJSON();
    if (to_conversation_id === activeId) await emptyTasks(from_conversation_id);
    return route.fulfill({ json: { updated: 0 } });
  });
  // 先看到两处首句再让写回失败，防止初始的空标题蒙混过关。
  const gates = new Map([[conversationId, Promise.withResolvers()]]);
  const writesFor = id => writes.filter(arg => arg.conversationId === id);
  await page.route(update, async route => {
    const { arg } = route.request().postDataJSON();
    writes.push(arg);
    const gate = gates.get(arg.conversationId);
    if (!gate || writesFor(arg.conversationId).length !== 1) {
      return route.fulfill({ status: 201, json: arg });
    }
    await gate.promise;
    await route.fulfill({ status: 500, json: { error: 'title save failed' } });
  });

  const home = page.locator('#pico-wb-home-input');
  const text = value => page.getByText(value, { exact: true });
  const header = page.getByTestId('chat-title');
  const sidebarTitle = id => page.getByTestId('sidebar-task-history').getByTestId('convo-item')
    .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') }).getByTestId('convo-title');
  const titleError = text('对话标题没存上，已改回未命名，可点标题重新命名');
  const draft = page.getByTestId('chat-title-input');
  async function editSidebar(id) {
    await page.locator('[id="conversation-menu-' + id + '"]').click();
    await page.getByRole('menuitem', { name: renameCopy.rename, exact: true }).click();
    return page.getByRole('textbox', { name: renameCopy.input, exact: true });
  }
  async function titleResponse(id, title, status, action) {
    const [response] = await Promise.all([page.waitForResponse(isRenameSave), action()]);
    assert.deepEqual(response.request().postDataJSON().arg, { conversationId: id, title });
    assert.equal(response.status(), status);
    assert.equal(await response.finished(), null);
    await page.evaluate(() => new Promise(resolve =>
      requestAnimationFrame(() => requestAnimationFrame(resolve))));
  }
  async function checkTitles(id, title) {
    assert.equal((await header.innerText()).trim(), title);
    assert.equal((await sidebarTitle(id).innerText()).trim(), title);
    assert.equal(await titleError.count(), 0);
  }
  const button = name => page.getByRole('button', { name, exact: true });
  const stored = field => page.evaluate(key => localStorage.getItem(key), 'pico:project' + field + ':' + pid);
  // 每次只拒绝目标键的第一次写入。等上一条提示消失，免得误认成下一次的提示。
  async function retryWrite(field, submit, unchanged) {
    const toast = text('没存上：浏览器存储写不进（可能已满或被禁用）');
    await toast.waitFor({ state: 'hidden' });
    await page.evaluate(target => {
      const save = Storage.prototype.setItem;
      Storage.prototype.setItem = function (key, value) {
        if (key !== target) return save.call(this, key, value);
        Storage.prototype.setItem = save;
        throw new DOMException('quota', 'QuotaExceededError');
      };
    }, 'pico:project' + field + ':' + pid);
    await submit.click();
    await toast.waitFor();
    assert.equal(await stored(field), null);
    await unchanged();
    await submit.click();
    return stored(field);
  }

  const openProject = async () => {
    await page.evaluate(id => sessionStorage.setItem('pico:activeProjectId', id), pid);
    await gotoRetry(page, base + '/c/new?projectId=' + pid);
    await page.locator('#project-landing-select').filter({ hasText: project.name }).waitFor();
  };
  const bubble = page.locator('.agent-turn [role="alert"]');
  async function chatReads(id) {
    await page.route(base + '/api/convos/' + id, json(defaultChat(id)));
    await page.route(base + '/api/agents/chat/status/' + id, json({ active: false }));
    await page.route(base + '/api/pico/v1/usage/tokens?conversation_id=' + id, json({ turns: [] }));
    await page.route(base + '/api/messages/' + id, json([]));
    await page.route(base + '/api/share/link/' + id, json({ conversationId: id, success: false }));
    await page.route(url => url.pathname === '/api/agents/tools/calls' &&
      url.searchParams.get('conversationId') === id, json([]));
  }
  await chatReads(other.conversationId);
  await emptyTasks(other.conversationId);
  async function send(id, message) {
    const before = submissions.length;
    const raw = JSON.stringify({ error: { message } });
    activeId = id;
    if (id === conversationId) {
      await page.route(taskList + '?conversation_id=' + id, json({ tasks: [task] }));
      await page.route(taskList + '/' + task.id + '/runs', json({ runs: [] }));
      await page.route(taskList + '/' + task.id, json({ task, artifacts: [] }));
      await page.route(base + '/api/pico/v1/artifacts?conversation_id=' + id, json({ artifacts: [] }));
      await page.route(base + '/api/pico/v1/changes?task_id=' + task.id, json({ changes: [] }));
      await page.route(base + '/api/pico/v1/memory', json({ files: [] }));
    } else {
      await emptyTasks(id);
    }
    await chatReads(id);
    // created 之后才发 error，否则客户端会移除还没建好的侧栏会话。
    const created = JSON.stringify({ created: true, message: { conversationId: id } });
    await page.route(url => url.pathname === '/api/agents/chat/stream/' + id, route =>
      route.fulfill({ contentType: 'text/event-stream',
        body: 'event: message\ndata: ' + created + '\n\n' + errorStream(raw) }));
    await sendPrompt(page, prompt);
    await bubble.waitFor();
    assert.equal(submissions.length, before + 1);
    return raw;
  }
  async function checkBinding(raw, lines) {
    await page.evaluate(([id, value, rule]) => {
      localStorage.setItem('pico:projectInstruction:' + id, rule);
      localStorage.setItem('pico:projectBindings:' + id, value);
    }, [pid, raw, instruction]);
    await openProject();
    await send(randomUUID(), description);
    const sent = submissions.at(-1);
    const head = '【项目上下文（可审计）】';
    const expected = [head, '项目指令：' + instruction, ...lines,
      '仅可使用本会话中已真实配置并授权的工具；不得根据以上名称臆造工具调用或访问能力。', prompt].join('\n');
    assert.equal(sent.slice(sent.indexOf(head)), expected);
  }
  async function startPending(row) {
    await gotoRetry(page, base + '/c/new');
    await home.waitFor();
    row.step = 'pending';
    const id = randomUUID();
    gates.set(id, Promise.withResolvers());
    const [first] = await Promise.all([page.waitForRequest(update), send(id, description)]);
    assert.deepEqual(first.postDataJSON().arg, { conversationId: id, title: prompt });
    await sidebarTitle(id).and(text(prompt)).waitFor();
    await header.and(text(prompt)).waitFor();
    return id;
  }
  const failTitle = id => expectFailedLoads(page, errors, update, 500, () =>
    titleResponse(id, prompt, 500, () => gates.get(id).resolve()));

  async function checkDraft(row, sidebar, value) {
    const id = await startPending(row);
    if (!sidebar) await header.click();
    const input = sidebar ? await editSidebar(id) : draft;
    assert.equal(await input.inputValue(), prompt);
    if (value) await input.fill(value);
    row.step = 'rollback';
    await failTitle(id);
    await titleError.waitFor();
    await (sidebar ? header : sidebarTitle(id)).and(text('未命名')).waitFor();
    row.step = 'draft';
    assert.equal(await input.inputValue(), value);
    row.step = 'submit';
    const submit = () => input.press('Enter');
    if (value) await titleResponse(id, value, 201, submit);
    else await submit();
    await input.waitFor({ state: 'hidden' });
    await header.and(text(value || '未命名')).waitFor();
    await sidebarTitle(id).and(text(value || '未命名')).waitFor();
    assert.deepEqual(writesFor(id).map(arg => arg.title), value ? [prompt, value] : [prompt]);
  }
  return runChecks({
    async noteWrite() {
      await gotoRetry(page, base + '/projects/' + pid);
      const box = page.getByPlaceholder('发布与项目相关的留言');
      const notes = page.getByTestId('workspace-note-item');
      await box.fill(prompt);
      const saved = await retryWrite('Notes', button('发布'), async () => {
        assert.equal(await box.inputValue(), prompt);
        assert.equal(await notes.count(), 0);
      });
      assert.equal(JSON.parse(saved)[0].text, prompt);
      await notes.getByText(prompt, { exact: true }).waitFor();
      assert.equal(await box.inputValue(), '');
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
    async instructionWrite() {
      const box = page.getByPlaceholder('例如：回答使用中文，优先生成表格…');
      await box.fill(instruction);
      const saved = await retryWrite('Instruction', button('保存指令'), async () => {
        assert.equal(await box.inputValue(), instruction);
      });
      assert.equal(saved, instruction);
    },
    async planWrite() {
      await button('计划').click();
      const doing = page.getByTestId('plan-col-doing');
      const pause = doing.getByRole('button', { name: '已暂停', exact: true });
      const saved = await retryWrite('Plan', pause, async () => {
        await doing.getByText('备课', { exact: true }).waitFor();
      });
      assert.deepEqual(JSON.parse(saved), { [projectChat]: 'paused' });
      await page.getByTestId('plan-col-paused').getByText('备课', { exact: true }).waitFor();
    },
    async folderWrite() {
      await button('资产').click();
      await button('新建文件夹').click();
      const box = page.getByPlaceholder('文件夹名称');
      const folder = page.getByTestId('workspace-asset-row').getByText('教务归档', { exact: true });
      await box.fill('教务归档');
      const saved = await retryWrite('AssetFolders', button('创建'), async () => {
        assert.equal(await box.inputValue(), '教务归档');
        assert.equal(await folder.count(), 0);
      });
      assert.deepEqual(JSON.parse(saved), ['教务归档']);
      await folder.waitFor();
    },
    async storageRead(row) {
      await openProject();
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
      assert.equal(submissions.length, 0);
    },
    nullBinding: () => checkBinding('null', []),
    invalidBinding: () => checkBinding('{bad', []),
    validBinding: () => checkBinding(JSON.stringify({
      expert: '研究分析', skill: '会议纪要', connector: 'MCP 通用',
    }), [
      '绑定专家：研究分析（仅作为角色与方法偏好，不授予额外权限）',
      '绑定技能：会议纪要（仅作为任务方法提示，不代表已执行）',
      '绑定连接器：MCP 通用（仅作为受限上下文；不得视为已连接、已授权或可调用工具）',
    ]),
    async longError() {
      await gotoRetry(page, base + '/c/new');
      await home.waitFor();
      const long = description + '，请检查文件内容'.repeat(30);
      const raw = await send(randomUUID(), long);
      assert.ok(!(await page.locator('body').innerText()).includes(raw));
      assert.equal((await bubble.innerText()).trim(), long.slice(0, 199) + '…');
    },
    async objectError() {
      await gotoRetry(page, base + '/c/new');
      await home.waitFor();
      const raw = await send(conversationId, description);
      assert.ok(!(await page.locator('body').innerText()).includes(raw));
      assert.equal((await bubble.innerText()).trim(), description);
    },
    async titleSave(row) {
      const side = sidebarTitle(conversationId);
      row.step = 'optimistic';
      await header.and(text(prompt)).waitFor();
      await side.and(text(prompt)).waitFor();
      row.step = 'rollback';
      await expectFailedLoads(page, errors, update, 500, async () => {
        gates.get(conversationId).resolve();
        await titleError.waitFor();
      });
      assert.deepEqual(writesFor(conversationId), [{ conversationId, title: prompt }]);
      await header.and(text('未命名')).waitFor();
      await side.and(text('未命名')).waitFor();
      // 切回会话会重读服务端标题，先核对失败当下的任务名和改名框。
      row.step = 'task-title';
      const toggle = page.getByTestId('result-panel-toggle');
      const banner = page.getByTestId('result-status-banner');
      const taskName = banner.getByText(task.title, { exact: true });
      await toggle.click();
      await taskName.waitFor();
      await capture('title-rollback.png');
      row.step = 'edit';
      await header.click();
      assert.equal(await draft.inputValue(), '');
      await draft.press('Escape');
      const initial = await editSidebar(conversationId);
      assert.equal(await initial.inputValue(), '');
      await initial.press('Escape');
      row.step = 'switch';
      await sidebarTitle(other.conversationId).and(text('New Chat')).click();
      await page.waitForURL(base + '/c/' + other.conversationId);
      await header.and(text('新对话')).waitFor();
      await side.and(text('未命名')).click();
      await page.waitForURL(base + '/c/' + conversationId);
      await header.and(text('未命名')).waitFor();
      await toggle.click();
      await taskName.waitFor();
      row.step = 'manual-title';
      const input = await editSidebar(conversationId);
      assert.equal(await input.inputValue(), '');
      await input.fill('未命名');
      await titleResponse(conversationId, '未命名', 201, () => input.press('Enter'));
      await banner.getByText('未命名', { exact: true }).waitFor();
      assert.deepEqual(writesFor(conversationId).slice(1), [{ conversationId, title: '未命名' }]);
      await header.click();
      assert.equal(await draft.inputValue(), '未命名');
      await draft.press('Escape');
      const renamed = await editSidebar(conversationId);
      assert.equal(await renamed.inputValue(), '未命名');
      await renamed.press('Escape');
    },
    headerUntouched: row => checkDraft(row, false, ''),
    headerDraft: row => checkDraft(row, false, '三班新草稿'),
    sidebarUntouched: row => checkDraft(row, true, ''),
    sidebarDraft: row => checkDraft(row, true, '三班新草稿'),
    async titlePendingRename(row) {
      const pendingId = await startPending(row);
      await header.click();
      const manual = '三班人工改名';
      await draft.fill(manual);
      await titleResponse(pendingId, manual, 201, () => draft.press('Enter'));
      await header.and(text(manual)).waitFor();
      await sidebarTitle(pendingId).and(text(manual)).waitFor();
      row.step = 'late-failure';
      await failTitle(pendingId);
      await checkTitles(pendingId, manual);
      assert.deepEqual(writesFor(pendingId).map(arg => arg.title), [prompt, manual]);
    },
    async titleSuccess(row) {
      await gotoRetry(page, base + '/c/new');
      await home.waitFor();
      const id = randomUUID();
      row.step = 'write';
      await titleResponse(id, prompt, 201, () => send(id, description));
      row.step = 'saved';
      await checkTitles(id, prompt);
      assert.deepEqual(writesFor(id), [{ conversationId: id, title: prompt }]);
    },
  }, capture, () => {
    for (const gate of gates.values()) gate.resolve();
  }, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(interceptSync, async (page, base, out, token, errors, ready) => {
    await ready;
    return checkFailpaths(page, base, name => shot(page, path.join(out, name), { allowSmall: true }), errors);
  });
}
