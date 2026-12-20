import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { after, before, test } from 'node:test';
import { loadPlaywright } from './lib.mjs';
import { checkComposer, prepareComposer } from './p-workbench-composer-live.mjs';
import zh from '../../apps/librechat/client/src/locales/zh-Hans/translation.json' with { type: 'json' };

let browser;
before(async () => {
  browser = await loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
});
after(async () => browser?.close());

async function exercise(t, fault = '', initial = 'pico-deep') {
  const page = await browser.newPage();
  t.after(() => page.close());
  const errors = [];
  page.on('pageerror', () => errors.push('pageerror'));
  page.on('console', msg => {
    if (msg.type() !== 'error') return;
    // The two broken connections already fail the upload check.
    if (['network', 'lost'].includes(fault) && msg.location().url === base + '/api/files' &&
      msg.text().includes('net::ERR_FAILED')) return;
    errors.push('console');
  });
  const uploaded = [];
  const transfers = [];
  const removedTransfers = [];
  let retainedOnce = false;
  const deleted = [];
  const files = new Map([['file-old', { file_id: 'file-old', temp_file_id: 'old', filepath: '/old' }]]);
  const unexpected = [];
  const server = createServer(async (request, response) => {
    const url = new URL(request.url, base);
    if (['/api/files', '/api/files/images'].includes(url.pathname)) {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const body = Buffer.concat(chunks);
      response.setHeader('content-type', 'application/json');
      if (request.method === 'GET') {
        if (fault === 'auto-removed' && files.delete(uploaded[0])) deleted.push(uploaded[0]);
        return response.end(JSON.stringify([...files.values()]));
      }
      if (request.method === 'DELETE') {
        for (const { file_id } of JSON.parse(body).files) {
          if (transfers.includes(file_id)) {
            if (fault === 'retained-once' && !retainedOnce) {
              retainedOnce = true;
              continue;
            }
            removedTransfers.push(file_id);
            files.delete(file_id);
          } else {
            deleted.push(file_id);
            if (fault !== 'retained') files.delete(file_id);
          }
        }
        return response.end(JSON.stringify({
          message: fault === 'delete' && deleted.length
            ? 'Nothing provided to delete' : 'Files deleted successfully',
        }));
      }
      const form = await new Response(body, { headers: request.headers }).formData();
      const { name, type } = form.get('file');
      if (name === 'failed.log') unexpected.push(name);
      const transfer = name === 'drop.log' || type === 'image/png';
      if (fault === 'network' && form.get('file').name === 'second.log') return response.destroy();
      const id = 'file-' + (uploaded.length + transfers.length + 1);
      (transfer ? transfers : uploaded).push(id);
      const file = {
        file_id: id, temp_file_id: form.get('file_id'), filepath: '/uploads/' + id,
        message: 'Agent file uploaded and processed successfully',
      };
      files.set(id, file);
      if (transfer) return response.end(JSON.stringify(file));
      if (fault === 'lost' && uploaded.length === 2) return response.destroy();
      if (uploaded.length === 2) return response.end(JSON.stringify(file));
      response.setHeader('content-type', 'text/event-stream');
      return response.end('event:data\nid:1\ndata:' + JSON.stringify(file) + '\n\n');
    }
    if (url.pathname.startsWith('/api/messages/')) {
      response.setHeader('content-type', 'application/json');
      return response.end(JSON.stringify([{ messageId: url.pathname.split('/').pop() }]));
    }
    if (!url.pathname.startsWith('/c/')) {
      unexpected.push(url.pathname);
      return response.writeHead(404).end();
    }
    response.setHeader('content-type', 'text/html; charset=utf-8');
    response.end(`
        <link rel="icon" href="data:,">
        <div data-testid="sidebar-task-history">
          ${['A', 'B'].map(id => `<div data-testid="convo-item">
            <button data-testid="convo-title" onclick="openChat(this)">${id}</button>
            <span id="conversation-menu-${id}"></span></div>`).join('')}
        </div>
        <button data-testid="new-chat-button" onclick="newChat()">New</button>
        <main></main>
        <div data-testid="pico-wb-home-composer">
          ${fault === 'empty-row' ? '<div class="mx-2 mt-2 flex flex-wrap gap-2"><div></div></div>' : ''}
          <div data-testid="composer-one-row">
            <textarea id="pico-wb-home-input" data-testid="text-input"></textarea>
          </div>
          <button data-testid="composer-plan-toggle" aria-pressed="false">Plan</button>
          <button data-testid="composer-plus-mode-pico-fast">Fast</button>
          <button data-testid="composer-plus-mode-pico-deep">Deep</button>
          <button data-testid="composer-plus" onclick="picker.click()">+</button>
          <button data-testid="send-button" disabled>Send</button>
          <input hidden id="picker" type="file">
        </div>
        <script>
          const fault = ${JSON.stringify(fault)};
          if (fault === 'sync') fetch('/api/pico/task-conversations/sync', { method: 'POST' });
          const modeKey = 'pico:modelMode';
          const input = document.querySelector('textarea');
          const plus = document.querySelector('[data-testid=composer-plus]');
          const send = document.querySelector('[data-testid=send-button]');
          send.onclick = () => { throw Error('unexpected click'); };
          const syncButtons = () => {
            send.disabled = !input.value || fault === 'mobile-disabled';
            if (fault === 'mobile-plus-blocked') plus.disabled = window.innerWidth <= 390 && !input.value;
          };
          syncButtons();
          input.oninput = syncButtons;
          if (fault === 'mobile-clipped') {
            document.head.insertAdjacentHTML('beforeend',
              '<style>@media(max-width:390px){textarea{margin-left:350px}}</style>');
          }
          if (fault === 'mobile-below') {
            document.head.insertAdjacentHTML('beforeend',
              '<style>@media(max-width:390px){main{height:120vh}}</style>');
          }
          const chat = location.pathname.split('/').pop();
          if (chat !== 'new') {
            input.id = 'prompt-textarea';
            fetch('/api/agents/chat/status/' + chat).then(res => res.json()).then(status => {
              if (!status.active) return;
              fetch('/api/agents/chat/stream/' + status.streamId + '?resume=true');
              send.disabled = false;
              send.dataset.testid = 'stop-generation-button';
              input.oninput = () => {
                if (fault === 'no-send' || (!input.value && fault === 'no-stop')) return;
                send.dataset.testid = input.value ? 'during-run-send-button' : 'stop-generation-button';
              };
            });
          }
          const plan = document.querySelector('[data-testid=composer-plan-toggle]');
          const main = document.querySelector('main');
          const modes = document.querySelectorAll('[data-testid^=composer-plus-mode-]');
          if (!sessionStorage.visited && ${JSON.stringify(initial)}) {
            localStorage[modeKey] = ${JSON.stringify(initial)};
          }
          if (sessionStorage.visited && fault === 'preference') localStorage[modeKey] = 'pico-deep';
          sessionStorage.visited = '1';
          function displayMode() {
            for (const button of modes) {
              button.ariaPressed = String(button.dataset.testid ===
                'composer-plus-mode-' + (localStorage[modeKey] || 'pico-fast'));
              button.onclick = () => {
                localStorage[modeKey] = button.dataset.testid.slice('composer-plus-mode-'.length);
                displayMode();
              };
            }
          }
          displayMode();
          plan.onclick = () => plan.ariaPressed = String(plan.ariaPressed !== 'true');
          async function openChat(button) {
            const id = button.textContent;
            history.pushState({}, '', '/c/' + id);
            document.querySelector('[aria-current]')?.removeAttribute('aria-current');
            button.setAttribute('aria-current', 'page');
            input.id = 'chat';
            if (fault !== 'leak') plan.ariaPressed = 'false';
            await fetch('/api/messages/' + id);
            main.innerHTML = '<div class="message-render" id="' + id + '">message</div>';
          }
          function newChat() {
            history.pushState({}, '', '/c/new');
            input.id = 'pico-wb-home-input';
            if (fault !== 'reset') plan.ariaPressed = 'false';
          }
          if (fault === 'materials') main.innerHTML = '<div data-testid="composer-materials-panel">bar</div>';
          if (fault === 'attachment') main.innerHTML = '<div data-testid="composer-attached-file">file</div>';
          if (fault === 'error') input.onpaste = () => { throw Error('paste'); };
          if (fault === 'paste') input.onpaste = () => input.value += '\\n';
          let temporary = false;
          document.onkeydown = e => {
            if (e.ctrlKey && e.shiftKey && e.code === 'KeyY') {
              temporary = !temporary;
              localStorage.isTemporary = String(temporary);
            }
          };
          let count = 0;
          picker.onchange = () => {
            if (fault === 'no-post' && picker.files[0].name === 'failed.log') {
              main.textContent = ${JSON.stringify(zh.com_error_files_upload)};
              return;
            }
            attach(picker.files[0]);
          };
          input.addEventListener('paste', e => {
            const file = e.clipboardData.files[0];
            const source = chat === 'new' ? 'image' : 'chat-image';
            if (file && fault !== 'no-' + source) attach(file, source);
          });
          input.ondrop = e => {
            e.preventDefault();
            if (fault !== 'no-drop') attach(e.dataTransfer.files[0], 'drop');
          };
          function attach(file, source) {
            const chip = document.createElement('div');
            chip.dataset.testid = 'composer-attached-file';
            chip.dataset.filename = file.name;
            chip.textContent = file.name;
            if (!file.size) {
              main.textContent = ${JSON.stringify(zh.com_error_files_empty)};
              if (fault === 'false-success') main.append(chip);
              return;
            }
            const form = new FormData();
            form.append('endpoint', 'openAI');
            form.append('file_id', crypto.randomUUID());
            form.append('file', file);
            if (temporary) form.append('isTemporary', 'true');
            if ((!temporary && fault !== 'missing') || (temporary && fault === 'temporary')) {
              form.append('conversationId', fault === 'different' ? 'pending_' + count : 'pending_same');
            }
            if (fault !== 'flag' || source) form.append('message_file', 'true');
            count++;
            const xhr = new XMLHttpRequest();
            xhr.open('POST', file.type === 'image/png' ? '/api/files/images' : '/api/files');
            xhr.onload = () => {
              if (xhr.status >= 400) {
                if (fault !== 'no-toast') main.textContent = ${JSON.stringify(zh.com_error_files_upload)};
                if (fault === 'failed-chip') input.after(chip);
                return;
              }
              input.after(chip);
              if (!source) return;
              const remove = document.createElement('button');
              remove.textContent = ${JSON.stringify(zh.com_ui_attach_remove)};
              remove.onclick = () => {
                if (fault !== source + '-stuck') chip.remove();
                if (fault !== source + '-not-deleted') fetch('/api/files', {
                  method: 'DELETE', body: JSON.stringify({ files: [JSON.parse(xhr.responseText)] }),
                });
              };
              chip.append(remove);
            };
            xhr.send(form);
          };
        </script>`);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const base = 'http://127.0.0.1:' + server.address().port;
  await prepareComposer(page, base);
  page.context().setDefaultTimeout(1500);
  await page.goto(base + '/c/new');
  const viewport = page.viewportSize();
  const report = await checkComposer(page, base, async filename => {
    if (filename === 'mobile.png') assert.equal(page.viewportSize().width, 390);
    else assert.deepEqual(page.viewportSize(), viewport);
  }, errors, 'test-token');
  assert.deepEqual(unexpected, []);
  assert.deepEqual(deleted.sort(), uploaded.sort());
  assert.deepEqual(removedTransfers.sort(), transfers.sort());
  assert.equal(await page.evaluate(() => localStorage.getItem('pico:modelMode')), initial);
  assert.ok(files.has('file-old'));
  assert.equal(report.cleanup, ['delete', 'retained'].includes(fault) ? 'FAIL' : 'PASS', JSON.stringify(report));
  return { report, uploaded, transfers };
}

test('real multipart posts, temporary chat, switch, reload and cleanup', async t => {
  const { report, uploaded, transfers } = await exercise(t, '', null);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.equal(uploaded.length, 3);
  assert.equal(transfers.length, 3);
  for (const name of ['uploadFailure', 'pasteImage', 'drop', 'running', 'chatPasteImage', 'mobile']) {
    assert.ok(report.checks.some(row => row.name === name && row.status === 'PASS'));
  }
});

test('task sync never reaches the server on login or subsequent navigation', async t => {
  const { report } = await exercise(t, 'sync');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

test('a file already removed on navigation stays removed', async t => {
  const { report } = await exercise(t, 'auto-removed');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

for (const [fault, check] of [
  ['missing', 'uploads'], ['different', 'uploads'], ['temporary', 'uploads'],
  ['empty-row', 'empty'], ['lost', 'uploads'],
  ['flag', 'uploads'], ['reset', 'plan'], ['leak', 'plan'], ['preference', 'mode'],
  ['false-success', 'rejected'], ['paste', 'empty'], ['materials', 'empty'], ['attachment', 'empty'],
  ['error', 'empty'], ['network', 'uploads'],
  ['no-post', 'uploadFailure'], ['no-toast', 'uploadFailure'], ['failed-chip', 'uploadFailure'],
  ['no-image', 'pasteImage'], ['image-stuck', 'pasteImage'], ['image-not-deleted', 'pasteImage'],
  ['no-chat-image', 'chatPasteImage'], ['chat-image-stuck', 'chatPasteImage'],
  ['retained-once', 'pasteImage'], ['mobile-below', 'mobile'],
  ['no-drop', 'drop'], ['drop-stuck', 'drop'], ['drop-not-deleted', 'drop'],
  ['no-send', 'running'], ['no-stop', 'running'],
  ['mobile-clipped', 'mobile'], ['mobile-disabled', 'mobile'], ['mobile-plus-blocked', 'mobile'],
]) {
  test(fault + ' fails ' + check + ' and still cleans up', async t => {
    const { report } = await exercise(t, fault);
    assert.equal(report.exitCode, 1);
    assert.deepEqual(report.checks.filter(row => row.status === 'FAIL').map(row => row.name),
      [check], JSON.stringify(report));
  });
}

for (const fault of ['delete', 'retained']) {
  test(fault + ' fails cleanup after all removals and restores the mode', async t => {
    const { report, uploaded } = await exercise(t, fault);
    assert.equal(uploaded.length, 3);
    assert.ok(report.checks.every(row => row.status === 'PASS'));
    assert.equal(report.exitCode, 1);
  });
}
