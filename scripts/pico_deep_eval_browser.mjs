import fs from 'node:fs/promises'; import { StringDecoder } from 'node:string_decoder';
import { createRequire } from 'node:module';
import path from 'node:path'; import { fileURLToPath, pathToFileURL } from 'node:url';
import { createInterface } from 'node:readline';
import { loadPlaywright, messageInput, sendPrompt } from './night-sandbox/lib.mjs';
import { validateBrowserPayload, sanitizeHar, createSseProxyTracker, summarizeRunEvents,
  formatCheckpoint, parseHostReply } from './pico_deep_eval_browser_lib.mjs';
export async function loadSse() {
  const require = createRequire(import.meta.url), root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
  const candidates = [
    path.join(root, 'node_modules', 'sse.js'),
    path.join(root, 'apps', 'librechat', 'node_modules', 'sse.js'),
    path.join(process.env.HOME || '', '.npm-global', 'lib', 'node_modules', 'sse.js'),
    'sse.js',
  ];
  for (const candidate of candidates) {
    let resolved;
    try { resolved = require.resolve(candidate); }
    catch (error) {
      if (error.code !== 'MODULE_NOT_FOUND') throw error;
      continue; // Only an absent candidate advances the established dependency search.
    }
    return import(pathToFileURL(resolved).href);
  }
  throw new Error('sse.js not found; install with npm install --no-save --package-lock=false sse.js@2.8.0 in the repository root');
}
const { SSE } = await loadSse();
function isEncodedResponse(response) {
  const encoding = (response.headers?.()?.['content-encoding'] || '').trim().toLowerCase();
  return Boolean(encoding) && encoding !== 'identity';
}
export async function executeBrowserCase(payload, deps = {}) {
  validateBrowserPayload(payload);
  const password = process.env.EDU_ACCEPT_PASSWORD;
  if (!password) throw new Error('drill password environment variable is missing');
  const now = deps.now ?? (() => performance.now()), started = now(), deadline = started + payload.timeout_s * 1000;
  const secrets = [password], abort = new AbortController(), tracker = createSseProxyTracker(payload.pico_ui_base);
  const root = path.join(payload.out_dir, 'browser'), output = path.join(payload.out_dir, 'artifacts');
  let browser, context, page, rawHarPath, token, conversation_id, expectDisconnect, monitor, contextNo = 0, stage = 'launch', failureSaved = false;
  const run_statuses = {}, versions = [], sent = [], entries = [], pages = [], evidence = {};
  const terminal = new Set(['succeeded', 'failed', 'paused', 'cancelled', 'canceled', 'stopped', 'aborted', 'interrupted']);
  const workDeadline = deadline - Math.min(30000, payload.timeout_s * 200);
  const left = (cleanup = false) => (cleanup ? deadline : workDeadline) - now();
  async function bounded(fn, cleanup = false) {
    if (left(cleanup) <= 0) throw new Error('browser deadline exceeded');
    let timer; try {
      return await Promise.race([fn(), new Promise((_, reject) => { timer = setTimeout(() => { abort.abort(); reject(new Error('browser deadline exceeded')); }, left(cleanup)); })]);
    } finally { clearTimeout(timer); }
  }
  const ack = message => bounded(async () => parseHostReply(JSON.stringify(await deps.checkpoint(message))));
  const pause = () => bounded(() => (deps.sleep ?? (ms => new Promise(resolve => setTimeout(resolve, ms))))(Math.min(500, left())));
  async function request(url, options = {}, binary = false) {
    return bounded(async () => {
      let response = await (deps.fetchImpl ?? fetch)(url, { ...options, signal: abort.signal });
      if (response.status === 401 && new URL(url).origin === new URL(payload.pico_ui_base).origin && new URL(url).pathname.startsWith('/api/pico/')) {
        const refreshed = await context.request.post(new URL('/api/auth/refresh', payload.pico_ui_base).href, { timeout: left() });
        if (!refreshed.ok()) throw new Error('session refresh failed');
        ({ token } = await refreshed.json()); if (!token) throw new Error('refresh token missing'); secrets.push(token);
        response = await (deps.fetchImpl ?? fetch)(url, { ...options, headers: { authorization: `Bearer ${token}` }, signal: abort.signal });
      }
      if (!response.ok) throw new Error('drill HTTP request failed');
      return binary ? Buffer.from(await response.arrayBuffer()) : response.json();
    });
  }
  const api = (suffix, binary = false) => request(new URL(`/api/pico/v1/${suffix}`, payload.pico_ui_base),
    { headers: { authorization: `Bearer ${token}` } }, binary);
  const artifacts = async () => (await api(`artifacts?conversation_id=${encodeURIComponent(conversation_id)}`)).artifacts;
  async function saveFailure(error, screenshot = false) {
    const report = sanitizeHar({ ...evidence, ...tracker.snapshot(), status: 'failed', stage, message: error.message, conversation_id, run_ids: Object.keys(run_statuses), run_statuses }, secrets);
    if (screenshot && page && context) {
      try { await bounded(() => page.screenshot({ path: path.join(root, `${payload.case_id}-failed.png`), fullPage: true, timeout: Math.min(5000, left(true) / 4) }), true); }
      catch (captureError) { report.screenshot_error = sanitizeHar(captureError.message, secrets); }
    }
    await fs.writeFile(path.join(root, 'failure.json'), JSON.stringify(report)); failureSaved = true;
  }
  async function closeContext() {
    const closing = context; context = undefined;
    await bounded(async () => { try { await closing.close(); } finally { try {
        const har = sanitizeHar(JSON.parse(await fs.readFile(rawHarPath, 'utf8')), secrets);
        entries.push(...har.log.entries); if (har.log.pages) pages.push(...har.log.pages);
        await fs.writeFile(path.join(root, 'network.har'), JSON.stringify({ log: { ...har.log, pages, entries } }));
    } finally { await fs.unlink(rawHarPath); } } }, true);
  }
  async function openContext() {
    stage = 'sso';
    rawHarPath = path.join(root, `raw-${++contextNo}.har`);
    context = await bounded(() => browser.newContext({ recordHar: { path: rawHarPath, content: 'omit' } }));
    context.setDefaultTimeout(left()); page = await bounded(() => context.newPage());
    const cdp = await bounded(() => context.newCDPSession(page)), active = new Set(), expected = new Set(), streams = new Map();
    let traffic = Promise.resolve(), monitorError;
    const queue = fn => { traffic = traffic.then(fn).catch(error => { monitorError = error; }); };
    monitor = async () => { await bounded(() => traffic); if (monitorError) throw monitorError; };
    const message = (requestId, ts, data) => { tracker.onEventSourceMessage({ requestId, ts }); if (data?.startsWith('{') && JSON.parse(data).final != null) expected.add(requestId); };
    const chunk = (requestId, data, ts) => { const v = streams.get(requestId); if (!v) return; v.ts = ts; v.parser.xhr = { status: 200, responseText: v.decoder.write(Buffer.from(data, 'base64')) }; v.parser.progress = 0; v.parser._onStreamProgress(); };
    expectDisconnect = () => { for (const id of active) expected.add(id); };
    cdp.on('Network.requestWillBeSent', p => { active.add(p.requestId); tracker.onRequest({ requestId: p.requestId, url: p.request.url }); });
    cdp.on('Network.responseReceived', p => queue(async () => {
      tracker.onResponse({ requestId: p.requestId, url: p.response.url, status: p.response.status, contentType: p.response.mimeType });
      if (p.type === 'XHR' && p.response.mimeType === 'text/event-stream' && new URL(p.response.url).origin === new URL(payload.pico_ui_base).origin) {
        const v = { parser: new SSE(p.response.url, { start: false }), decoder: new StringDecoder('utf8') }; streams.set(p.requestId, v);
        v.parser.dispatchEvent = e => { if (e?.data !== undefined) message(p.requestId, v.ts, e.data); };
        const { bufferedData } = await bounded(() => cdp.send('Network.streamResourceContent', { requestId: p.requestId })); chunk(p.requestId, bufferedData, p.timestamp * 1000);
      }
    }));
    cdp.on('Network.dataReceived', p => queue(() => { if (p.data) chunk(p.requestId, p.data, p.timestamp * 1000); }));
    cdp.on('Network.eventSourceMessageReceived', p => queue(() => message(p.requestId, p.timestamp * 1000, p.data)));
    cdp.on('Network.loadingFailed', p => queue(() => { tracker.onLoadingFailed({ requestId: p.requestId, canceled: p.canceled, expectedDisconnect: expected.has(p.requestId) }); active.delete(p.requestId); expected.delete(p.requestId); streams.delete(p.requestId); }));
    cdp.on('Network.loadingFinished', p => queue(() => { const v = streams.get(p.requestId); if (v) v.parser._onStreamLoaded(); tracker.onLoadingFinished(p); active.delete(p.requestId); expected.delete(p.requestId); streams.delete(p.requestId); }));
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
  async function selectDeepMode() {
    stage = 'mode';
    evidence.deep_mode_selected = false;
    const deep = page.locator('[data-testid="composer-plus-mode-pico-deep"]').first();
    await bounded(() => deep.waitFor({ state: 'visible' }));
    if (await bounded(() => deep.getAttribute('aria-pressed')) !== 'true') {
      await bounded(() => deep.click());
      await bounded(() => page.locator('[data-testid="composer-plus-mode-pico-deep"][aria-pressed="true"]').first().waitFor({ state: 'visible' }));
    }
    evidence.deep_mode_selected = true;
  }
  async function showDelivery() {
    const toggle = page.locator('[data-testid="main-delivery-toggle"]').first(); await bounded(() => toggle.waitFor({ state: 'visible' }));
    if (await bounded(() => toggle.getAttribute('aria-expanded')) !== 'true') await bounded(() => toggle.click());
    await bounded(() => page.locator('[data-testid="main-delivery-item"]').first().waitFor({ state: 'visible' }));
  }
  async function snapshot() {
    stage = 'history'; await showDelivery();
    const close = page.getByRole('button', { name: '关闭预览', exact: true });
    if (await bounded(() => close.count())) await bounded(() => close.click());
    const chains = page.locator('[data-testid="pico-thinking-chain"][data-expanded="false"]');
    for (let i = await bounded(() => chains.count()); i > 0; i--) await bounded(() => chains.first().click());
    const view = await bounded(() => page.evaluate(() => ({
      messages: [...document.querySelectorAll('.message-render:has(.agent-turn)')].map(e => [e.id, e.querySelector('.text-message')?.textContent.trim() || '']),
      steps: ['section[aria-label="执行步骤"] li p:first-child', '.tool-status-text', '[data-testid="pico-thinking-chain-body"]'].flatMap(source => [...document.querySelectorAll(source)].flatMap(e =>
        (source.includes('thinking-chain') && e.children.length ? [...e.children] : [e]).flatMap(node => node.textContent.split('\n').map(line => line.trim()).filter(Boolean).map(line => ({ source, msgId: e.closest('.message-render')?.id || '', line, windowSize: source.includes('thinking-chain') && e.children.length, running: e.closest('[data-testid="pico-thinking-chain"]')?.getAttribute('data-submitting') === 'true' }))))),
      files: [...document.querySelectorAll('[data-testid="main-delivery-item"] p[title]')].map(e => e.title),
    })));
    view.events = []; for (const rid of Object.keys(run_statuses)) view.events.push(...(await api(`runs/${encodeURIComponent(rid)}/events`)).events.map((e, index) => ({ key: JSON.stringify([rid, e.id ?? e.seq ?? index]), rid, type: e.type, tool: e.payload?.tool ?? e.payload?.name, content: e.payload })));
    view.ids = (await artifacts()).map(a => a.id); return view;
  }
  function stepsIntact(before, after) {
    if (!after.steps.length) return false;
    const oldKeys = new Set(before.events.map(e => e.key)), fresh = after.events.filter(e => !oldKeys.has(e.key));
    for (const key of new Set(before.steps.map(s => JSON.stringify([s.source, s.msgId])))) {
      const group = view => view.steps.filter(s => JSON.stringify([s.source, s.msgId]) === key);
      const oldRows = group(before), currentRows = group(after), chain = oldRows[0].source.includes('thinking-chain'), isStep = s => !chain || s.line.startsWith('▸ ');
      if (chain && !currentRows.filter(s => !isStep(s)).map(s => s.line).join('\n').startsWith(oldRows.filter(s => !isStep(s)).map(s => s.line).join('\n'))) return false;
      const old = oldRows.filter(isStep), current = currentRows.filter(isStep);
      if (!old.length) continue;
      const lines = old.map(s => s.line), last = lines.at(-1), candidates = [lines];
      const draft = before.events.findLast(e => e.type === 'tool.drafting' && e.content?.step_line?.trim() === last.replace(/^▸ /, ''));
      if (draft) {
        const later = after.events.slice(after.events.findIndex(e => e.key === draft.key) + 1).filter(e => e.rid === draft.rid);
        const stop = later.findIndex(e => e.type.startsWith('tool.') && !(e.tool === draft.tool && ['tool.drafting', 'tool.call'].includes(e.type)));
        for (const e of (stop < 0 ? later : later.slice(0, stop))) if (e.tool === draft.tool && ['tool.drafting', 'tool.call'].includes(e.type) && e.content?.step_line) candidates.push([...lines.slice(0, -1), (last.startsWith('▸ ') ? '▸ ' : '') + e.content.step_line.trim()]);
      }
      const kept = candidates.some(expected => Array.from({ length: expected.length + 1 }, (_, offset) => offset).some(offset => {
        const tail = expected.slice(offset), sliding = offset > 0;
        if (sliding && !(old[0].running && current[0]?.running && currentRows[0]?.windowSize === 8)) return false;
        return current.some((_, start) => (!sliding || start === 0) && tail.every((line, i) => current[start + i]?.line === line) && (!sliding || current.slice(tail.length).length >= offset && current.slice(tail.length).every(s => fresh.some(e => e.content?.step_line?.trim() === s.line.replace(/^▸ /, '')))));
      }));
      if (!kept) return false;
    }
    return true;
  }
  async function history(before) {
    stage = 'history';
    if (new URL(page.url()).pathname !== `/c/${conversation_id}`) throw new Error('conversation changed');
    for (const prompt of sent) await bounded(() => page.getByText(prompt, { exact: true }).first().waitFor({ state: 'visible' }));
    if (!before.messages.length || !before.steps.length || !before.files.length || !before.events.length) throw new Error('recovered history incomplete');
    while (left() > 0) {
      const after = await snapshot();
      if (!before.messages.some(([id, text]) => !after.messages.some(([other, content]) => id === other && content.startsWith(text))) && stepsIntact(before, after) && !['files', 'ids'].some(k => before[k].some(v => !after[k].includes(v))) && before.events.every(e => after.events.some(other => other.key === e.key && JSON.stringify(other) === JSON.stringify(e)))) { evidence.history_intact = true; return; }
      await pause();
    }
    throw new Error('recovered history incomplete');
  }
  async function selectVersion(artifact) {
    const buttons = page.locator(`[data-testid="human-delivery-chip"]:has(p[title="${artifact.title}"]) [data-testid="artifact-open-button"]`);
    for (let i = 0; i < await bounded(() => buttons.count()); i++) {
      const [response] = await bounded(() => Promise.all([page.waitForResponse(r => new URL(r.url()).pathname.startsWith('/api/pico/v1/artifacts/') && !new URL(r.url()).searchParams.has('download')), buttons.nth(i).click()]));
      if (new URL(response.url()).pathname === `/api/pico/v1/artifacts/${encodeURIComponent(artifact.id)}/content`) return;
      await bounded(() => page.getByRole('button', { name: '关闭预览', exact: true }).click());
    } throw new Error('version not selectable in page');
  }
  async function capture(rows, folder, historical = false) {
    await fs.mkdir(folder, { recursive: true });
    for (const artifact of rows) {
      stage = 'preview';
      const content = `artifacts/${encodeURIComponent(artifact.id)}/content`, pathname = `/api/pico/v1/${content}`, pane = historical || /\.(py|csv|json)$/.test(artifact.title);
      await showDelivery();
      if (await page.getByRole('button', { name: '关闭预览', exact: true }).count()) await bounded(() => page.getByRole('button', { name: '关闭预览', exact: true }).click());
      const item = page.locator(`[data-testid="main-delivery-item"]:has(p[title="${artifact.title}"])`).first();
      const inline = pane && !historical && !/\.(docx|xlsx|pptx)$/.test(artifact.title);
      const previewResponse = r => new URL(r.url()).pathname === pathname && !new URL(r.url()).searchParams.has('download');
      let opened;
      const observe = response => { if (previewResponse(response)) opened = response; };
      const open = () => historical ? selectVersion(artifact) : pane ? (async () => {
        await page.locator('[data-testid="main-delivery-open-panel"]').click();
        await page.locator(`[data-testid="human-delivery-chip"]:has(p[title="${artifact.title}"]) [data-testid="artifact-open-button"]`).first().click();
      })() : item.locator('[data-testid="main-delivery-open"]').click();
      if (inline) page.on('response', observe);
      try {
        if (inline) await bounded(open);
        else [opened] = await bounded(() => Promise.all([page.waitForResponse(previewResponse), open()]));
        const previewPane = page.locator('[data-testid="artifact-pane-preview"], [data-testid="main-delivery-html-preview"]').filter({ hasText: artifact.title }).first();
        await bounded(() => previewPane.waitFor({ state: 'visible' }));
        if (opened) {
          if (!opened.ok()) throw new Error('UI preview content missing');
          const previewBody = await bounded(() => opened.body());
          if (!previewBody.length) {
            if (!isEncodedResponse(opened)) throw new Error('UI preview content missing');
            const rendered = await bounded(() => previewPane.evaluate(async root => {
              const iframe = root.querySelector('iframe');
              if (iframe) return Boolean(iframe.getAttribute('srcdoc')?.trim());
              const text = root.querySelector('[data-testid="artifact-inline-preview"]');
              if (text) return Boolean(text.textContent?.trim());
              const media = root.querySelector('img[src], embed[src]');
              if (media) {
                const src = media.getAttribute('src');
                if (!src) return false;
                const blob = await fetch(src).then(r => r.ok ? r.blob() : null);
                return Boolean(blob && blob.size > 0);
              }
              return false;
            }));
            if (!rendered) throw new Error('UI preview content missing');
          }
        }
      } finally { if (inline) page.off('response', observe); }
      if (await bounded(() => page.locator('[data-testid="artifact-action-error"]').isVisible())) throw new Error('artifact preview failed');
      if (pane && !/\.(docx|xlsx|pptx)$/.test(artifact.title) && !(await bounded(() => page.locator('[data-testid="artifact-inline-preview"]').textContent())).trim()) throw new Error('empty text preview');
      stage = 'download';
      let downloadEvent, downloadResp;
      const isDownloadResp = r => new URL(r.url()).pathname === pathname && new URL(r.url()).searchParams.get('download') === 'true';
      const onDownload = dl => { downloadEvent = dl; };
      const onDownloadResp = r => { if (isDownloadResp(r)) downloadResp = r; };
      const verifyDownloadFile = async dl => {
        const dlPath = await bounded(() => dl?.path?.());
        if (!dlPath || !(await fs.stat(dlPath)).size) throw new Error('UI download missing');
      };
      page.on('download', onDownload);
      page.on('response', onDownloadResp);
      try {
        const [outcome] = await bounded(() => Promise.all([Promise.race([
          page.waitForResponse(isDownloadResp, { timeout: left() }).then(response => ({ response })),
          page.waitForEvent('download', { timeout: left() }).then(download => ({ download })),
        ]), (pane ? page.locator('[data-testid="artifact-pane-preview"] [data-testid="artifact-download-button"]') : item.locator('[data-testid="main-delivery-download"]')).click()]));
        const downloaded = outcome.response ?? downloadResp;
        downloadEvent = outcome.download ?? downloadEvent;
        if (downloaded) {
          if (!downloaded.ok()) throw new Error('UI download missing');
          const downloadBody = await bounded(() => downloaded.body());
          if (!downloadBody.length) {
            if (!isEncodedResponse(downloaded)) throw new Error('UI download missing');
            downloadEvent = downloadEvent ?? await bounded(() => page.waitForEvent('download', { timeout: left() }));
          }
        }
        if (!downloaded || downloadEvent) await verifyDownloadFile(downloadEvent);
      } finally { page.off('download', onDownload); page.off('response', onDownloadResp); }
      const preview = await api(`${content}?preview=1`, true), download = await api(`${content}?download=true`, true);
      if (!preview.length || !download.length) throw new Error('empty artifact preview/download'); await fs.writeFile(path.join(folder, artifact.title), download);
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
        await selectDeepMode();
        if (turn.attachments?.length) {
          stage = 'upload';
          await bounded(() => page.locator('input[type="file"]').setInputFiles(turn.attachments));
          await bounded(() => page.waitForFunction(names => names.every(name => { const chip = [...document.querySelectorAll('[data-testid="composer-attached-file"]')].find(e => e.dataset.filename === name); return chip && !chip.querySelector('svg.spinner'); }), turn.attachments.map(file => path.basename(file))));
        }
        stage = 'send'; await bounded(() => sendPrompt(page, turn.prompt)); sent.push(turn.prompt);
        const roundIds = new Set(); let stopping = false;
        while (true) {
          stage = 'run';
          await monitor();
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
            const beforeRefresh = await snapshot(); expectDisconnect(); await bounded(() => page.goto(new URL(`/c/${conversation_id}`, payload.pico_ui_base).href, { waitUntil: 'domcontentloaded' }));
            await history(beforeRefresh); evidence.refreshed_mid_run = evidence.same_session_reconnected = true;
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
        if (payload.case_id === 'E5' && index === 1) { if (new URL(page.url()).pathname !== `/c/${conversation_id}`) throw new Error('resume changed session'); evidence.resumed_same_session = true; }
        if (payload.case_id === 'E7') {
          const rows = await artifacts(), version = names.map(name => rows.find(a => a.title === name && roundIds.has(a.run_id)));
          if (version.some(a => !a)) throw new Error('version artifact missing');
          await capture(version, path.join(output, 'versions', `v${index + 1}`)); versions.push(version);
        }
      }
      if (payload.case_id === 'E4') {
        const beforeClose = await snapshot(); expectDisconnect(); await closeContext(); evidence.context_a_closed = true;
        await openContext(); evidence.context_b_isolated = true;
        await bounded(() => page.goto(new URL(`/c/${conversation_id}`, payload.pico_ui_base).href, { waitUntil: 'domcontentloaded' }));
        await history(beforeClose); evidence.same_session_recovered = true;
        await selectDeepMode();
      }
      const rows = await artifacts(), final = payload.case_id === 'E7' ? versions.at(-1) : names.map(name => rows.find(a => a.title === name && run_statuses[a.run_id] === 'succeeded'));
      if (final.some(a => !a)) throw new Error('final artifact missing');
      await capture(final, output);
      if (payload.case_id === 'E7') {
        if (versions.length !== 4) throw new Error('four versions required');
        for (const [i, version] of versions.entries()) await capture(version, path.join(output, 'versions', `v${i + 1}`), true);
        evidence.versions_verified = ['v1', 'v2', 'v3', 'v4'];
      }
      evidence.preview_ok = evidence.download_ok = true;
      stage = 'events';
      const records = [];
      for (const rid of Object.keys(run_statuses)) records.push({ events: (await api(`runs/${encodeURIComponent(rid)}/events`)).events });
      await monitor(); Object.assign(evidence, summarizeRunEvents(records), tracker.snapshot(), { conversation_id, run_ids: Object.keys(run_statuses),
        run_statuses, status: 'succeeded' });
      const screenshot = path.join(root, `${payload.case_id}-final.png`);
      await bounded(() => page.screenshot({ path: screenshot, fullPage: true }));
      if (!(await fs.stat(screenshot)).size) throw new Error('empty final screenshot');
      stage = 'network'; await monitor(); Object.assign(evidence, tracker.snapshot());
      if (evidence.sse_disconnects || evidence.proxy_errors) throw new Error('unexpected SSE disconnect or proxy error');
    } catch (error) { await saveFailure(error, true); throw error;
    } finally {
      stage = 'cleanup';
      try { if (context) await closeContext(); }
      finally { if (browser) await bounded(() => browser.close(), true); }
    }
    if (left(true) <= 0) throw new Error('browser deadline exceeded');
    return sanitizeHar({ ...evidence, elapsed_seconds: (now() - started) / 1000 }, secrets);
  } catch (error) { if (!failureSaved) await saveFailure(error); throw new Error(sanitizeHar(error.message, secrets)); }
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
