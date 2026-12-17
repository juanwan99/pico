import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { after, before, test } from 'node:test';
import { loadPlaywright } from './lib.mjs';
import { checkComposer } from './p-workbench-composer-live.mjs';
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
  page.context().setDefaultTimeout(1500);
  const errors = [];
  page.on('pageerror', () => errors.push('pageerror'));
  const uploaded = [];
  const deleted = [];
  const unexpected = [];
  const server = createServer(async (request, response) => {
    const url = new URL(request.url, base);
    if (url.pathname === '/api/files') {
      let body = '';
      for await (const chunk of request) body += chunk;
      response.setHeader('content-type', 'application/json');
      if (request.method === 'DELETE') {
        deleted.push(...JSON.parse(body).files.map(file => file.file_id));
        return response.end(JSON.stringify({
          message: fault === 'delete' ? 'Nothing provided to delete' : 'Files deleted successfully',
        }));
      }
      if (fault === 'network' && uploaded.length === 1) return response.destroy();
      const id = 'file-' + (uploaded.length + 1);
      uploaded.push(id);
      const file = {
        file_id: id, filepath: '/uploads/' + id,
        message: fault === 'assistant' ? 'File uploaded and processed successfully'
          : 'Agent file uploaded and processed successfully',
      };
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
          <textarea id="pico-wb-home-input" data-testid="text-input"></textarea>
          <button data-testid="composer-plan-toggle" aria-pressed="false">Plan</button>
          <button data-testid="composer-plus-mode-pico-fast">Fast</button>
          <button data-testid="composer-plus-mode-pico-deep">Deep</button>
          <button data-testid="composer-plus" onclick="picker.click()">+</button>
          <input hidden id="picker" type="file">
        </div>
        <script>
          const fault = ${JSON.stringify(fault)};
          const modeKey = 'pico:modelMode';
          const input = document.querySelector('textarea');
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
          picker.onchange = async () => {
            const file = picker.files[0];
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
            form.append('file', file);
            if (temporary) form.append('isTemporary', 'true');
            if ((!temporary && fault !== 'missing') || (temporary && fault === 'temporary')) {
              form.append('conversationId', fault === 'different' ? 'pending_' + count : 'pending_same');
            }
            if (fault !== 'flag') form.append('message_file', 'true');
            count++;
            const xhr = new XMLHttpRequest();
            xhr.open('POST', '/api/files');
            xhr.onload = () => input.after(chip);
            xhr.send(form);
          };
        </script>`);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const base = 'http://127.0.0.1:' + server.address().port;
  await page.goto(base + '/c/new');
  const report = await checkComposer(page, base, async () => {}, errors);
  assert.deepEqual(unexpected, []);
  assert.deepEqual(deleted.sort(), uploaded.sort());
  assert.equal(await page.evaluate(() => localStorage.getItem('pico:modelMode')), initial);
  assert.equal(report.cleanup, fault === 'delete' ? 'FAIL' : 'PASS', JSON.stringify(report));
  return { report, uploaded };
}

test('real multipart posts, temporary chat, switch, reload and cleanup', async t => {
  const { report, uploaded } = await exercise(t, '', null);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.equal(uploaded.length, 3);
});

for (const [fault, check] of [
  ['missing', 'uploads'], ['different', 'uploads'], ['temporary', 'uploads'],
  ['assistant', 'uploads'], ['flag', 'uploads'], ['reset', 'plan'], ['leak', 'plan'], ['preference', 'mode'],
  ['false-success', 'rejected'], ['paste', 'empty'], ['materials', 'empty'], ['attachment', 'empty'],
  ['error', 'empty'], ['network', 'uploads'],
]) {
  test(fault + ' fails ' + check + ' and still cleans up', async t => {
    const { report } = await exercise(t, fault);
    assert.equal(report.exitCode, 1);
    assert.deepEqual(report.checks.filter(row => row.status === 'FAIL').map(row => row.name),
      [check], JSON.stringify(report));
  });
}

test('failed deletion fails the run after all three removals and restores the mode', async t => {
  const { report, uploaded } = await exercise(t, 'delete');
  assert.equal(uploaded.length, 3);
  assert.ok(report.checks.every(row => row.status === 'PASS'));
  assert.equal(report.exitCode, 1);
});
