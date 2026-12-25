import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { loadPlaywright } from './lib.mjs';

test('daily #1799 and the manual command use the same drill teacher as the workbench', () => {
  const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const name = 'p-workbench-failpaths-live';
  const cmd = daily.find(line => line.startsWith('p-workbench-ui-live · ')).split(' · ')[2]
    .replace('p-workbench-ui-live', name);
  assert.deepEqual(daily.filter(line => line.startsWith(name + ' · ')), [name + ' · #1799 · ' + cmd]);
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(cmd.replace(' --out /out', '')));
});

// The broken page shows the notices but loses drafts and saves, misreports empty results,
// drops instructions, changes a binding line, leaks or hides errors and mistakes the placeholder for a saved title.
const workspace = `
  <textarea id="draft" placeholder="发布与项目相关的留言"></textarea><button id="publish">发布</button>
  <div id="notes"></div>
  <textarea id="instruction" placeholder="例如：回答使用中文，优先生成表格…"></textarea>
  <button id="saveInstruction">保存指令</button>
  <button>计划</button><div data-testid="plan-col-doing"><span id="card">备课</span>
    <button id="pause">已暂停</button></div><div id="paused" data-testid="plan-col-paused"></div>
  <button>新建文件夹</button><input id="folder" placeholder="文件夹名称"><button id="create">创建</button>
  <p id="toast"></p><button id="assets">资产</button><button id="retry">从任务收集产物</button>
  <div id="list"></div><p id="notice"></p>
  <script>
    fetch('/api/pico/task-conversations/sync', {method: 'POST'});
    const pid = location.pathname.split('/').pop();
    const chats = fetch('/api/convos?projectId=' + pid).then(r => r.json());
    function save(field, value) {
      try { localStorage.setItem('pico:project' + field + ':' + pid, value); }
      catch (e) {
        if (e.name !== 'QuotaExceededError') throw e;
        toast.textContent = '没存上：浏览器存储写不进（可能已满或被禁用）';
        setTimeout(() => toast.textContent = '', 500);
        return false;
      }
      if (broken) localStorage.removeItem('pico:project' + field + ':' + pid);
      return true;
    }
    publish.onclick = () => {
      if (save('Notes', JSON.stringify([{text: draft.value}]))) {
        notes.innerHTML = '<div data-testid="workspace-note-item"><p>' + draft.value + '</p></div>';
        draft.value = '';
      } else if (broken) draft.value = '';
    };
    saveInstruction.onclick = () => save('Instruction', instruction.value);
    pause.onclick = async () => {
      const id = (await chats).conversations[0].conversationId;
      if (save('Plan', JSON.stringify({[id]: 'paused'}))) paused.append(card);
    };
    create.onclick = () => {
      if (save('AssetFolders', JSON.stringify([folder.value])))
        list.innerHTML += '<div data-testid="workspace-asset-row"><span>' + folder.value + '</span></div>';
    };
    assets.onclick = retry.onclick = async () => {
      const url = '/api/pico/v1/tasks';
      const {tasks} = await (await fetch(url)).json();
      const results = await Promise.all(tasks.map(task => fetch(url + '/' + task.id)));
      const files = await Promise.all(results.filter(r => r.ok).map(r => r.json()));
      const failed = results.some(r => r.status === 503);
      list.innerHTML = files.map(f => '<div data-testid="workspace-asset-row">' + f.artifacts[0].title + '</div>').join('');
      notice.textContent = failed ? '有 1 个任务的产物没读出来，可点「从任务收集产物」重试'
        : '已从 ' + tasks.length + ' 个项目任务刷新 ' + list.childElementCount + ' 个产物';
      if (broken && failed && !list.childElementCount) list.innerHTML += '<p>暂无文件产物</p>';
    };
  </script>`;

const chat = `
  <div id="project-landing-select"></div><textarea id="pico-wb-home-input"></textarea>
  <button id="send">发送</button><div class="agent-turn"><div role="alert" id="bubble"></div></div>
  <div data-testid="chat-title" id="header"></div><div data-testid="sidebar-task-history">
    <div data-testid="convo-item"><button id="otherMenu"></button><span data-testid="convo-title" id="other"></span></div>
    <div data-testid="convo-item"><button id="menu"></button><span data-testid="convo-title" id="side"></span></div>
  </div><div id="toast"></div>
  <button id="toggle" data-testid="result-panel-toggle">结果区</button>
  <div id="banner" data-testid="result-status-banner" hidden></div>
  <input hidden data-testid="chat-title-input" id="draft">
  <button hidden role="menuitem" id="rename">重命名</button>
  <input hidden aria-label="新对话标题" id="sidebarDraft">
  <script>
    fetch('/api/convos?projectId=unassigned').then(r => r.json()).then(({conversations}) => {
      for (const chat of conversations) {
        otherMenu.id = 'conversation-menu-' + chat.conversationId;
        other.textContent = chat.title;
        other.onclick = () => {
          history.pushState({}, '', '/c/' + chat.conversationId);
          header.textContent = '新对话';
          banner.hidden = true;
        };
      }
    });
    const project = new URLSearchParams(location.search).get('projectId');
    if (project) fetch('/api/projects/' + project).then(r => r.json()).then(p =>
      document.querySelector('#project-landing-select').textContent = p.name);
    send.onclick = async () => {
      const input = document.querySelector('textarea');
      let text = input.value;
      try {
        if (project) {
          const instruction = localStorage.getItem('pico:projectInstruction:' + project);
          const raw = localStorage.getItem('pico:projectBindings:' + project);
          const lines = ['【项目上下文（可审计）】', '项目指令：' + instruction];
          if (raw !== 'null' && raw !== '{bad') {
            const {expert, skill, connector} = JSON.parse(raw);
            lines.push('绑定专家：' + expert + '（仅作为角色与方法偏好，不授予额外权限）',
              '绑定技能：' + skill + '（仅作为任务方法提示，不代表已执行）',
              '绑定连接器：' + connector + '（仅作为受限上下文；不得视为已连接、已授权或可调用工具）');
            if (broken) lines[2] += ' ';
          } else if (broken) lines.pop();
          text = [...lines, '仅可使用本会话中已真实配置并授权的工具；不得根据以上名称臆造工具调用或访问能力。', text].join('\\n');
        }
      }
      catch (e) {
        if (e.name !== 'SecurityError') throw e;
        alert('浏览器存储读不出来，项目指令等上下文拼不上，这条没发出去，可调整浏览器设置后重发。');
        if (broken) input.value = '';
        return;
      }
      const post = (url, body) => fetch(url, {method: 'POST', body: JSON.stringify(body)});
      const title = input.value;
      const {conversationId} = await (await post('/api/agents/chat/agents', {text})).json();
      const pending = 'pending_' + crypto.randomUUID();
      const tasks = '/api/pico/v1/tasks';
      const binding = post(tasks + '/rebind-conversation', {from_conversation_id: pending, to_conversation_id: conversationId});
      const list = async id => (await fetch(tasks + '?conversation_id=' + id)).json();
      const [task] = (await list(conversationId)).tasks;
      if (!task) await list(pending);
      await binding;
      history.replaceState({}, '', '/c/' + conversationId);
      side.onclick = () => {
        history.pushState({}, '', '/c/' + conversationId);
        header.textContent = side.textContent;
      };
      menu.id = 'conversation-menu-' + conversationId;
      header.textContent = side.textContent = title;
      let saved = title;
      const edit = box => {
        box.hidden = false;
        box.value = saved;
        box.focus();
        box.onkeydown = async e => {
          if (e.key === 'Escape') box.hidden = true;
          if (e.key !== 'Enter') return;
          if (box.value === saved) {
            box.hidden = true;
            return;
          }
          const res = await post('/api/convos/update', {arg:{conversationId, title:box.value}});
          saved = header.textContent = side.textContent = (await res.json()).title;
          if (!banner.hidden) banner.textContent = saved;
          box.hidden = true;
        };
      };
      header.onclick = () => edit(draft);
      document.getElementById('conversation-menu-' + conversationId).onclick = () => rename.hidden = false;
      rename.onclick = () => edit(sidebarDraft);
      post('/api/convos/update', {arg:{conversationId, title}}).then(r => {
        if (r.ok) {
          if (broken) side.textContent = 'New Chat';
          return;
        }
        if (saved !== title && !broken) return;
        toast.textContent = '对话标题没存上，已改回未命名，可点标题重新命名';
        header.textContent = oldTitles && task ? '新对话' : '未命名';
        side.textContent = oldTitles && task ? 'New Chat' : '未命名';
        saved = broken && task ? '未命名' : '';
        for (const box of [draft, sidebarDraft]) {
          if (!box.hidden && (broken ? box.value !== title : box.value === title)) box.value = '';
        }
        toggle.onclick = () => {
          banner.hidden = false;
          banner.textContent = saved || task.title;
        };
      });
      const sse = await (await fetch('/api/agents/chat/stream/' + conversationId)).text();
      const raw = JSON.parse(sse.split('event: error\\ndata: ')[1]).error;
      const message = JSON.parse(raw).error.message;
      bubble.textContent = message.length > 200
        ? (broken ? '服务暂时出错，请稍后重试。' : message.slice(0, 199) + '…')
        : message + (broken && !project ? raw : '');
    };
  </script>`;

for (const mode of ['normal', 'broken', 'old titles']) {
  const broken = mode !== 'normal';
  test(broken ? 'rejects each misleading result: ' + mode : 'checks failures, retries and exact project prefixes', async t => {
    const { checkFailpaths, interceptSync } = await import('./p-workbench-failpaths-live.mjs');
    const browser = await loadPlaywright().chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
    t.after(() => browser.close());
    const page = await browser.newPage();
    page.setDefaultTimeout(2000);
    const errors = [], leaks = [];
    page.on('console', msg => { if (msg.type() === 'error') errors.push('console'); });
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (!route.request().isNavigationRequest()) {
        leaks.push(url.pathname + url.search);
        return route.abort();
      }
      const body = url.pathname.startsWith('/projects/') ? workspace : chat;
      const flags = '<script>const broken=' + broken + ', oldTitles=' + (mode === 'old titles') + '</script>';
      return route.fulfill({ contentType: 'text/html; charset=utf-8', body: flags + body });
    });
    const base = 'https://pico.invalid';
    await interceptSync(page, base);
    const report = await checkFailpaths(page, base, async () => {}, errors);
    assert.deepEqual([leaks, errors], [[], []]);
    assert.equal(report.cleanup, 'PASS');
    assert.deepEqual(report.checks.map(row => row.name), [
      'noteWrite', 'detailRetry', 'instructionWrite', 'planWrite', 'folderWrite', 'storageRead',
      'nullBinding', 'invalidBinding', 'validBinding', 'longError', 'objectError', 'titleSave',
      'headerUntouched', 'headerDraft', 'sidebarUntouched', 'sidebarDraft', 'titlePendingRename', 'titleSuccess',
    ]);
    for (const row of report.checks) assert.equal(row.status, broken ? 'FAIL' : 'PASS', JSON.stringify(row));
    if (broken) assert.deepEqual(report.checks.slice(-7).map(row => row.step),
      [mode === 'old titles' ? 'rollback' : 'task-title', 'draft', 'draft', 'draft', 'draft', 'late-failure', 'saved']);
    assert.equal(report.exitCode, Number(broken));
  });
}
