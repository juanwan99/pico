import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createInterface } from 'node:readline';
import { loadPlaywright, messageInput, sendPrompt } from './night-sandbox/lib.mjs';
import { validateBrowserPayload, sanitizeHar, createSseProxyTracker, summarizeRunEvents,
  formatCheckpoint, parseHostReply } from './pico_deep_eval_browser_lib.mjs';

export async function executeBrowserCase(payload, deps = {}) {
  validateBrowserPayload(payload);
  const password = process.env.EDU_ACCEPT_PASSWORD;
  if (!password) throw new Error('drill password environment variable is missing');
  const now = deps.now ?? (() => performance.now()), started = now(), deadline = started + payload.timeout_s * 1000;
  const secrets = [password], abort = new AbortController(), tracker = createSseProxyTracker(payload.pico_ui_base);
  const root = path.join(payload.out_dir, 'browser'), output = path.join(payload.out_dir, 'artifacts');
  let browser, context, page, rawHarPath, token, conversation_id, expectDisconnect, contextNo = 0;
  const run_statuses = {}, versions = [], sent = [], entries = [], pages = [], evidence = {};
  const terminal = new Set(['succeeded', 'failed', 'paused', 'cancelled', 'canceled', 'stopped', 'aborted', 'interrupted']);
  const left = () => deadline - now();
  async function bounded(fn, cleanup = false) {
    if (left() <= 0 && !cleanup) throw new Error('browser deadline exceeded');
    let timer;
    try {
      return await Promise.race([fn(), new Promise((_, reject) => {
        timer = setTimeout(() => { abort.abort(); reject(new Error('browser deadline exceeded')); }, Math.max(1, left()));
      })]);
    } finally { clearTimeout(timer); }
  }
  const ack = message => bounded(async () => parseHostReply(JSON.stringify(await deps.checkpoint(message))));
  const pause = () => bounded(() => (deps.sleep ?? (ms => new Promise(resolve => setTimeout(resolve, ms))))(Math.min(500, left())));
  async function request(url, options = {}, binary = false) {
    return bounded(async () => {
      const response = await (deps.fetchImpl ?? fetch)(url, { ...options, signal: abort.signal });
      if (!response.ok) throw new Error('drill HTTP request failed');
      return binary ? Buffer.from(await response.arrayBuffer()) : response.json();
    });
  }
  const api = (suffix, binary = false) => request(new URL(`/api/pico/v1/${suffix}`, payload.pico_ui_base),
    { headers: { authorization: `Bearer ${token}` } }, binary);
  const artifacts = async () => (await api(`artifacts?conversation_id=${encodeURIComponent(conversation_id)}`)).artifacts;
  async function closeContext() {
    const closing = context; context = undefined;
    try { await bounded(() => closing.close(), true); }
    finally {
      try {
        const har = sanitizeHar(JSON.parse(await fs.readFile(rawHarPath, 'utf8')), secrets);
        entries.push(...har.log.entries); if (har.log.pages) pages.push(...har.log.pages);
        await fs.writeFile(path.join(root, 'network.har'), JSON.stringify({ log: { ...har.log, pages, entries } }));
      } finally { await fs.unlink(rawHarPath); }
    }
  }
  async function openContext() {
    rawHarPath = path.join(root, `raw-${++contextNo}.har`);
    context = await bounded(() => browser.newContext({ recordHar: { path: rawHarPath, content: 'omit' } }));
    context.setDefaultTimeout(Math.max(1, left())); page = await bounded(() => context.newPage());
    const cdp = await bounded(() => context.newCDPSession(page)), active = new Set(), expected = new Set();
    expectDisconnect = () => { for (const id of active) expected.add(id); };
    cdp.on('Network.requestWillBeSent', p => { active.add(p.requestId); tracker.onRequest({ requestId: p.requestId, url: p.request.url }); });
    cdp.on('Network.responseReceived', p => tracker.onResponse({ requestId: p.requestId, url: p.response.url, status: p.response.status, contentType: p.response.mimeType }));
    cdp.on('Network.eventSourceMessageReceived', p => tracker.onEventSourceMessage({ requestId: p.requestId, ts: p.timestamp * 1000 }));
    cdp.on('Network.loadingFailed', p => { tracker.onLoadingFailed({ requestId: p.requestId, canceled: p.canceled, expectedDisconnect: expected.has(p.requestId) }); active.delete(p.requestId); expected.delete(p.requestId); });
    cdp.on('Network.loadingFinished', p => { tracker.onLoadingFinished(p); active.delete(p.requestId); expected.delete(p.requestId); });
    await bounded(() => cdp.send('Network.enable'));
    const edu = new URL('/api/v1/auth/login', payload.edu_base);
    const { access_token } = await request(edu, { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ login_name: payload.login_name, password }) });
    if (!access_token) throw new Error('edu token missing'); secrets.push(access_token);
    const { ticket } = await request(new URL(`/api/v1/schools/${payload.school_id}/pico/web-ticket`, payload.edu_base),
      { method: 'POST', headers: { authorization: `Bearer ${access_token}` } });
    if (!ticket) throw new Error('SSO ticket missing'); secrets.push(ticket);
    const sso = new URL('/api/auth/edu-sso', payload.pico_ui_base); sso.searchParams.set('ticket', ticket);
    const [refresh] = await bounded(() => Promise.all([
      page.waitForResponse(r => r.url() === new URL('/api/auth/refresh', payload.pico_ui_base).href && r.request().method() === 'POST'),
      page.goto(sso.href, { waitUntil: 'domcontentloaded' }),
    ]));
    if (!refresh.ok() || new URL(page.url()).pathname !== '/c/new') throw new Error('Pico SSO refresh failed');
    ({ token } = await bounded(() => refresh.json()));
    if (!token) throw new Error('Pico token missing'); secrets.push(token); evidence.sso_ok = true;
  }
  async function history() {
    if (new URL(page.url()).pathname !== `/c/${conversation_id}`) throw new Error('conversation changed');
    for (const prompt of sent) await bounded(() => page.getByText(prompt, { exact: true }).first().waitFor({ state: 'visible' }));
    if (!(await artifacts()).length) throw new Error('recovered artifacts missing');
    evidence.history_intact = true;
  }
  async function capture(rows, folder, ui = true) {
    await fs.mkdir(folder, { recursive: true });
    for (const artifact of rows) {
      if (ui) {
        const toggle = page.locator('[data-testid="main-delivery-toggle"]');
        await bounded(() => toggle.first().waitFor({ state: 'visible' }));
        if (await bounded(() => toggle.first().getAttribute('aria-expanded')) !== 'true') await bounded(() => toggle.first().click());
        const item = page.locator(`[data-testid="main-delivery-item"]:has(p[title="${artifact.title}"])`).first();
        await bounded(() => item.locator('[data-testid="main-delivery-open"]').click());
        await bounded(() => page.locator('[data-testid="artifact-pane-preview"], [data-testid="main-delivery-html-preview"]').filter({ hasText: artifact.title }).first().waitFor({ state: 'visible' }));
        if (await bounded(() => page.locator('[data-testid="artifact-action-error"]').isVisible())) throw new Error('artifact preview failed');
        await bounded(() => item.locator('[data-testid="main-delivery-download"]').click());
      }
      const content = `artifacts/${encodeURIComponent(artifact.id)}/content`;
      const preview = await api(`${content}?preview=1`, true), download = await api(`${content}?download=true`, true);
      if (!preview.length || !download.length) throw new Error('empty artifact preview/download');
      await fs.writeFile(path.join(folder, artifact.title), download);
    }
  }
  try {
    const { cases } = JSON.parse(await fs.readFile(new URL('../testdata/deep-eval/cases.json', import.meta.url), 'utf8'));
    const names = cases.find(c => c.id === payload.case_id).required_artifacts.filter(name => name !== 'reconciliation.csv');
    await fs.mkdir(root, { recursive: true });
    browser = await bounded(() => (deps.launchBrowser ?? (() => loadPlaywright().chromium.launch({ headless: true, timeout: left() })))());
    try {
      await openContext();
      const turns = payload.case_id === 'E5' ? [...payload.turns, { prompt: '继续同会话完成20页带逐页讲稿的slides.pptx，预览并下载。' }] : payload.turns;
      for (const [index, turn] of turns.entries()) {
        const before = new Set((await api(`tasks${conversation_id ? `?conversation_id=${encodeURIComponent(conversation_id)}` : ''}`)).tasks.map(t => t.latest_run?.id));
        await bounded(async () => (await messageInput(page)).waitFor({ state: 'visible' }));
        if (turn.attachments?.length) await bounded(() => page.locator('input[type="file"]').setInputFiles(turn.attachments));
        await bounded(() => sendPrompt(page, turn.prompt)); sent.push(turn.prompt);
        const roundIds = new Set(); let stopping = false;
        while (true) {
          const urlId = new URL(page.url()).pathname.match(/^\/c\/([^/]+)$/)?.[1];
          if (!conversation_id && urlId && urlId !== 'new') { conversation_id = urlId; await ack({ type: 'session', conversation_id }); }
          const tasks = (await api(`tasks${conversation_id ? `?conversation_id=${encodeURIComponent(conversation_id)}` : ''}`)).tasks;
          for (const task of tasks) if (task.latest_run && !before.has(task.latest_run.id)) {
            if (!conversation_id) { conversation_id = task.conversation_id; await ack({ type: 'session', conversation_id }); }
            if (task.conversation_id !== conversation_id) continue;
            const rid = task.latest_run.id; roundIds.add(rid);
            if (!(rid in run_statuses)) { run_statuses[rid] = task.latest_run.status; await ack({ type: 'run', run_id: rid, status: run_statuses[rid] }); }
          }
          for (const rid of roundIds) run_statuses[rid] = (await api(`runs/${encodeURIComponent(rid)}`)).run.status;
          const done = roundIds.size > 0 && [...roundIds].every(rid => terminal.has(run_statuses[rid]));
          if (payload.case_id === 'E3' && !done && roundIds.size && !evidence.refreshed_mid_run &&
              (await artifacts()).some(a => a.title === 'progress.docx')) {
            expectDisconnect(); await bounded(() => page.reload({ waitUntil: 'domcontentloaded' }));
            await history(); evidence.refreshed_mid_run = evidence.same_session_reconnected = true;
          }
          if (payload.case_id === 'E5' && index === 0 && !stopping && roundIds.size && !done) {
            const stop = page.locator('[data-testid="stop-generation-button"], [data-testid="task-stop-button"]').first();
            if (await bounded(() => stop.isVisible())) { expectDisconnect(); await bounded(() => stop.click()); stopping = evidence.stop_clicked = true; }
          }
          if (done) {
            if (payload.case_id === 'E5' && index === 0) {
              if (!stopping || [...roundIds].some(rid => !['stopped', 'cancelled', 'canceled', 'aborted', 'interrupted'].includes(run_statuses[rid]))) throw new Error('run did not stop');
              evidence.stopped_run_id = [...roundIds].at(-1); await ack({ type: 'stopped', run_id: evidence.stopped_run_id });
            } else if ([...roundIds].some(rid => run_statuses[rid] !== 'succeeded')) throw new Error('run failed');
            break;
          }
          await pause();
        }
        evidence.completed_turns = index + 1;
        if (payload.case_id === 'E5' && index === 1) { await history(); evidence.resumed_same_session = true; }
        if (payload.case_id === 'E7') {
          const rows = await artifacts(), version = names.map(name => rows.find(a => a.title === name && roundIds.has(a.run_id)));
          if (version.some(a => !a)) throw new Error('version artifact missing');
          await capture(version, path.join(output, 'versions', `v${index + 1}`)); versions.push(version);
        }
      }
      if (payload.case_id === 'E4') {
        expectDisconnect(); await closeContext(); evidence.context_a_closed = true;
        await openContext(); evidence.context_b_isolated = true;
        await bounded(() => page.goto(new URL(`/c/${conversation_id}`, payload.pico_ui_base).href, { waitUntil: 'domcontentloaded' }));
        await history(); evidence.same_session_recovered = true;
      }
      const rows = await artifacts(), final = payload.case_id === 'E7' ? versions.at(-1) : names.map(name => rows.find(a => a.title === name));
      if (final.some(a => !a)) throw new Error('final artifact missing');
      await capture(final, output);
      if (payload.case_id === 'E7') {
        if (versions.length !== 4) throw new Error('four versions required');
        for (const [i, version] of versions.entries()) await capture(version, path.join(output, 'versions', `v${i + 1}`), false);
        evidence.versions_verified = ['v1', 'v2', 'v3', 'v4'];
      }
      evidence.preview_ok = evidence.download_ok = true;
      const records = [];
      for (const rid of Object.keys(run_statuses)) records.push({ events: (await api(`runs/${encodeURIComponent(rid)}/events`)).events });
      Object.assign(evidence, summarizeRunEvents(records), tracker.snapshot(), { conversation_id, run_ids: Object.keys(run_statuses),
        run_statuses, status: 'succeeded' });
      const screenshot = path.join(root, `${payload.case_id}-final.png`);
      await bounded(() => page.screenshot({ path: screenshot, fullPage: true }));
      if (!(await fs.stat(screenshot)).size) throw new Error('empty final screenshot');
    } finally {
      try { if (context) await closeContext(); }
      finally { if (browser) await bounded(() => browser.close(), true); }
    }
    if (left() <= 0) throw new Error('browser deadline exceeded');
    return sanitizeHar({ ...evidence, elapsed_seconds: (now() - started) / 1000 }, secrets);
  } catch { throw new Error('browser case execution failed'); }
}

if (path.resolve(process.argv[1] || '') === fileURLToPath(import.meta.url)) {
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity }), lines = input[Symbol.asyncIterator]();
  const read = async () => { const { value, done } = await lines.next(); if (done) throw new Error('host input closed'); return value; };
  try {
    const payload = JSON.parse(await read()); validateBrowserPayload(payload);
    const evidence = await executeBrowserCase(payload, { checkpoint: async message => {
      process.stdout.write(formatCheckpoint(message) + '\n'); return parseHostReply(await read());
    } });
    await new Promise(resolve => process.stdout.write(formatCheckpoint({ type: 'result', evidence }) + '\n', resolve));
    input.close(); process.exit(0);
  } catch { input.close(); process.stderr.write('browser case failed\n'); process.exit(1); }
}
