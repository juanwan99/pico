import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { loadPlaywright } from './lib.mjs';

const entry = new URL('./p-workbench-sandbox-gone-live.mjs', import.meta.url);
const base = 'https://workbench.example';
let browser;
before(async () => {
  browser = await loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
});
after(async () => browser?.close());

test('每日整跑和手动命令均登记演练校入口，拒绝普通账号', () => {
  const manifest = readFileSync(new URL('../acceptance-daily.txt', import.meta.url), 'utf8');
  const line = manifest.split('\n').find(line => line.startsWith('p-workbench-sandbox-gone-live · #1746 · '));
  assert.ok(line?.endsWith(' --out /out'));
  const command = line.split(' · ')[2].replace(' --out /out', '');
  assert.ok(readFileSync(new URL('../../docs/ACCEPTANCE-DAILY.md', import.meta.url), 'utf8').includes(command));
  const run = spawnSync(process.execPath, [fileURLToPath(entry), '--base-url', base,
    '--edu-login', 'teacher', '--edu-school', 'other'], { encoding: 'utf8', env: {} });
  assert.equal(run.status, 1);
  assert.match(run.stderr, /演练校/);
});

// Exercise the checker with real Chromium requests and deliberately broken page states.
// Only the HTML is supplied here. The live script must serve all the ledger and sandbox calls.
async function exercise(t, fault = '') {
  const { checkSandbox } = await import(entry);
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(1200);
  const errors = [];
  page.on('console', msg => { if (msg.type() === 'error') errors.push('console'); });
  page.on('pageerror', () => errors.push('pageerror'));
  const escaped = [];
  await page.route('**/*', route => {
    if (route.request().resourceType() === 'document') {
      return route.fulfill({ contentType: 'text/html; charset=utf-8', body: fixture(fault) });
    }
    escaped.push(new URL(route.request().url()).pathname);
    return route.abort();
  });
  const report = await checkSandbox(page, base, async () => {}, errors);
  assert.deepEqual(escaped, []);
  return report;
}

function fixture(fault) {
  return `
    <main class="message-render">沙箱画面</main>
    <div data-testid="task-run-bar"><button data-testid="task-stop-button" id="stopTask">停止任务</button></div>
    <button id="toggle" data-testid="result-panel-toggle">结果区</button>
    <aside hidden id="panel" data-testid="result-panel">
      <button id="closeRail" data-testid="result-panel-close">收起</button>
      <div id="pane" data-testid="sandbox-web-pane"><span data-testid="sandbox-empty">空</span></div>
    </aside>
    <script>
      const fault = ${JSON.stringify(fault)};
      const api = '/api/pico/v1/';
      const get = async path => (await fetch(api + path)).json();
      let run, session, url;
      // The real rail unmounts on close. 'hide' only hides it; 'reopen' comes back
      // by itself before the check can click the toggle.
      const rail = document.getElementById('panel');
      const pane = document.getElementById('pane');
      const open = () => {
        document.body.append(rail);
        rail.hidden = false;
        toggle.hidden = true;
        if (fault === 'remount' && pane.dataset.live === 'dead') fetch(url);
      };
      toggle.onclick = open;
      document.getElementById('closeRail').onclick = () => {
        if (fault === 'hide') rail.hidden = true;
        else rail.remove();
        toggle.hidden = false;
        if (fault === 'reopen') queueMicrotask(open);
      };
      stopTask.onclick = async () => {
        await fetch(api + 'runs/' + run.id + '/cancel', { method: 'POST' });
        stopTask.parentElement.textContent = '已停止';
        if (fault === 'stop') setTimeout(() => fetch(url), 400);
      };
      function dead() {
        pane.dataset.live = 'dead';
        pane.innerHTML = '<p data-testid="sandbox-dead-copy">沙箱已关闭</p><button data-testid="sandbox-reopen">重新打开</button>';
        if (fault === 'blank') pane.hidden = true;
        if (fault === 'popup') {
          const alert = document.createElement('div');
          alert.role = 'alert';
          alert.textContent = '错误';
          document.body.append(alert);
          setTimeout(() => alert.remove(), 15);
        }
        if (fault === 'dialog') window.alert('错误');
        if (fault === 'repeat') setTimeout(() => fetch(url + '/stream'), 5000);
        if (fault === 'console') console.error('unexpected');
      }
      async function show() {
        const response = await fetch(url).catch(() => null);
        if (response?.status === 404) return dead();
        if (!response?.ok) {
          if (fault === 'transient') return dead();
          if (fault === 'flash') dead();
          return setTimeout(show, 40);
        }
        if (!(await response.json()).alive) return dead();
        const [shot, stream] = await Promise.all([fetch(url + '/screenshot'), fetch(url + '/stream?ack=1')]);
        if (shot.status === 404 || stream.status === 404) return dead();
        pane.dataset.live = 'live';
        const img = new Image();
        img.dataset.testid = 'sandbox-web-viewport';
        img.dataset.sessionId = fault === 'old' ? 'sbox_previous' : session;
        pane.replaceChildren(img);
        img.src = URL.createObjectURL(await shot.blob());
        const still = img.src;
        const draw = async response => {
          const frame = JSON.parse((await response.text()).slice(6));
          if (frame.jpeg) img.src = 'data:image/jpeg;base64,' + frame.jpeg;
        };
        if (!(await stream.clone().text()).includes('jpeg')) return;
        const current = url;
        setTimeout(async () => {
          await draw(stream);
          if (fault !== 'no-retry') {
            setTimeout(async () => {
              const second = await fetch(current + '/stream?ack=1');
              if (fault !== 'stale') await draw(second);
              // 'blink': the next screenshot poll replaces the resumed frame as soon as it loads.
              if (fault === 'blink') img.addEventListener('load', () => { img.src = still; }, { once: true });
            }, 90);
          }
        }, 90);
      }
      async function poll() {
        const id = location.pathname.slice(3);
        const [task] = (await get('tasks?conversation_id=' + id)).tasks;
        [run] = (await get('tasks/' + task.id + '/runs')).runs;
        const [event] = (await get('runs/' + run.id + '/events')).events;
        if (event && event.payload.session_id !== session) {
          session = event.payload.session_id;
          url = api + 'sandbox/sessions/' + session;
          pane.dataset.live = 'connecting';
          pane.replaceChildren();
          await show();
        }
        if (run.status === 'running') setTimeout(poll, 50);
      }
      poll();
    </script>`;
}

test('三路 404、已回收、换会话、续流、临时故障和停止均可通过，清理成功', async t => {
  const report = await exercise(t);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.ok(report.checks.every(row => row.afterEnd === 0));
  assert.equal(report.cleanup, 'PASS');
  assert.deepEqual(report.checks.map(row => row.name), [
    'recycled', 'metadata404', 'nextSession', 'live', 'unavailable', 'offline',
    'screenshot404', 'stream404', 'stop',
  ]);
});

test('结果区收起后被台账自己重新打开，也算重挂一次', async t => {
  const report = await exercise(t, 'reopen');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

test('续流第二帧一加载就被截图换掉，也算画出来过', async t => {
  const report = await exercise(t, 'blink');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

const missing = ['metadata404', 'screenshot404', 'stream404'];
for (const [fault, failures] of [
  ['repeat', [...missing, 'recycled']], ['remount', missing], ['hide', [...missing, 'recycled']], ['blank', missing],
  ['popup', missing], ['dialog', missing], ['stop', ['stop']], ['old', ['nextSession']],
  ['no-retry', ['live']], ['stale', ['live']], ['transient', ['unavailable', 'offline']],
  ['flash', ['unavailable', 'offline']], ['console', ['recycled']],
]) {
  test('必须 FAIL · ' + fault, async t => {
    const report = await exercise(t, fault);
    assert.equal(report.exitCode, 1);
    for (const name of failures) {
      assert.equal(report.checks.find(row => row.name === name)?.status, 'FAIL', JSON.stringify(report));
    }
  });
}
