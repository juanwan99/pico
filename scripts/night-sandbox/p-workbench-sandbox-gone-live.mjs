#!/usr/bin/env node
/** #1746 · real result rail, one browser-only conversation. No prompt or sandbox creation. */
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { runChecks, runLive } from './p-workbench-ui-live.mjs';

const api = '/api/pico/v1/';
const sessions = api + 'sandbox/sessions';

// One saved chat. Each new run reaches ResultPanel through the normal ledger poll.
function ledger(conversationId) {
  const title = '沙箱画面检查';
  const task = { id: randomUUID(), conversation_id: conversationId, title };
  const events = new Map();
  let run = { id: randomUUID(), task_id: task.id, status: 'running' };
  const message = {
    conversationId, messageId: randomUUID(), isCreatedByUser: true, text: title,
    parentMessageId: '00000000-0000-0000-0000-000000000000', sender: 'User',
  };
  return {
    next(session_id) {
      run = { ...run, id: randomUUID() };
      events.set(run.id, [{
        id: randomUUID(), run_id: run.id, seq: 1, type: 'sandbox.session',
        payload: { session_id, url: 'https://example.com/' },
      }]);
    },
    async route(route) {
      const request = route.request();
      const { pathname, searchParams } = new URL(request.url());
      const send = json => route.fulfill({ json });
      if (pathname === '/api/convos/' + conversationId) {
        return send({ conversationId, title, endpoint: 'openAI', model: 'pico-fast' });
      }
      if (pathname === '/api/messages/' + conversationId) return send([message]);
      if (pathname === '/api/agents/chat/status/' + conversationId) return send({ active: false });
      if (pathname === '/api/share/link/' + conversationId) return send({ conversationId, success: false });
      if (pathname === '/api/agents/tools/calls' && searchParams.get('conversationId') === conversationId) {
        return send([]);
      }
      if (searchParams.get('conversation_id') === conversationId) {
        if (pathname === api + 'tasks') return send({ tasks: [task] });
        if (pathname === api + 'artifacts') return send({ artifacts: [] });
      }
      if (pathname === api + 'tasks/' + task.id) return send({ task, artifacts: [] });
      if (pathname === api + 'tasks/' + task.id + '/runs') return send({ runs: [run] });
      if (pathname === api + 'changes' && searchParams.get('task_id') === task.id) {
        return send({ changes: [] });
      }
      if (pathname === api + 'usage/points') return send({ points: null, turns: [] });
      if (pathname === api + 'runs/' + run.id + '/cancel' && request.method() === 'POST') {
        run.status = 'cancelled';
        return send({ run });
      }
      if (pathname.startsWith(api + 'runs/') && pathname.endsWith('/events')) {
        return send({ events: events.get(pathname.split('/').at(-2)) ?? [] });
      }
      return route.fallback();
    },
    stopped: () => run.status === 'cancelled',
  };
}

// Use actual decodable images. A finite SSE response forces the pane to reconnect.
function pictures() {
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d');
  const paint = (color, type) => {
    ctx.fillStyle = color;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/' + type).split(',')[1];
  };
  return { png: paint('green', 'png'), frames: [paint('blue', 'jpeg'), paint('orange', 'jpeg')] };
}

export async function checkSandbox(page, base, capture, errors = []) {
  const conversationId = randomUUID();
  const chat = ledger(conversationId);
  const turns = new Map();
  const expectedErrors = new Map();
  const sessionUrl = base + sessions + '/';
  const frames = await page.evaluate(pictures);
  const routeChat = base + '/api/**';
  const routeSandbox = url => url.origin === base &&
    (url.pathname === sessions || url.pathname.startsWith(sessions + '/'));
  const parts = request => request.url().slice(sessionUrl.length).split(/[/?]/);
  await page.route(routeChat, chat.route);
  await page.route(routeSandbox, route => {
    const request = route.request();
    const [id, kind = 'metadata'] = parts(request);
    const turn = turns.get(id);
    if (!turn || !['metadata', 'screenshot', 'stream', 'input'].includes(kind)) {
      errors.push('unexpected sandbox');
      return route.abort();
    }
    const { row, failure } = turn;
    const count = row.requests.filter(item => item === kind).length;
    if (failure === kind) {
      expectedErrors.set(request.url(), '404');
      return route.fulfill({ status: 404, json: { detail: { code: 'sandbox.session_not_found' } } });
    }
    if (kind === 'metadata') {
      if (count === 1 && failure === 'offline') {
        expectedErrors.set(request.url(), 'ERR_INTERNET_DISCONNECTED');
        return route.abort('internetdisconnected');
      }
      if (count === 1 && failure === '503') {
        expectedErrors.set(request.url(), '503');
        return route.fulfill({ status: 503, body: 'upstream unavailable' });
      }
      return route.fulfill({ json: { session_id: id, alive: failure !== 'recycled' } });
    }
    if (kind === 'screenshot') {
      return route.fulfill({ contentType: 'image/png', body: Buffer.from(frames.png, 'base64') });
    }
    if (kind === 'stream') {
      const frame = row.name === 'live' ? { jpeg: frames.frames[count - 1] } : { poll: true };
      return route.fulfill({ contentType: 'text/event-stream', body: 'data: ' + JSON.stringify(frame) + '\n\n' });
    }
    return route.fulfill({ json: { ok: true } });
  });

  // runLive records each console error first. Only discount Chromium's resource
  // diagnostic for the exact URL and failure we injected, never application errors.
  const onConsole = msg => {
    const url = msg.location().url;
    const expected = expectedErrors.get(url);
    if (msg.type() === 'error' && errors.at(-1) === 'console' && expected &&
        msg.text().startsWith('Failed to load resource:') &&
        msg.text().includes(expected)) {
      expectedErrors.delete(url);
      errors.pop();
    }
  };
  let dialogs = 0;
  const onDialog = async dialog => {
    dialogs++;
    await dialog.dismiss();
  };
  page.on('console', onConsole);
  page.on('dialog', onDialog);
  const turnFor = request => request.url().startsWith(sessionUrl) && turns.get(parts(request)[0]);
  const onRequest = request => {
    const turn = turnFor(request);
    if (!turn) return;
    turn.row.requests.push(parts(request)[1] ?? 'metadata');
    // Keep charging late requests to their own row even after the rail switches.
    if (turn.ended) {
      turn.row.afterEnd++;
      turn.row.status = 'FAIL';
    }
  };
  const onResponse = response => {
    const turn = turnFor(response);
    if (!turn) return;
    if (response.status() === 404 || turn.failure === 'recycled') turn.ended = true;
    if (response.status() >= 400) turn.row.failure = response.status();
  };
  const onFailed = request => {
    const turn = turnFor(request);
    if (turn && request.failure()?.errorText === 'net::ERR_INTERNET_DISCONNECTED') {
      turn.row.failure = 'offline';
    }
  };
  page.on('request', onRequest);
  page.on('response', onResponse);
  page.on('requestfailed', onFailed);
  await page.clock.install();
  await page.goto(base + '/c/' + conversationId, { waitUntil: 'domcontentloaded' });
  await page.getByTestId('task-stop-button').waitFor();
  await page.getByTestId('result-panel-toggle').click();
  await page.getByTestId('sandbox-empty').waitFor();
  const panel = page.getByTestId('result-panel');
  const pane = panel.getByTestId('sandbox-web-pane');
  const dead = pane.getByTestId('sandbox-dead-copy').and(page.getByText('沙箱已关闭', { exact: true }));
  const watch = await page.evaluateHandle(() => {
    const state = { popup: false, closed: false, unmounted: false };
    const observer = new MutationObserver(() => {
      const alerts = document.querySelectorAll('[role="alert"],[role="alertdialog"],[role="dialog"],.toast-root');
      if ([...alerts].some(el => el.checkVisibility({ visibilityProperty: true }))) state.popup = true;
      if (document.querySelector('[data-testid="sandbox-dead-copy"]')) state.closed = true;
      if (!document.querySelector('[data-testid="result-panel"]')) state.unmounted = true;
    });
    observer.observe(document.body, { childList: true, subtree: true, attributes: true });
    // A resumed frame shows only until the next screenshot poll; keep every one that loaded.
    const loaded = new Set();
    const onLoad = ({ target }) => {
      if (target instanceof HTMLImageElement && target.dataset.testid === 'sandbox-web-viewport' &&
          target.naturalWidth) loaded.add(target.dataset.sessionId + ' ' + target.src);
    };
    document.addEventListener('load', onLoad, true);
    return {
      state, loaded,
      close: () => { observer.disconnect(); document.removeEventListener('load', onLoad, true); },
    };
  });
  const start = async (row, failure) => {
    dialogs = 0;
    row.step = 'new-run';
    await watch.evaluate(({ state }) => { state.popup = state.closed = false; });
    const id = 'sbox_1746_' + row.name;
    row.requests = [];
    row.afterEnd = 0;
    turns.set(id, { row, failure });
    chat.next(id);
    await page.waitForRequest(sessionUrl + id);
    return id;
  };
  const quiet = async row => {
    // Cross both the 400ms poll and the 5s stream retry, without a wall-clock sleep.
    await page.clock.fastForward(6000);
    await dead.waitFor();
    assert.equal(await pane.getAttribute('data-live'), 'dead');
    assert.equal(await watch.evaluate(({ state }) => state.popup), false);
    assert.equal(dialogs, 0);
  };
  const gone = failure => async row => {
    const id = await start(row, failure);
    row.step = 'ended';
    await dead.waitFor();
    const turn = turns.get(id);
    assert.ok(turn.ended);
    if (failure !== 'recycled') assert.equal(row.failure, 404);
    await quiet(row);
    row.step = 'remount';
    await watch.evaluate(({ state }) => { state.unmounted = false; });
    await panel.getByTestId('result-panel-close').click();
    // A ledger read finishing after the click may reopen the rail for this run's
    // session, so the toggle can vanish. Click it only if it is there, in one page
    // turn, then require that the panel really left the page and came back.
    await page.evaluate(() => document.querySelector('[data-testid="result-panel-toggle"]')?.click());
    await panel.waitFor();
    assert.equal(await watch.evaluate(({ state }) => state.unmounted), true);
    await quiet(row);
    if (failure === 'metadata' || failure === 'recycled') assert.deepEqual(row.requests, ['metadata']);
  };
  const picture = failure => async row => {
    const id = await start(row, failure);
    row.step = 'picture';
    const image = pane.getByTestId('sandbox-web-viewport');
    const waitImage = async () => {
      await page.waitForFunction(id => {
        const img = document.querySelector('[data-testid="sandbox-web-viewport"]');
        return img?.dataset.sessionId === id && img.complete && img.naturalWidth &&
          img.src.startsWith('blob:');
      }, id);
      await image.waitFor();
    };
    if (row.name === 'live') {
      for (const [index, jpeg] of frames.frames.entries()) {
        row.step = index ? 'resumed-frame' : 'first-frame';
        await page.waitForFunction(([watch, key]) => watch.loaded.has(key),
          [watch, id + ' data:image/jpeg;base64,' + jpeg]);
      }
      assert.ok(row.requests.filter(item => item === 'stream').length >= 2);
    } else {
      await waitImage();
      assert.equal(await pane.getAttribute('data-live'), 'live');
    }
    assert.ok(row.requests.includes('stream') && row.requests.includes('screenshot'));
    assert.equal(row.requests[0], 'metadata');
    if (failure) {
      assert.equal(await watch.evaluate(({ state }) => state.closed), false);
      assert.equal(String(row.failure), failure);
      assert.equal(row.requests[1], 'metadata');
    }
  };
  const actions = {
    recycled: gone('recycled'),
    metadata404: gone('metadata'),
    nextSession: picture(),
    live: picture(),
    unavailable: picture('503'),
    offline: picture('offline'),
    screenshot404: gone('screenshot'),
    stream404: gone('stream'),
    async stop(row) {
      const previous = [...turns.values()].at(-1).row;
      await dead.waitFor();
      const before = previous.requests.length;
      await page.getByTestId('task-stop-button').click();
      await page.getByTestId('task-run-bar').getByText(/^已停止/).waitFor();
      assert.ok(chat.stopped());
      await quiet(row);
      row.afterEnd = previous.requests.length - before;
      assert.equal(row.afterEnd, 0);
    },
  };
  return runChecks(actions, capture, async () => {
    await watch.evaluate(value => value.close());
    await page.goto('about:blank');
    await page.unroute(routeSandbox);
    await page.unroute(routeChat, chat.route);
    page.off('console', onConsole);
    page.off('dialog', onDialog);
    page.off('request', onRequest);
    page.off('response', onResponse);
    page.off('requestfailed', onFailed);
  }, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive((page, base) => {
    page.setDefaultTimeout(120_000);
    // Opening the workbench normally imports mobile conversations on mount.
    return page.route(base + '/api/pico/task-conversations/sync', route =>
      route.fulfill({ json: { created: 0 } }));
  }, async (page, base, out, token, errors, ready) => {
    await ready;
    await page.locator('#pico-wb-home-input').waitFor();
    return checkSandbox(page, base, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors);
  });
}
