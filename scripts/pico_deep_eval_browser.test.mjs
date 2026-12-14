import test from 'node:test'; import assert from 'node:assert/strict';
import fs from 'node:fs/promises'; import path from 'node:path'; import { runInNewContext } from 'node:vm';
import { spawn } from 'node:child_process'; import { createInterface } from 'node:readline'; import { executeBrowserCase } from './pico_deep_eval_browser.mjs';
import { DRILL_SCHOOL_ID, formatCheckpoint, parseHostReply } from './pico_deep_eval_browser_lib.mjs';
const cases = JSON.parse(await fs.readFile(new URL('../testdata/deep-eval/cases.json', import.meta.url))).cases;
const secrets = ['synthetic-password', 'synthetic-edu-token', 'synthetic-ticket', 'synthetic-pico-token', 'synthetic-renewed-token'];
process.env.EDU_ACCEPT_PASSWORD = secrets[0];
async function fixture(t, id = 'E1', options = {}) {
  await fs.mkdir(path.join(process.cwd(), '.gpt-out'), { recursive: true });
  const out_dir = await fs.mkdtemp(path.join(process.cwd(), '.gpt-out/browser-test-'));
  t.after(() => fs.rm(out_dir, { recursive: true, force: true }));
  const cid = options.cid ?? 'cid'; const p = { school_id: DRILL_SCHOOL_ID, login_name: 'drill.synthetic', edu_base: 'https://edu.example', pico_ui_base: 'https://pico.example', case_id: id, out_dir, timeout_s: options.reserveClose ? .5 : 5, turns: cases.find(c => c.id === id).turns };
  const state = { actions: [], messages: [], contexts: [], turn: 0, polls: 0, stopped: false, authorized: false, historyPolls: 0, clock: 0 };
  const names = cases.find(c => c.id === id).required_artifacts.filter(n => n !== 'reconciliation.csv');
  const artifacts = () => Array.from({ length: state.turn }, (_, i) => names.map(title =>
    ({ id: `${i + 1}-${title}`, title, run_id: `r${i + 1}` }))).flat().filter(a =>
      !(options.missingVersion && a.run_id === 'r2') && !(options.lostOldVersion && state.turn === 4 && a.run_id === 'r1') && !(id === 'E3' && state.polls < 2));
  const response = body => new Response(typeof body === 'string' ? body : JSON.stringify(body)); const emit = (ctx, name, data) => ctx.handlers[`Network.${name}`]?.(data);
  function respond(ctx, url) {
    const isArtifact = url.includes('/artifacts/'), isDownload = url.includes('download=true');
    const emptyBody = options.uiEmptyContent || (options.uiEmptyDownloadOnly && isDownload);
    const headers = () => options.uiEncoding && isArtifact ? { 'content-encoding': options.uiEncoding } : {};
    const r = { url: () => url, request: () => ({ method: () => url.endsWith('/refresh') ? 'POST' : 'GET' }), headers, ok: () => !isArtifact || !options.uiContentError, json: async () => ({ token: secrets[3] }), body: async () => Buffer.from(emptyBody ? '' : 'preview') };
    state.actions.push(['ui-response', url]);
    for (const fn of ctx.listeners.response ?? []) fn(r);
    for (const w of [...ctx.waiters]) if (w.predicate(r)) { ctx.waiters.splice(ctx.waiters.indexOf(w), 1); w.resolve(r); }
  }
  function locator(selector, ctx) {
    const title = selector.match(/p\[title="([^"]+)"\]/)?.[1], choices = artifacts().filter(a => a.title === title && !(options.oldUiMissing && state.turn === 4 && a.id.startsWith('1-')));
    return { first() { return this; }, nth(i) { return locator(`${selector}@${i}`, ctx); }, filter({ hasText }) { return locator(`${selector}:${hasText}`, ctx); },
      locator(s) { return locator(`${selector}/${s}`, ctx); }, async count() {
        if (selector === 'close-preview') return Number(!!ctx.preview);
        if (selector.includes('pico-thinking-chain')) return Number(['chain', 'both'].includes(options.processView) && !ctx.chainExpanded && !(state.recovered && options.lostPart === 'steps'));
        return selector.includes('human-delivery-chip') ? choices.length : 1;
      },
      async isVisible() { return selector.includes('artifact-action-error') ? !!options.previewError : selector.includes('stop-') ? !state.stopped : true; },
      async textContent() { return options.emptyInline ? '  ' : 'synthetic text preview'; },
      async getAttribute(name) {
        if (selector.includes('composer-plus-mode-pico-deep') && name === 'aria-pressed') return ctx.deepMode ? 'true' : 'false';
        return ctx.expanded ? 'true' : 'false';
      },
      async evaluate(fn) {
        assert.ok(selector.includes('artifact-pane-preview') || selector.includes('main-delivery-html-preview'));
        const kind = options.uiPreviewKind ?? (/\.(py|csv|json)$/.test(selector) ? 'inline' : 'iframe');
        const empty = !!options.uiPreviewEmpty;
        const mediaSrc = options.uiMediaSrc ?? 'blob:https://pico.example/synthetic';
        const el = (attrs, textContent = '') => ({ getAttribute: k => attrs[k] ?? null, textContent });
        const root = {
          querySelector(q) {
            if (q === 'iframe' && kind === 'iframe') return el({ srcdoc: empty ? '' : '<html><body>synthetic preview</body></html>' });
            if (q === '[data-testid="artifact-inline-preview"]' && kind === 'inline') return el({}, empty ? '  ' : 'synthetic text preview');
            if (q === 'img[src], embed[src]' && ['img', 'embed'].includes(kind)) return el({ src: mediaSrc });
            return null;
          },
        };
        const mockFetch = async url => {
          assert.equal(url, mediaSrc);
          return { ok: !options.uiMediaError, blob: async () => ({ size: empty ? 0 : 128 }) };
        };
        return await runInNewContext(`(${fn.toString()})`, { fetch: mockFetch })(root);
      },
      async waitFor() {
        if (options.previewMissing && selector.includes('preview')) throw Error('preview missing ' + secrets[3]);
        if (options.deepModeMissing && selector.includes('composer-plus-mode-pico-deep')) throw Error('deep mode missing ' + secrets[3]);
        if (selector.includes('composer-plus-mode-pico-deep') && selector.includes('aria-pressed="true"') && !ctx.deepMode) throw Error('deep mode stuck ' + secrets[3]);
      },
      async setInputFiles(files) { state.actions.push(['upload', files]); state.uploadReady = !options.delayedUpload; }, async fill(value) { ctx.input = value; },
      async press() { await this.click(); }, async click() {
        if (selector.includes('composer-plus-mode-pico-deep')) { state.actions.push('deep-mode'); if (!options.deepModeStuck) ctx.deepMode = true; }
        if (selector.includes('artifact-open-button')) { const a = choices[Number(selector.match(/@(\d+)$/)?.[1] ?? 0)]; ctx.panel = a.id; ctx.preview = true; state.actions.push(['pane-open', a.id]); if (!options.inline) respond(ctx, `${p.pico_ui_base}/api/pico/v1/artifacts/${a.id}/content?preview=1`); }
        if (selector.endsWith('[data-testid="main-delivery-open"]')) { ctx.panel = artifacts().find(a => a.title === title && a.run_id === `r${state.turn}`).id; respond(ctx, `${p.pico_ui_base}/api/pico/v1/artifacts/${ctx.panel}/content?preview=1`); }
        if (selector.includes('delivery-download') || selector.includes('artifact-download-button')) {
          if (!options.inline) {
            if (!options.uiDownloadEventOnly) respond(ctx, `${p.pico_ui_base}/api/pico/v1/artifacts/${ctx.panel}/content?download=true`);
            if (options.uiDownloadFileBytes !== undefined) {
              const emitDownload = async () => {
                const dlFile = path.join(out_dir, `dl-${state.actions.length}-${ctx.panel}`);
                await fs.writeFile(dlFile, Buffer.alloc(options.uiDownloadFileBytes, 65));
                const dl = { path: async () => options.uiDownloadNoPath ? null : dlFile };
                state.actions.push(['ui-download-file', ctx.panel, options.uiDownloadFileBytes]);
                for (const fn of ctx.listeners.download ?? []) fn(dl);
                for (const resolve of ctx.downloadWaiters.splice(0)) resolve(dl);
              };
              if (options.uiDownloadAsync) setImmediate(() => { void emitDownload(); });
              else await emitDownload();
            }
          }
          if (options.inline && !options.noDownload) { const dlFile = path.join(out_dir, `dl-${state.actions.length}-${ctx.panel}`); await fs.writeFile(dlFile, Buffer.alloc(options.uiDownloadFileBytes ?? 16, 65)); const dl = { path: async () => options.uiDownloadNoPath ? null : dlFile }; state.actions.push(['ui-download', ctx.panel]); for (const fn of ctx.listeners.download ?? []) fn(dl); for (const resolve of ctx.downloadWaiters.splice(0)) resolve(dl); }
        }
        if (selector === 'close-preview') { ctx.preview = false; state.actions.push('preview-closed'); }
        if (selector.includes('pico-thinking-chain')) { ctx.chainExpanded = true; state.actions.push('chain-expanded'); }
        if (selector.includes('toggle')) ctx.expanded = true;
        if (selector.includes('stop-')) { state.stopped = true; state.actions.push('stop'); emit(ctx, 'loadingFailed', { requestId: 's', canceled: true }); }
        if (selector === 'send') {
          assert.equal(ctx.deepMode, true, 'sent prompt without deep mode');
          assert.notEqual(state.uploadReady, false, 'sent before final file metadata');
          if (id === 'E5' && state.turn) assert.ok(state.authorized, 'resume before host approval');
          ctx.started = true; state.turn++; state.polls = 0; if (options.resetDeepEachTurn) ctx.deepMode = false; ctx.url = `${p.pico_ui_base}/c/${options.urlFromTasks ? 'new' : cid}`; state.actions.push(['send', ctx.input]);
          emit(ctx, 'requestWillBeSent', { requestId: 's', request: { url: `${p.pico_ui_base}/api/events` } });
          if (options.preheaderFailure) emit(ctx, 'loadingFailed', { requestId: 's', canceled: false });
          emit(ctx, 'responseReceived', { requestId: 's', type: options.xhr ? 'XHR' : 'EventSource', response: { url: `${p.pico_ui_base}/api/events`, status: options.proxyStatus ?? 200, mimeType: 'text/event-stream' } });
          for (let i = 0; i < 10; i++) { const timestamp = 100 + i * 100; if (options.xhr) { const b = Buffer.from('data: ' + JSON.stringify({ text: '合成' }) + '\n\n'); for (const data of [b.subarray(0, 13), b.subarray(13)]) emit(ctx, 'dataReceived', { requestId: 's', timestamp, data: data.toString('base64') }); } else emit(ctx, 'eventSourceMessageReceived', { requestId: 's', timestamp, data: '{}' }); }
          if (options.finalClose || options.midDisconnect) { if (options.finalClose) emit(ctx, 'dataReceived', { requestId: 's', timestamp: 1001, data: Buffer.from('data: {"final":true}\n\n').toString('base64') }); emit(ctx, 'loadingFailed', { requestId: 's', canceled: true }); }
        }
        if (selector.endsWith('[data-testid="main-delivery-open"]') && options.textEntry && id === 'E6') throw Error('text open is download-only');
        if (selector.includes('main-delivery-open') || selector.includes('main-delivery-download')) state.actions.push(selector);
      } };
  }
  const deps = { ...(options.historyClock || options.lostPart || options.noDownload ? { now: () => state.clock } : {}),
    sleep: async ms => { if (options.historyClock || options.lostPart || options.noDownload) state.clock += ms; }, checkpoint: async message => {
    state.messages.push(JSON.parse(formatCheckpoint(message))); if (options.reserveClose && message.type === 'session') await new Promise(resolve => setTimeout(resolve, 500));
    if (message.type === 'stopped') { assert.ok(state.stopped); assert.equal(state.status, 'stopped'); await new Promise(resolve => setImmediate(resolve)); state.authorized = !options.reject; }
    return parseHostReply(JSON.stringify({ continue: !(options.reject && message.type === 'stopped') }));
  }, fetchImpl: async (raw, init) => {
    const url = new URL(raw); state.actions.push(url.pathname + url.search); if (url.pathname.endsWith('/auth/login')) { assert.equal(JSON.parse(init.body).password, secrets[0]); assert.equal(JSON.parse(init.body).login_name, p.login_name); return response(options.ssoFail ? {} : { access_token: secrets[1] }); }
    if (url.pathname.endsWith('/web-ticket')) { assert.equal(init.headers.authorization, `Bearer ${secrets[1]}`); return response({ ticket: secrets[2] }); }
    assert.equal(init.headers.authorization, `Bearer ${state.renewed ? secrets[4] : secrets[3]}`); if (options.expires && state.turn && (!state.renewed || options.retry401)) return new Response('', { status: 401 });
    if (url.pathname.endsWith('/tasks')) return response({ tasks: state.turn && !options.emptyTasks ? [{ conversation_id: cid, latest_run: { id: `r${state.turn}`, status: 'running' } }] : [] });
    if (url.pathname.endsWith('/events')) return response({ events: options.historyCase ? options.historyCase[state.recovered ? 'eventsAfter' : 'eventsBefore'] : [
      { type: 'agent.step', created_at: new Date(0).toISOString(), payload: { phase: 'model' } }, { type: 'agent.settled', created_at: new Date(900000).toISOString() }, { type: 'run.timing', created_at: new Date(900000).toISOString(), payload: { ms: { done: 900000 }, rounds_ms: [[0, 900000]] } }, { type: 'run.look_check' }, { type: 'compaction.end' }, { type: 'sandbox.session', payload: { url: 'https://public.example/policy?token=synthetic-pico-token' } },
    ] });
    if (url.pathname.includes('/runs/')) {
      state.polls++; const status = id === 'E5' && state.turn === 1 ? (state.stopped ? 'stopped' : 'running') : state.polls < 3 ? 'running' : options.failedRun ? 'failed' : 'succeeded';
      state.status = status; if (status === 'succeeded') { emit(state.contexts.at(-1), 'loadingFinished', { requestId: 's' }); emit(state.contexts.at(-1), 'eventSourceMessageReceived', { requestId: 's', timestamp: 9999 }); }
      return response({ run: { id: `r${state.turn}`, status } });
    }
    if (url.pathname.endsWith('/artifacts')) return response({ artifacts: artifacts() });
    if (url.pathname.endsWith('/content')) {
      assert.ok(artifacts().some(a => url.pathname.includes(`/${a.id}/`)), 'unknown or lost version');
      return response(options.emptyContent ? '' : url.pathname.split('/').at(-2));
    }
    throw Error('unexpected fake request');
  }, launchBrowser: async () => ({ async close() { state.actions.push('browser-close'); }, async newContext(config) {
    assert.equal(config.storageState, undefined); assert.equal(config.recordHar.content, 'omit');
    const ctx = { handlers: {}, closed: false, url: `${p.pico_ui_base}/c/new`, expanded: false, deepMode: !!options.deepModeAlready, waiters: [], listeners: {}, downloadWaiters: [], preview: !!options.previewOpen, chainExpanded: false };
    state.contexts.push(ctx); state.actions.push('context-open');
    const page = { async waitForFunction(fn, names) { assert.equal(names.length, p.turns[0].attachments.length); await new Promise(resolve => setImmediate(resolve)); if (options.uploadFailed) throw Error('upload failed ' + secrets.slice(0, 4).join(' ')); state.uploadReady = true; },
      async evaluate(fn) {
        const lost = state.recovered && options.lostPart;
        if (state.recovered) state.historyPolls++;
        let steps = options.emptyBefore || lost === 'steps' || (state.recovered && state.historyPolls <= (options.stepsDelay ?? 0)) ? [] : ['已读取附件', '已核对数据'];
        if (lost === 'partialSteps') steps = steps.slice(0, 1);
        if (options.blankSteps) steps = [' ', '\t'];
        if (options.historyCase) steps = options.historyCase[state.recovered ? 'after' : 'before'];
        const running = options.historyCase?.[state.recovered ? 'runningAfter' : 'runningBefore'] ?? false;
        const closest = selector => selector === '.message-render' ? { id: state.recovered && options.historyOtherMessage ? 'assistant-2' : 'assistant-1' } : { getAttribute: () => String(running) };
        const document = { querySelectorAll(selector) {
          state.actions.push(['snapshot-selector', selector]);
          if (selector === '.message-render:has(.agent-turn)') return lost === 'assistant' ? [] : [{ id: 'assistant-1', querySelector: () => ({ textContent: '已完成的分析' }) }];
          if (selector === '[data-testid="main-delivery-item"] p[title]') return (lost === 'files' ? [] : names).map(title => ({ title }));
          if (selector.includes('执行步骤')) return ctx.preview || options.processView === 'chain' ? [] : [...steps, ...(state.recovered && options.growingTimeline ? ['已生成报告'] : [])].map(textContent => ({ textContent, closest: () => null }));
          if (selector === '.tool-status-text') return [];
          if (selector === '[data-testid="pico-thinking-chain-body"]') return ctx.chainExpanded ? [{ textContent: steps.join(options.chainTransition && !state.recovered ? '' : '\n'), children: (running || options.chainTransition && !state.recovered) ? steps.map(textContent => ({ textContent })) : [], closest }] : [];
          throw Error('unexpected snapshot selector: ' + selector);
        } };
        return JSON.parse(JSON.stringify(runInNewContext('(' + fn.toString() + ')()', { document })));
      }, locator: s => locator(s, ctx), getByRole: (role, opts) => locator(opts?.name === '关闭预览' ? 'close-preview' : 'send', ctx),
      getByText: prompt => ({ first() { return this; }, async waitFor() { assert.ok(!options.lostHistory && state.actions.some(a => Array.isArray(a) && a[0] === 'send' && a[1] === prompt)); } }),
      async waitForTimeout() {}, url: () => options.urlFromTasks && !state.recovered ? `${p.pico_ui_base}/c/new` : ctx.url, async goto(url) { if (url.endsWith('/c/' + cid)) { state.recovered = true; ctx.chainExpanded = false; state.actions.push('reconnect'); if (ctx.started) emit(ctx, 'loadingFailed', { requestId: 's', canceled: true }); } if (url.includes('edu-sso')) assert.equal(new URL(url).searchParams.get('ticket'), secrets[2]); ctx.url = url.includes('edu-sso') ? `${p.pico_ui_base}/c/new` : url; if (url.includes('edu-sso')) respond(ctx, `${p.pico_ui_base}/api/auth/refresh`); },
      async reload() { ctx.chainExpanded = false; ctx.preview = !!options.previewOpen; state.recovered = true; state.actions.push('reload'); assert.ok(state.polls >= 2 && state.polls < 3); emit(ctx, 'loadingFailed', { requestId: 's', canceled: true }); },
      waitForResponse: predicate => new Promise(resolve => ctx.waiters.push({ predicate, resolve })),
      waitForEvent: name => new Promise(resolve => { assert.equal(name, 'download'); ctx.downloadWaiters.push(resolve); }),
      on(name, fn) { (ctx.listeners[name] ??= new Set()).add(fn); }, off(name, fn) { ctx.listeners[name]?.delete(fn); },
      async screenshot({ path: file }) { if (options.screenshotFail) throw Error('capture failed ' + secrets[3]); await fs.writeFile(file, options.emptyScreenshot ? '' : 'synthetic PNG'); } };
    return Object.assign(ctx, { setDefaultTimeout() {}, request: { async post(url, opts) { assert.ok(url.endsWith('/api/auth/refresh')); assert.ok(opts.timeout > 0 && opts.timeout <= p.timeout_s * 1000); state.renewed = !options.refreshFail; return { ok: () => !options.refreshFail, json: async () => ({ token: secrets[4] }) }; } }, async newPage() { return page; },
      async newCDPSession() { return { on: (name, fn) => { ctx.handlers[name] = fn; }, async send(name) { assert.ok(['Network.enable', 'Network.streamResourceContent'].includes(name)); return { bufferedData: '' }; } }; },
      async close() { if (options.reserveClose) await new Promise(resolve => setTimeout(resolve, 25)); ctx.closed = true; state.actions.push('context-close'); await fs.writeFile(config.recordHar.path, JSON.stringify({ log: { pages: [{ id: `page-${state.contexts.indexOf(ctx) + 1}` }], entries: [{ request: { url: `${p.pico_ui_base}/api/sso?ticket=${secrets[2]}`, headers: [{ name: 'Authorization', value: secrets[3] }] }, comment: secrets.slice(0, state.renewed ? 5 : 4).join(' ') }] } })); if (options.closeFailure) throw Error(secrets[3]); } });
  } }) }; return { p, deps, state };
}
for (const id of ['E1', 'E6', 'E8']) test(`${id} attachment, SSO, preview/download, redacted evidence`, async t => {
  const { p, deps, state } = await fixture(t, id), e = await executeBrowserCase(p, deps);
  assert.ok(e.sso_ok && e.preview_ok && e.download_ok); assert.equal(e.look_checks, 1); assert.equal(e.active_work_seconds, 900); assert.equal(e.compactions, 1); assert.equal(e.compaction_failed, 0); assert.deepEqual(e.visited_urls, ['https://public.example/policy']); assert.equal(e.login_attempted, false);
  assert.deepEqual(state.messages.map(m => m.type), ['session', 'run']); assert.equal(e.status, 'succeeded');
  assert.deepEqual(state.actions.filter(a => a[0] === 'upload').flatMap(a => a[1]), p.turns.flatMap(r => r.attachments ?? []));
  for (const name of cases.find(c => c.id === id).required_artifacts.filter(n => n !== 'reconciliation.csv')) {
    assert.ok((await fs.stat(path.join(p.out_dir, 'artifacts', name))).size); for (const action of id === 'E6' ? [] : ['open', 'download']) assert.ok(state.actions.some(a => typeof a === 'string' && a.includes(`p[title="${name}"]`) && a.endsWith(`[data-testid="main-delivery-${action}"]`)));
  }
  const files = await fs.readdir(path.join(p.out_dir, 'browser')), har = await fs.readFile(path.join(p.out_dir, 'browser/network.har'), 'utf8');
  assert.deepEqual(files.sort(), [`${id}-final.png`, 'network.har']); assert.ok((await fs.stat(path.join(p.out_dir, 'browser', `${id}-final.png`))).size); for (const s of secrets) assert.ok(!(har + JSON.stringify(e)).includes(s));
});
test('fail closed: payload, password, empty content, preview error, deadline', async t => {
  const f = await fixture(t); for (const change of [{ school_id: 'other' }, { login_name: 'teacher' }, { turns: [{ prompt: 'x', attachments: ['truth.json'] }] }, { turns: [] }]) await assert.rejects(executeBrowserCase({ ...f.p, ...change }, f.deps));
  delete process.env.EDU_ACCEPT_PASSWORD; try { await assert.rejects(executeBrowserCase(f.p, f.deps)); } finally { process.env.EDU_ACCEPT_PASSWORD = secrets[0]; }
  for (const options of [{ emptyContent: true }, { previewError: true }, { previewMissing: true }, { ssoFail: true }, { emptyScreenshot: true }, { failedRun: true }, { expires: true, refreshFail: true }, { expires: true, retry401: true }]) { const q = await fixture(t, 'E1', options); await assert.rejects(executeBrowserCase(q.p, q.deps), error => !secrets.some(s => error.message.includes(s))); }
  await assert.rejects(executeBrowserCase({ ...f.p, timeout_s: .02 }, { ...f.deps, launchBrowser: () => new Promise(() => {}) }));
});
test('E2 CDP seconds, finished SSE and pre-header transport failure', async t => {
  for (const preheaderFailure of [false, true]) { const f = await fixture(t, 'E2', { preheaderFailure }); let e; if (preheaderFailure) { await assert.rejects(executeBrowserCase(f.p, f.deps)); e = JSON.parse(await fs.readFile(path.join(f.p.out_dir, 'browser/failure.json'))); } else e = await executeBrowserCase(f.p, f.deps); assert.equal(e.sse_events, 10); assert.equal(e.sse_span_seconds, 900); assert.equal(e.sse_disconnects, 0); assert.equal(e.proxy_errors, Number(preheaderFailure)); }
});
for (const id of ['E3', 'E4']) test(`${id} recovers history and artifacts`, async t => {
  const f = await fixture(t, id), e = await executeBrowserCase(f.p, f.deps); assert.ok(e.history_intact); assert.equal(e.sse_disconnects, 0); assert.equal(e.proxy_errors, 0);
  if (id === 'E3') { assert.ok(e.refreshed_mid_run && e.same_session_reconnected); assert.ok(f.state.actions.includes('reconnect')); }
  else { assert.ok(e.context_a_closed && e.context_b_isolated && e.same_session_recovered); assert.equal(f.state.contexts.length, 2); assert.notEqual(f.state.contexts[0], f.state.contexts[1]); assert.ok(f.state.actions.indexOf('context-close') < f.state.actions.lastIndexOf('context-open')); assert.equal(f.state.actions.filter(a => a === '/api/v1/auth/login').length, 2); assert.equal(JSON.parse(await fs.readFile(path.join(f.p.out_dir, 'browser/network.har'))).log.entries.length, 2); assert.equal(JSON.parse(await fs.readFile(path.join(f.p.out_dir, 'browser/network.har'))).log.pages.length, 2); }
});
test('E5 waits for stopped state and host approval before resuming', async t => {
  for (const reject of [false, true]) { const f = await fixture(t, 'E5', { reject });
    if (reject) { await assert.rejects(executeBrowserCase(f.p, f.deps)); assert.equal(f.state.turn, 1); }
    else { const e = await executeBrowserCase(f.p, f.deps); assert.ok(e.stop_clicked && e.resumed_same_session); assert.equal(e.stopped_run_id, 'r1'); assert.equal(e.run_statuses.r1, 'stopped'); }
    assert.deepEqual(f.state.messages.map(m => m.type), reject ? ['session', 'run', 'stopped'] : ['session', 'run', 'stopped', 'run']);
  }
});
test('E7 four snapshots, final and old versions; missing version rejects', async t => {
  const f = await fixture(t, 'E7'), e = await executeBrowserCase(f.p, f.deps); assert.deepEqual(e.versions_verified, ['v1', 'v2', 'v3', 'v4']); assert.equal(e.completed_turns, 4); assert.equal(new Set(f.state.actions.filter(a => a[0] === 'pane-open').map(a => a[1])).size, 8);
  for (const dir of ['', ...e.versions_verified.map(v => `versions/${v}/`)]) for (const ext of ['docx', 'xlsx']) assert.equal(await fs.readFile(path.join(f.p.out_dir, 'artifacts', dir, `plan.${ext}`), 'utf8'), `${dir ? dir.match(/v(\d)/)[1] : 4}-plan.${ext}`);
  for (const options of [{ missingVersion: true }, { lostOldVersion: true }]) { const q = await fixture(t, 'E7', options); await assert.rejects(executeBrowserCase(q.p, q.deps)); }
});
test('real CLI stdin/stdout success, invalid payload, no password, host refusal and timeout', { timeout: 20000 }, async t => {
  const f = await fixture(t), preload = `import fs from 'node:fs/promises';import assert from 'node:assert/strict';import path from 'node:path';import Module from 'node:module';import {runInNewContext} from 'node:vm';const cases=${JSON.stringify(cases)},secrets=${JSON.stringify(secrets)},DRILL_SCHOOL_ID=${JSON.stringify(DRILL_SCHOOL_ID)};const f=await (${fixture.toString()})({after(){}},'E1',JSON.parse(process.env.PICO_BROWSER_TEST_OPTIONS || '{}'));globalThis.fetch=f.deps.fetchImpl;const original=Module._load;Module._load=function(id,...args){return id.endsWith('playwright')?{chromium:{launch:f.deps.launchBrowser}}:original.call(this,id,...args)};`;
  for (const mode of ['ok', 'invalid', 'password', 'reject', 'timeout', 'preview']) {
    const child = spawn(process.execPath, ['--import', `data:text/javascript,${encodeURIComponent(preload)}`, 'scripts/pico_deep_eval_browser.mjs'], { env: { ...process.env, PICO_BROWSER_TEST_OPTIONS: JSON.stringify(mode === 'preview' ? { previewMissing: true } : {}), EDU_ACCEPT_PASSWORD: mode === 'password' ? '' : secrets[0] } });
    t.after(() => child.kill('SIGKILL')); const messages = []; let stderr = ''; child.stderr.on('data', b => { stderr += b; });
    const exited = new Promise(resolve => child.on('close', resolve)); const lines = createInterface({ input: child.stdout });
    lines.on('line', line => { const m = JSON.parse(line); messages.push(m); if (m.type !== 'result' && mode !== 'timeout') child.stdin.write(JSON.stringify({ continue: mode !== 'reject' }) + '\n'); });
    child.stdin.write(JSON.stringify(mode === 'invalid' ? {} : { ...f.p, timeout_s: mode === 'timeout' ? 2 : 5 }) + '\n');
    assert.equal(await exited, mode === 'ok' ? 0 : 1); assert.equal(messages.some(m => m.type === 'result'), mode === 'ok');
    if (mode === 'ok') assert.deepEqual(messages.map(m => m.type), ['session', 'run', 'result']);
    if (mode === 'preview') { const raw = await fs.readFile(path.join(f.p.out_dir, 'browser/failure.json'), 'utf8'); assert.equal(JSON.parse(raw).stage, 'preview'); assert.match(JSON.parse(raw).message, /preview missing/); for (const s of secrets) assert.ok(!raw.includes(s)); }
    if (['reject', 'timeout'].includes(mode)) assert.deepEqual(messages.map(m => m.type), ['session']);
    for (const s of secrets) assert.ok(!(stderr + JSON.stringify(messages)).includes(s));
  }
});
test('independent teachers and empty task/history states never fabricate success', async t => {
  const a = await fixture(t, 'E1', { cid: 'conversation-a' }), b = await fixture(t, 'E6', { cid: 'conversation-b', urlFromTasks: true }); a.p.login_name = 'drill.synthetic.a'; b.p.login_name = 'drill.synthetic.b';
  const receipts = await Promise.all([executeBrowserCase(a.p, a.deps), executeBrowserCase(b.p, b.deps)]);
  assert.deepEqual(receipts.map(e => e.conversation_id), ['conversation-a', 'conversation-b']);
  for (const [id, options] of [['E1', { emptyTasks: true }], ['E4', { lostHistory: true }]]) {
    const f = await fixture(t, id, options); if (options.emptyTasks) f.p.timeout_s = .05;
    await assert.rejects(executeBrowserCase(f.p, f.deps));
  }
});
test('context close failure remains red and still removes raw credentials', async t => {
  const f = await fixture(t, 'E1', { closeFailure: true }); await assert.rejects(executeBrowserCase(f.p, f.deps));
  const files = await fs.readdir(path.join(f.p.out_dir, 'browser')); assert.ok(!files.some(n => n.startsWith('raw-'))); const har = await fs.readFile(path.join(f.p.out_dir, 'browser/network.har'), 'utf8');
  for (const secret of secrets) assert.ok(!har.includes(secret)); assert.ok(f.state.actions.includes('browser-close'));
});
for (const [n, id, options] of [[1, 'E1', { reserveClose: true }], [2, 'E2', { expires: true }], [3, 'E2', { xhr: true }], [4, 'E2', { xhr: true, finalClose: true }], [5, 'E1', { delayedUpload: true }], [6, 'E6', { textEntry: true, delayedUpload: true }], [7, 'E7', { oldUiMissing: true }], [8, 'E4', { lostPart: 'assistant' }]]) test(`review ${n}`, async t => {
  const f = await fixture(t, id, options);
  if ([1, 7, 8].includes(n)) { await assert.rejects(executeBrowserCase(f.p, f.deps)); if (n === 1) { await new Promise(resolve => setTimeout(resolve, 50)); assert.ok(!(await fs.readdir(path.join(f.p.out_dir, 'browser'))).some(n => n.startsWith('raw-'))); } }
  else { const e = await executeBrowserCase(f.p, f.deps); if (n === 2) { assert.ok(f.state.renewed); assert.ok(!(await fs.readFile(path.join(f.p.out_dir, 'browser/network.har'), 'utf8') + JSON.stringify(e)).includes(secrets[4])); } if (n === 6) assert.deepEqual(f.state.actions.filter(a => a[0] === 'pane-open').map(a => a[1]), ['1-clean.py', '1-clean.csv', '1-audit.json']); if ([3, 4].includes(n)) { assert.equal(e.sse_events, n === 4 ? 11 : 10); assert.equal(e.sse_span_seconds, n === 4 ? 901 : 900); assert.equal(e.sse_disconnects, 0); assert.equal(e.proxy_errors, 0); } }
});
for (const id of ['E3', 'E4']) for (const lostPart of ['assistant', 'steps', 'files']) test(`review 8 ${id} missing ${lostPart}`, async t => { const f = await fixture(t, id, { lostPart }); await assert.rejects(executeBrowserCase(f.p, f.deps)); });
test('review 4 mid-stream disconnect and review 5 failed upload stay red', async t => { const f = await fixture(t, 'E2', { xhr: true, midDisconnect: true }); await assert.rejects(executeBrowserCase(f.p, f.deps)); const e = JSON.parse(await fs.readFile(path.join(f.p.out_dir, 'browser/failure.json'))); assert.equal(e.sse_disconnects, 1); assert.equal(e.proxy_errors, 1); const q = await fixture(t, 'E6', { delayedUpload: true, uploadFailed: true }); await assert.rejects(executeBrowserCase(q.p, q.deps)); });

for (const id of ['E3', 'E4']) {
  for (const processView of ['timeline', 'chain']) test(`r2.1 ${id} reveals ${processView} before comparing history`, async t => {
    const f = await fixture(t, id, { previewOpen: true, processView });
    assert.ok((await executeBrowserCase(f.p, f.deps)).history_intact);
    assert.ok(f.state.actions.indexOf('preview-closed') < f.state.actions.findIndex(a => a[0] === 'snapshot-selector'));
    if (processView === 'chain') assert.ok(f.state.actions.includes('chain-expanded'));
  });
  for (const options of [{ emptyBefore: true }, { blankSteps: true }, { lostPart: 'steps' }, { lostPart: 'partialSteps' }]) test(`r2.1 ${id} rejects empty steps ${JSON.stringify(options)}`, async t => {
    const f = await fixture(t, id, { ...options, processView: 'chain', historyClock: true });
    await assert.rejects(executeBrowserCase(f.p, f.deps));
  });
  test(`r2.3 ${id} waits for asynchronously restored steps`, async t => {
    const f = await fixture(t, id, { stepsDelay: 2, historyClock: true });
    assert.ok((await executeBrowserCase(f.p, f.deps)).history_intact);
    assert.ok(f.state.historyPolls >= 3); assert.ok(f.state.clock >= 1000);
  });
  test(`r2.3 ${id} fails when steps never recover before deadline`, async t => {
    const f = await fixture(t, id, { stepsDelay: Infinity, historyClock: true });
    await assert.rejects(executeBrowserCase(f.p, f.deps)); assert.ok(f.state.historyPolls > 2);
  });
}
test('r2.2 E6 inline preview and Blob download still check independent content API', async t => {
  const f = await fixture(t, 'E6', { inline: true }), e = await executeBrowserCase(f.p, f.deps);
  assert.ok(e.preview_ok && e.download_ok);
  assert.equal(f.state.actions.filter(a => a[0] === 'ui-download').length, 3);
  assert.equal(f.state.actions.filter(a => a[0] === 'ui-response' && a[1].includes('/content')).length, 0);
  for (const title of ['clean.py', 'clean.csv', 'audit.json']) {
    for (const query of ['preview=1', 'download=true']) assert.ok(f.state.actions.includes(`/api/pico/v1/artifacts/1-${title}/content?${query}`));
    assert.equal(await fs.readFile(path.join(f.p.out_dir, 'artifacts', title), 'utf8'), `1-${title}`);
  }
});
for (const options of [{ emptyInline: true }, { noDownload: true }, { emptyContent: true }]) test(`r2.2 inline rejects ${JSON.stringify(options)}`, async t => {
  const f = await fixture(t, 'E6', { inline: true, ...options }); if (options.noDownload) f.p.timeout_s = 2; await assert.rejects(executeBrowserCase(f.p, f.deps));
});
for (const options of [{ uiContentError: true }, { uiEmptyContent: true }]) test(`r2.2 HTTP text preview rejects ${JSON.stringify(options)}`, async t => {
  const f = await fixture(t, 'E6', options); await assert.rejects(executeBrowserCase(f.p, f.deps));
});

for (const id of ['E1', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8']) test(`r3.1 ${id} rejects recovered stream/proxy failures and retains evidence`, async t => {
  for (const options of [{ xhr: true, midDisconnect: true }, { preheaderFailure: true }, { proxyStatus: 502 }]) {
    const f = await fixture(t, id, options); await assert.rejects(executeBrowserCase(f.p, f.deps));
    const failure = JSON.parse(await fs.readFile(path.join(f.p.out_dir, 'browser/failure.json')));
    assert.equal(failure.status, 'failed'); assert.ok(failure.proxy_errors > 0);
    assert.ok((await fs.stat(path.join(f.p.out_dir, 'browser/network.har'))).size);
    assert.ok((await fs.stat(path.join(f.p.out_dir, 'browser', `${id}-failed.png`))).size);
  }
});
test('r3.2 E3 reconnects the task conversation while the frontend still shows c/new', async t => {
  const f = await fixture(t, 'E3', { urlFromTasks: true });
  assert.ok((await executeBrowserCase(f.p, f.deps)).history_intact); assert.ok(f.state.actions.includes('reconnect'));
});
for (const options of [{ processView: 'both', growingTimeline: true }, { processView: 'chain', chainTransition: true }]) test(`r3.3 E3 accepts appended timeline and running/completed chain ${JSON.stringify(options)}`, async t => {
  const f = await fixture(t, 'E3', { ...options, historyClock: true }); assert.ok((await executeBrowserCase(f.p, f.deps)).history_intact);
});
for (const [id, options, stage, reason] of [['E6', { uploadFailed: true }, 'upload', 'upload failed'], ['E1', { previewMissing: true }, 'preview', 'preview missing'], ['E4', { lostPart: 'steps' }, 'history', 'recovered history incomplete']]) test(`r3.4 ${stage} failure retains redacted cause and scene`, async t => {
  const f = await fixture(t, id, options); await assert.rejects(executeBrowserCase(f.p, f.deps));
  const raw = await fs.readFile(path.join(f.p.out_dir, 'browser/failure.json'), 'utf8'), failure = JSON.parse(raw);
  assert.equal(failure.stage, stage); assert.match(failure.message, new RegExp(reason));
  assert.ok((await fs.stat(path.join(f.p.out_dir, 'browser', `${id}-failed.png`))).size);
  assert.ok((await fs.stat(path.join(f.p.out_dir, 'browser/network.har'))).size);
  for (const s of secrets) assert.ok(!(raw + await fs.readFile(path.join(f.p.out_dir, 'browser/network.har'), 'utf8')).includes(s));
  assert.ok(!(await fs.readdir(path.join(f.p.out_dir, 'browser'))).some(n => n.startsWith('raw-')));
});
test('r3.4 unavailable screenshot records its redacted error without hiding preview failure', async t => {
  const f = await fixture(t, 'E1', { previewMissing: true, screenshotFail: true }); await assert.rejects(executeBrowserCase(f.p, f.deps));
  const raw = await fs.readFile(path.join(f.p.out_dir, 'browser/failure.json'), 'utf8'), failure = JSON.parse(raw); assert.match(failure.message, /preview missing/); assert.match(failure.screenshot_error, /capture failed/); for (const s of secrets) assert.ok(!raw.includes(s));
});

const historyEvent = (id, type, line, tool = 'write') => ({ id, type, payload: { tool, step_line: line } });
const doneLines = Array.from({ length: 7 }, (_, i) => `▸ 已完成步骤${i + 1}`), draft = '▸ 正在写文件（已写 12 KB）';
const oldEvents = [...doneLines.map((line, i) => historyEvent(`done-${i}`, 'tool.call', line.slice(2))), historyEvent('draft', 'tool.drafting', draft.slice(2))];
for (const thought of [false, true]) for (const variant of ['progress', 'call', 'rolling', 'rolling-progress', 'rolling-all', 'completed-full', 'no-event', 'wrong-tool', 'wrong-line', 'lost-top', 'changed-done', 'reordered', 'lost-id', 'lost-seq', 'lost-index', 'changed-event', 'empty', 'finished-loss', 'other-message', ...(thought ? ['changed-thought', 'lost-thought', 'growing-thought'] : [])]) test(`r4.1 E3 stable history ${variant}${thought ? " with thought" : ""}`, async t => {
  const next = variant === 'call' ? '正在写 summary.xlsx' : '正在写文件（已写 24 KB）';
  const h = { before: [...doneLines, draft], after: [...doneLines, `▸ ${next}`], eventsBefore: oldEvents, eventsAfter: [...oldEvents, historyEvent('advance', variant === 'call' ? 'tool.call' : 'tool.drafting', next)], runningBefore: true, runningAfter: true };
  if (variant.startsWith('rolling')) { h.after = [...(variant === 'rolling' ? h.before : h.after).slice(1), '▸ 已生成报告']; h.eventsAfter = [...(variant === 'rolling' ? oldEvents : h.eventsAfter), historyEvent('new', 'tool.call', '已生成报告', 'report')]; }
  if (variant === 'rolling-all') { h.after = Array.from({ length: 8 }, (_, i) => `▸ 新增步骤${i}`); h.eventsAfter = [...oldEvents, historyEvent('finish-call', 'tool.call', draft.slice(2)), historyEvent('finish-result', 'tool.result', ''), ...h.after.map((line, i) => historyEvent(`new-${i}`, 'tool.call', line.slice(2)))]; }
  if (variant === 'completed-full') { h.runningAfter = false; h.after.unshift('▸ 更早步骤'); }
  if (variant === 'no-event') h.eventsAfter = oldEvents;
  if (variant === 'wrong-tool') h.eventsAfter.at(-1).payload.tool = 'read';
  if (variant === 'wrong-line') h.after[7] = '▸ 无故改写';
  if (variant === 'lost-top') { h.after = h.before.slice(1).concat('▸ 无故新增'); h.eventsAfter = oldEvents; }
  if (variant === 'changed-done') h.after[2] = '▸ 无故改写';
  if (variant === 'reordered') [h.after[1], h.after[2]] = [h.after[2], h.after[1]];
  if (variant.startsWith('lost-') && variant !== 'lost-top') { const key = variant.slice(5); h.eventsBefore = oldEvents.map((e, seq) => key === 'id' ? e : { ...e, id: undefined, ...(key === 'seq' ? { seq } : {}) }); h.eventsAfter = h.eventsBefore.slice(1); h.after = h.before; }
  if (variant === 'changed-event') h.eventsAfter = h.eventsAfter.map((e, i) => i === 0 ? { ...e, payload: { tool: 'read', step_line: '篡改事件' } } : e);
  if (variant === 'empty') h.after = [];
  if (variant === 'finished-loss') { h.runningBefore = h.runningAfter = false; h.after = h.before.slice(1); h.eventsAfter = oldEvents; }
  if (thought) for (const key of ['before', 'after']) h[key] = [...(h[key === 'before' ? 'runningBefore' : 'runningAfter'] ? h[key].slice(-7) : h[key]), '我正在核对材料。\n然后整理分析结果。'];
  if (variant.endsWith('thought')) h.after[h.after.length - 1] = variant === 'lost-thought' ? '' : variant === 'changed-thought' ? '无故篡改思考' : '我正在核对材料。\n然后整理分析结果。\n还会核对来源。';
  const f = await fixture(t, 'E3', { historyCase: h, historyClock: true, processView: 'chain', historyOtherMessage: variant === 'other-message' });
  if (['progress', 'call', 'rolling', 'rolling-progress', 'rolling-all', 'completed-full', 'growing-thought'].includes(variant)) assert.ok((await executeBrowserCase(f.p, f.deps)).history_intact);
  else await assert.rejects(executeBrowserCase(f.p, f.deps), /recovered history incomplete/);
});

test('1679 explicit deep mode selection across turns, reopened context and fail-closed errors', async t => {
  const fresh = await fixture(t, 'E1'), eFresh = await executeBrowserCase(fresh.p, fresh.deps);
  assert.equal(eFresh.deep_mode_selected, true);
  assert.equal(fresh.state.actions.filter(a => a === 'deep-mode').length, 1);

  const already = await fixture(t, 'E1', { deepModeAlready: true }), eAlready = await executeBrowserCase(already.p, already.deps);
  assert.equal(eAlready.deep_mode_selected, true);
  assert.equal(already.state.actions.filter(a => a === 'deep-mode').length, 0);

  const e4 = await fixture(t, 'E4'), r4 = await executeBrowserCase(e4.p, e4.deps);
  assert.equal(r4.deep_mode_selected, true);
  assert.equal(e4.state.contexts.length, 2);
  assert.ok(e4.state.contexts.every(c => c.deepMode));
  assert.equal(e4.state.actions.filter(a => a === 'deep-mode').length, 2);

  for (const id of ['E5', 'E7']) {
    const multi = await fixture(t, id), eMulti = await executeBrowserCase(multi.p, multi.deps);
    assert.equal(eMulti.deep_mode_selected, true);
    assert.equal(multi.state.actions.filter(a => a === 'deep-mode').length, 1);
    const reselect = await fixture(t, id, { resetDeepEachTurn: true }), eReselect = await executeBrowserCase(reselect.p, reselect.deps);
    assert.equal(eReselect.deep_mode_selected, true);
    assert.equal(reselect.state.actions.filter(a => a === 'deep-mode').length, id === 'E5' ? 2 : 4);
  }

  for (const options of [{ deepModeStuck: true }, { deepModeMissing: true }]) {
    const blocked = await fixture(t, 'E1', options);
    await assert.rejects(executeBrowserCase(blocked.p, blocked.deps), error => !secrets.some(s => error.message.includes(s)));
    assert.equal(blocked.state.turn, 0);
    const failure = JSON.parse(await fs.readFile(path.join(blocked.p.out_dir, 'browser/failure.json'), 'utf8'));
    assert.equal(failure.stage, 'mode');
    assert.equal(failure.deep_mode_selected, false);
  }
});

for (const encoding of ['br', 'gzip']) {
  test(`1679 compressed ${encoding} 0B body passes when preview DOM and downloaded file are non-empty`, async t => {
    for (const [id, extra] of [
      ['E1', { uiPreviewKind: 'iframe', uiDownloadAsync: false }],
      ['E1', { uiPreviewKind: 'iframe', uiDownloadAsync: true }],
      ['E6', { uiPreviewKind: 'inline', uiDownloadAsync: false }],
      ['E1', { uiPreviewKind: 'img', uiDownloadAsync: false }],
      ['E1', { uiPreviewKind: 'embed', uiDownloadAsync: true }],
      ['E7', { uiPreviewKind: 'iframe', uiDownloadAsync: true }],
    ]) {
      const f = await fixture(t, id, { uiEncoding: encoding, uiEmptyContent: true, uiDownloadFileBytes: 16, ...extra });
      const e = await executeBrowserCase(f.p, f.deps);
      assert.ok(e.preview_ok && e.download_ok);
      assert.ok(f.state.actions.some(a => Array.isArray(a) && a[0] === 'ui-download-file' && a[2] === 16));
    }
  });

  for (const [label, id, extra, expected] of [
    ['empty iframe srcdoc', 'E1', { uiPreviewKind: 'iframe', uiPreviewEmpty: true, uiDownloadFileBytes: 16 }, /UI preview content missing/],
    ['empty inline text', 'E6', { uiPreviewKind: 'inline', uiPreviewEmpty: true, uiDownloadFileBytes: 16 }, /UI preview content missing/],
    ['empty blob img', 'E1', { uiPreviewKind: 'img', uiPreviewEmpty: true, uiDownloadFileBytes: 16 }, /UI preview content missing/],
    ['failed blob embed', 'E1', { uiPreviewKind: 'embed', uiMediaError: true, uiDownloadFileBytes: 16 }, /UI preview content missing/],
    ['no-preview fallback', 'E1', { uiPreviewKind: 'fallback', uiDownloadFileBytes: 16 }, /UI preview content missing/],
    ['http error status', 'E1', { uiContentError: true, uiDownloadFileBytes: 16 }, /UI preview content missing/],
    ['zero-byte download file', 'E1', { uiPreviewKind: 'iframe', uiDownloadFileBytes: 0 }, /UI download missing/],
    ['zero-byte async download', 'E1', { uiPreviewKind: 'iframe', uiDownloadFileBytes: 0, uiDownloadAsync: true }, /UI download missing/],
    ['missing download path', 'E1', { uiPreviewKind: 'iframe', uiDownloadFileBytes: 16, uiDownloadNoPath: true }, /UI download missing/],
    ['download-first 0B file', 'E1', { uiPreviewKind: 'iframe', uiDownloadEventOnly: true, uiDownloadFileBytes: 0 }, /UI download missing/],
    ['download-first missing path', 'E1', { uiPreviewKind: 'iframe', uiDownloadEventOnly: true, uiDownloadFileBytes: 16, uiDownloadNoPath: true }, /UI download missing/],
  ]) {
    test(`1679 compressed ${encoding} rejects ${label}`, async t => {
      const f = await fixture(t, id, { uiEncoding: encoding, uiEmptyContent: true, ...extra });
      await assert.rejects(executeBrowserCase(f.p, f.deps), expected);
    });
  }
}

test('1679 download-first non-empty file passes while inline 0B download rejects', async t => {
  const ok = await fixture(t, 'E1', { uiEncoding: 'br', uiEmptyContent: true, uiPreviewKind: 'iframe', uiDownloadEventOnly: true, uiDownloadFileBytes: 16 });
  assert.ok((await executeBrowserCase(ok.p, ok.deps)).download_ok);
  const badInline = await fixture(t, 'E6', { inline: true, uiDownloadFileBytes: 0 });
  await assert.rejects(executeBrowserCase(badInline.p, badInline.deps), /UI download missing/);
});

for (const encoding of [undefined, 'identity']) {
  test(`1679 uncompressed (${encoding ?? 'none'}) 0B preview or download rejects immediately`, async t => {
    const previewEmpty = await fixture(t, 'E1', { uiEncoding: encoding, uiEmptyContent: true, uiPreviewKind: 'iframe', uiDownloadFileBytes: 16 });
    await assert.rejects(executeBrowserCase(previewEmpty.p, previewEmpty.deps), /UI preview content missing/);
    const downloadEmpty = await fixture(t, 'E1', { uiEncoding: encoding, uiEmptyDownloadOnly: true, uiPreviewKind: 'iframe', uiDownloadFileBytes: 16 });
    await assert.rejects(executeBrowserCase(downloadEmpty.p, downloadEmpty.deps), /UI download missing/);
  });
}
