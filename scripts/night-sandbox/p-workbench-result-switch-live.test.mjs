import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { loadPlaywright } from './lib.mjs';
import { checkSwitches, deliveryRun } from './p-workbench-result-switch-live.mjs';

const summary = { id: 'summary', title: '回复摘要', kind: 'doc' };
const file = { id: 'file', title: '通知.txt', kind: 'text', run_id: 'run-a' };

test('A needs a file, B must have none, including after a bookkeeping entry', () => {
  assert.equal(deliveryRun([summary, file], true), 'run-a');
  for (const empty of [[], [summary]]) {
    assert.equal(deliveryRun(empty, false), undefined);
    assert.throws(() => deliveryRun(empty, true));
  }
  assert.throws(() => deliveryRun([summary, file], false));
});

test('rejects other schools and non-drill teachers before login', () => {
  const script = fileURLToPath(new URL('./p-workbench-result-switch-live.mjs', import.meta.url));
  for (const [login, school] of [['teacher', DRILL_SCHOOL_ID], ['drill.t701', 'other']]) {
    const result = spawnSync(process.execPath, [script, '--base-url', 'https://invalid.example',
      '--edu-login', login, '--edu-school', school], { encoding: 'utf8', env: {} });
    assert.equal(result.status, 1);
    assert.match(result.stderr, /演练校/);
  }
});

const base = 'https://workbench.test';
let browser;
test.after(async () => (await browser)?.close());

// Exercise the actual clicks, network waits and MutationObserver without an Edu account.
// `later` counts the poll rounds after the opening one (#1792 folds ticks).
async function exercise(t, fault, later = 3) {
  browser ??= loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  const deleted = [];
  const ok = value => ({ ok: () => true, json: async () => value });
  t.mock.method(page.request, 'post', async () => ({ ...ok(), text: async () => '{"token":"new"}' }));
  t.mock.method(page.request, 'get', async () => ok({ active: false }));
  t.mock.method(page.request, 'delete', async (_, { data }) => {
    deleted.push(data.arg.conversationId);
    return ok({ conversationIds: [data.arg.conversationId] });
  });
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    const id = url.pathname.split('/').pop();
    if (id === 'new') return route.fulfill({ contentType: 'text/html', body: '<main></main>' });
    if (id === 'chat') return route.fulfill({ json: route.request().postDataJSON().created });
    if (id === 'tasks') return route.fulfill({ json: {
      tasks: [{ latest_run: { id: 'run-' + url.searchParams.get('conversation_id') } }],
    } });
    if (id === 'artifacts' && route.request().headers()['x-fail-refresh']) {
      return route.fulfill({ status: 500, json: {} });
    }
    if (id === 'artifacts') return route.fulfill({ json: {
      artifacts: url.searchParams.get('conversation_id') === 'a' ? [file] : [summary],
    } });
    if (id === 'events') return route.fulfill({ json: { events: [] } });
    return route.fulfill({ json: [{ messageId: id }] });
  });
  await page.goto(base + '/c/new');
  await page.evaluate(([fault, later]) => {
    const main = document.querySelector('main');
    const panel = '<aside data-testid="result-panel">结果区</aside>';
    const toggle = '<button data-testid="result-panel-toggle">展开</button>';
    const render = id => {
      main.innerHTML = '<div data-testid="task-run-bar"><span>已完成</span></div>' +
        '<div class="agent-turn"><div class="message-render message-content" id="' + id +
        '">收到</div></div>' + (id === 'a' ? '<button data-testid="main-delivery-toggle">成品</button>' : '') +
        (fault === 'auto' && id === 'a' ? panel : toggle);
      const button = main.querySelector('[data-testid=result-panel-toggle]');
      if (button) button.onclick = () => { button.outerHTML = panel; };
    };
    function flash() {
      main.insertAdjacentHTML('beforeend', '<section>' + panel + '</section>');
      main.lastChild.remove();
    }
    let visitsToA = 0;
    const paint = () => new Promise(resolve =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const home = async () => {
      const composer = '<textarea id="pico-wb-home-input"></textarea><button>发送</button>';
      const outgoing = main.querySelector('aside');
      if (fault === 'retainedHome' && outgoing) {
        // Keep the same panel node for one paint. Settle the URL afterwards
        // so landing() checks the final state, independently of noFlash.
        history.pushState({}, '', '/c/new?model=pico-fast');
        for (const child of [...main.children]) if (child !== outgoing) child.remove();
        main.insertAdjacentHTML('afterbegin', composer);
        await paint();
        outgoing.remove();
        history.replaceState({}, '', '/c/new');
      } else {
        history.pushState({}, '', '/c/new');
        main.innerHTML = composer;
      }
      if (fault === 'homeFlash' && document.getElementById('conversation-menu-a')) flash();
      main.querySelector('button').onclick = async () => {
        const id = document.getElementById('conversation-menu-b') ? 'a' : 'b';
        await fetch('/api/agents/chat', { method: 'POST', body: JSON.stringify({
          clientRequestId: id, created: { conversationId: id },
        }) });
        history.pushState({}, '', '/c/' + id);
        render(id);
        if (fault === 'unexpectedFile') {
          main.insertAdjacentHTML('beforeend', '<button data-testid="main-delivery-toggle">成品</button>');
        }
        if (id === 'a') main.querySelector('[data-testid=result-panel-toggle]')?.replaceWith(
          document.createRange().createContextualFragment(panel));
        const item = document.createElement('div');
        item.dataset.testid = 'convo-item';
        item.innerHTML = '<button id="conversation-menu-' + id + '"></button>' +
          '<button data-testid="convo-title">同名</button>';
        item.lastChild.onclick = async () => {
          if (id === 'a') visitsToA++;
          const viaHome = location.pathname === '/c/new';
          history.pushState({}, '', '/c/' + id);
          if ((fault === 'retained' || fault === 'mixed') && id === 'b' && !viaHome) {
            // The router can paint all of A at B's URL before committing B.
            await paint();
            if (fault === 'mixed') {
              // Both replies say “收到”. Only the message ID changes, not the panel node.
              main.querySelector('.message-render').id = id;
              await paint();
            }
          }
          main.innerHTML = '';
          if (fault === 'flash' && id === 'b') flash();
          const messages = fetch('/api/messages/' + id);
          // The completed label can precede the end of loading. The last
          // poll finishes independently of clicks and may outlast the label.
          const read = async (last = false) => {
            await fetch('/api/pico/v1/tasks?conversation_id=' + id);
            const manualPoll = id === 'a' && visitsToA === 2 && last;
            const artifacts = await fetch('/api/pico/v1/artifacts?conversation_id=' + id, {
              headers: manualPoll && fault === 'failedArtifacts' ? { 'x-fail-refresh': '1' } : {},
            });
            await artifacts.json();
            // usePicoTaskLedger publishes the files before requesting events.
            if (manualPoll && fault === 'lostOnArtifacts' && main.querySelector('aside')) {
              main.querySelector('aside').outerHTML = toggle;
            }
            const run = manualPoll && fault === 'otherRun' ? 'b' : id;
            await (await fetch('/api/pico/v1/runs/run-' + run + '/events')).json();
          };
          await read();
          await messages;
          render(id);
          for (let round = 1; round < later; round++) {
            // A round that returns early need not reach the events endpoint.
            if (fault === 'lateFlash' && round === 2) {
              await fetch('/api/pico/v1/tasks?conversation_id=' + id);
            } else await read();
          }
          await new Promise(resolve => setTimeout(resolve, 300));
          await read(true);
          if (location.pathname !== '/c/' + id) return;
          if (fault === 'lateFlash' && id === 'b') flash();
          if (fault === 'lateAuto' && id === 'a' && !main.querySelector('aside')) {
            main.querySelector('[data-testid=result-panel-toggle]').outerHTML = panel;
          }
          if (fault === 'lost' && id === 'a' && main.querySelector('aside')) {
            main.querySelector('aside').outerHTML = toggle;
          }
          if (id === 'b' && fault === (viaHome ? 'via' : 'direct')) {
            main.insertAdjacentHTML('beforeend', panel);
          }
        };
        document.querySelector('nav').append(item);
      };
    };
    document.body.insertAdjacentHTML('beforeend',
      '<button data-testid="new-chat-button">新对话</button><nav data-testid="sidebar-task-history"></nav>');
    document.querySelector('[data-testid=new-chat-button]').onclick = home;
    home();
  }, [fault, later]);
  const report = await checkSwitches(page, base, 'token', async name => {
    if (fault === 'slowCapture' && name === 'noAutoOpen.png') {
      await page.waitForFunction(() => performance.getEntriesByType('resource').filter(
        entry => entry.name.endsWith('/runs/run-a/events')).length >= 4);
    }
  });
  assert.equal(report.cleanup, 'PASS');
  assert.deepEqual(deleted.sort(), fault === 'unexpectedFile' ? ['b'] : ['a', 'b']);
  return report;
}

test('all five checks pass for a clean switch and an observed ledger refresh', async t => {
  const report = await exercise(t);
  assert.equal(report.checks.length, 5);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

test('waits for however many poll rounds follow the opening one', async t => {
  for (const later of [1, 2, 5]) {
    const report = await exercise(t, undefined, later);
    assert.equal(report.exitCode, 0, later + ' ' + JSON.stringify(report));
  }
});

test('checks the last of five poll rounds, not the third', async t => {
  const report = await exercise(t, 'lost', 5);
  assert.equal(report.checks.find(row => row.name === 'manual').status, 'FAIL');
});

test('a frame retaining both A messages and panel at B’s URL is not a flash', async t => {
  const report = await exercise(t, 'retained');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

test('manual expansion still gets a refresh when the screenshot outlasts polling', async t => {
  const report = await exercise(t, 'slowCapture');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
});

test('if B produced a file, stop setup and clean up just B', async t => {
  const report = await exercise(t, 'unexpectedFile');
  assert.equal(report.exitCode, 1);
  assert.equal(report.checks[0].step, 'createB');
});

for (const [fault, name] of [
  ['direct', 'direct'], ['via', 'viaHome'], ['auto', 'noAutoOpen'],
  ['lateFlash', 'noFlash'], ['lateAuto', 'noAutoOpen'],
  ['lostOnArtifacts', 'manual'], ['failedArtifacts', 'manual'],
  ['lost', 'manual'], ['otherRun', 'manual'],
  ['flash', 'noFlash'], ['homeFlash', 'noFlash'], ['retainedHome', 'noFlash'], ['mixed', 'noFlash'],
]) {
  test(fault + ' fails the named check and still deletes both chats', async t => {
    const report = await exercise(t, fault);
    assert.equal(report.exitCode, 1);
    const check = report.checks.find(row => row.name === name);
    assert.equal(check.status, 'FAIL');
    if (name === 'manual') {
      assert.equal(check.step, 'refresh');
      if (fault !== 'otherRun') assert.equal(check.error, 'assertion');
    }
    if (name === 'noFlash') {
      if (fault === 'mixed') assert.equal(check.step, 'A→B');
      if (fault === 'retainedHome') assert.equal(check.step, 'A→首页→B');
      assert.deepEqual(report.checks.filter(row => row.status === 'FAIL').map(row => row.name), [name]);
    }
  });
}
