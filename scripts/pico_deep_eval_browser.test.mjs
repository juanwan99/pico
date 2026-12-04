import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { executeBrowserCase } from './pico_deep_eval_browser.mjs';
import { DRILL_SCHOOL_ID, formatCheckpoint, parseHostReply } from './pico_deep_eval_browser_lib.mjs';
const cases = JSON.parse(await fs.readFile(new URL('../testdata/deep-eval/cases.json', import.meta.url))).cases;
const secrets = ['synthetic-password', 'synthetic-edu-token', 'synthetic-ticket', 'synthetic-pico-token'];
process.env.EDU_ACCEPT_PASSWORD = secrets[0];
async function fixture(t, id = 'E1', options = {}) {
  await fs.mkdir(path.join(process.cwd(), '.gpt-out'), { recursive: true });
  const out_dir = await fs.mkdtemp(path.join(process.cwd(), '.gpt-out/browser-test-'));
  t.after(() => fs.rm(out_dir, { recursive: true, force: true }));
  const cid = options.cid ?? 'cid';
  const p = { school_id: DRILL_SCHOOL_ID, login_name: 'drill.synthetic', edu_base: 'https://edu.example',
    pico_ui_base: 'https://pico.example', case_id: id, out_dir, timeout_s: 5,
    turns: cases.find(c => c.id === id).turns };
  const state = { actions: [], messages: [], contexts: [], turn: 0, polls: 0, stopped: false, authorized: false };
  const names = cases.find(c => c.id === id).required_artifacts.filter(n => n !== 'reconciliation.csv');
  const artifacts = () => Array.from({ length: state.turn }, (_, i) => names.map(title =>
    ({ id: `${i + 1}-${title}`, title, run_id: `r${i + 1}` }))).flat().filter(a =>
      !(options.missingVersion && a.run_id === 'r2') && !(options.lostOldVersion && state.turn === 4 && a.run_id === 'r1') && !(id === 'E3' && state.polls < 2));
  const response = body => new Response(typeof body === 'string' ? body : JSON.stringify(body));
  const emit = (ctx, name, data) => ctx.handlers[`Network.${name}`]?.(data);
  function locator(selector, ctx) {
    return { first() { return this; }, filter({ hasText }) { return locator(`${selector}:${hasText}`, ctx); },
      locator(s) { return locator(`${selector}/${s}`, ctx); }, async count() { return 1; },
      async isVisible() { return selector.includes('artifact-action-error') ? !!options.previewError : selector.includes('stop-') ? !state.stopped : true; },
      async getAttribute() { return ctx.expanded ? 'true' : 'false'; },
      async waitFor() { if (options.previewMissing && selector.includes('preview')) throw Error(secrets[3]); },
      async setInputFiles(files) { state.actions.push(['upload', files]); }, async fill(value) { ctx.input = value; },
      async press() { await this.click(); }, async click() {
        if (selector.includes('toggle')) ctx.expanded = true;
        if (selector.includes('stop-')) { state.stopped = true; state.actions.push('stop'); emit(ctx, 'loadingFailed', { requestId: 's', canceled: true }); }
        if (selector === 'send') {
          if (id === 'E5' && state.turn) assert.ok(state.authorized, 'resume before host approval');
          state.turn++; state.polls = 0; ctx.url = `${p.pico_ui_base}/c/${cid}`; state.actions.push(['send', ctx.input]);
          emit(ctx, 'requestWillBeSent', { requestId: 's', request: { url: `${p.pico_ui_base}/api/events` } });
          if (options.preheaderFailure) emit(ctx, 'loadingFailed', { requestId: 's', canceled: false });
          emit(ctx, 'responseReceived', { requestId: 's', response: { url: `${p.pico_ui_base}/api/events`, status: 200, mimeType: 'text/event-stream' } });
          for (let i = 0; i < 10; i++) emit(ctx, 'eventSourceMessageReceived', { requestId: 's', timestamp: 100 + i * 100 });
        }
        if (selector.includes('main-delivery-open') || selector.includes('main-delivery-download')) state.actions.push(selector);
      } };
  }
  const deps = { sleep: async () => {}, checkpoint: async message => {
    state.messages.push(JSON.parse(formatCheckpoint(message)));
    if (message.type === 'stopped') { assert.ok(state.stopped); assert.equal(state.status, 'stopped'); await new Promise(resolve => setImmediate(resolve)); state.authorized = !options.reject; }
    return parseHostReply(JSON.stringify({ continue: !(options.reject && message.type === 'stopped') }));
  }, fetchImpl: async (raw, init) => {
    const url = new URL(raw); state.actions.push(url.pathname + url.search);
    if (url.pathname.endsWith('/auth/login')) { assert.equal(JSON.parse(init.body).password, secrets[0]); assert.equal(JSON.parse(init.body).login_name, p.login_name); return response(options.ssoFail ? {} : { access_token: secrets[1] }); }
    if (url.pathname.endsWith('/web-ticket')) { assert.equal(init.headers.authorization, `Bearer ${secrets[1]}`); return response({ ticket: secrets[2] }); }
    assert.equal(init.headers.authorization, `Bearer ${secrets[3]}`);
    if (url.pathname.endsWith('/tasks')) return response({ tasks: state.turn && !options.emptyTasks ? [{ conversation_id: cid, latest_run: { id: `r${state.turn}`, status: 'running' } }] : [] });
    if (url.pathname.endsWith('/events')) return response({ events: [
      { type: 'agent.step', created_at: new Date(0).toISOString(), payload: { phase: 'model' } },
      { type: 'agent.settled', created_at: new Date(900000).toISOString() },
      { type: 'run.timing', created_at: new Date(900000).toISOString(), payload: { ms: { done: 900000 }, rounds_ms: [[0, 900000]] } },
      { type: 'run.look_check' }, { type: 'compaction.end' }, { type: 'sandbox.session', payload: { url: 'https://public.example/policy?token=synthetic-pico-token' } },
    ] });
    if (url.pathname.includes('/runs/')) {
      state.polls++; const status = id === 'E5' && state.turn === 1 ? (state.stopped ? 'stopped' : 'running') : state.polls < 3 ? 'running' : options.failedRun ? 'failed' : 'succeeded';
      state.status = status;
      if (status === 'succeeded') { emit(state.contexts.at(-1), 'loadingFinished', { requestId: 's' }); emit(state.contexts.at(-1), 'eventSourceMessageReceived', { requestId: 's', timestamp: 9999 }); }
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
    const ctx = { handlers: {}, closed: false, url: `${p.pico_ui_base}/c/new`, expanded: false };
    state.contexts.push(ctx); state.actions.push('context-open');
    const page = { locator: s => locator(s, ctx), getByRole: () => locator('send', ctx),
      getByText: prompt => ({ first() { return this; }, async waitFor() { assert.ok(!options.lostHistory && state.actions.some(a => Array.isArray(a) && a[0] === 'send' && a[1] === prompt)); } }),
      async waitForTimeout() {}, url: () => options.urlFromTasks ? `${p.pico_ui_base}/c/new` : ctx.url, async goto(url) { if (url.includes('edu-sso')) assert.equal(new URL(url).searchParams.get('ticket'), secrets[2]); ctx.url = url.includes('edu-sso') ? `${p.pico_ui_base}/c/new` : url; },
      async reload() { state.actions.push('reload'); assert.ok(state.polls >= 2 && state.polls < 3); emit(ctx, 'loadingFailed', { requestId: 's', canceled: true }); },
      async waitForResponse(predicate) { const r = { url: () => `${p.pico_ui_base}/api/auth/refresh`, request: () => ({ method: () => 'POST' }), ok: () => true, json: async () => ({ token: secrets[3] }) }; assert.ok(predicate(r)); return r; },
      async screenshot({ path: file }) { await fs.writeFile(file, options.emptyScreenshot ? '' : 'synthetic PNG'); } };
    return Object.assign(ctx, { setDefaultTimeout() {}, async newPage() { return page; },
      async newCDPSession() { return { on: (name, fn) => { ctx.handlers[name] = fn; }, async send(name) { assert.equal(name, 'Network.enable'); } }; },
      async close() { ctx.closed = true; state.actions.push('context-close'); await fs.writeFile(config.recordHar.path, JSON.stringify({ log: { pages: [{ id: `page-${state.contexts.indexOf(ctx) + 1}` }], entries: [{ request: { url: `${p.pico_ui_base}/api/sso?ticket=${secrets[2]}`, headers: [{ name: 'Authorization', value: secrets[3] }] }, comment: secrets.join(' ') }] } })); if (options.closeFailure) throw Error(secrets[3]); } });
  } }) };
  return { p, deps, state };
}
for (const id of ['E1', 'E6', 'E8']) test(`${id} attachment, SSO, preview/download, redacted evidence`, async t => {
  const { p, deps, state } = await fixture(t, id), e = await executeBrowserCase(p, deps);
  assert.ok(e.sso_ok && e.preview_ok && e.download_ok); assert.equal(e.look_checks, 1); assert.equal(e.active_work_seconds, 900); assert.equal(e.compactions, 1); assert.equal(e.compaction_failed, 0); assert.deepEqual(e.visited_urls, ['https://public.example/policy']); assert.equal(e.login_attempted, false);
  assert.deepEqual(state.messages.map(m => m.type), ['session', 'run']); assert.equal(e.status, 'succeeded');
  assert.deepEqual(state.actions.filter(a => a[0] === 'upload').flatMap(a => a[1]), p.turns.flatMap(r => r.attachments ?? []));
  for (const name of cases.find(c => c.id === id).required_artifacts.filter(n => n !== 'reconciliation.csv')) {
    assert.ok((await fs.stat(path.join(p.out_dir, 'artifacts', name))).size);
    for (const action of ['open', 'download']) assert.ok(state.actions.some(a => typeof a === 'string' && a.includes(`p[title="${name}"]`) && a.endsWith(`[data-testid="main-delivery-${action}"]`)));
  }
  const files = await fs.readdir(path.join(p.out_dir, 'browser')), har = await fs.readFile(path.join(p.out_dir, 'browser/network.har'), 'utf8');
  assert.deepEqual(files.sort(), [`${id}-final.png`, 'network.har']); assert.ok((await fs.stat(path.join(p.out_dir, 'browser', `${id}-final.png`))).size); for (const s of secrets) assert.ok(!(har + JSON.stringify(e)).includes(s));
});
test('fail closed: payload, password, empty content, preview error, deadline', async t => {
  const f = await fixture(t); for (const change of [{ school_id: 'other' }, { login_name: 'teacher' }, { turns: [{ prompt: 'x', attachments: ['truth.json'] }] }, { turns: [] }]) await assert.rejects(executeBrowserCase({ ...f.p, ...change }, f.deps));
  delete process.env.EDU_ACCEPT_PASSWORD; try { await assert.rejects(executeBrowserCase(f.p, f.deps)); } finally { process.env.EDU_ACCEPT_PASSWORD = secrets[0]; }
  for (const options of [{ emptyContent: true }, { previewError: true }, { previewMissing: true }, { ssoFail: true }, { emptyScreenshot: true }, { failedRun: true }]) { const q = await fixture(t, 'E1', options); await assert.rejects(executeBrowserCase(q.p, q.deps), error => !secrets.some(s => error.message.includes(s))); }
  await assert.rejects(executeBrowserCase({ ...f.p, timeout_s: .02 }, { ...f.deps, launchBrowser: () => new Promise(() => {}) }));
});
test('E2 CDP seconds, finished SSE and pre-header transport failure', async t => {
  for (const preheaderFailure of [false, true]) { const f = await fixture(t, 'E2', { preheaderFailure }), e = await executeBrowserCase(f.p, f.deps); assert.equal(e.sse_events, 10); assert.equal(e.sse_span_seconds, 900); assert.equal(e.sse_disconnects, 0); assert.equal(e.proxy_errors, Number(preheaderFailure)); }
});
for (const id of ['E3', 'E4']) test(`${id} recovers history and artifacts`, async t => {
  const f = await fixture(t, id), e = await executeBrowserCase(f.p, f.deps); assert.ok(e.history_intact); assert.equal(e.sse_disconnects, 0); assert.equal(e.proxy_errors, 0);
  if (id === 'E3') { assert.ok(e.refreshed_mid_run && e.same_session_reconnected); assert.ok(f.state.actions.includes('reload')); }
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
  const f = await fixture(t, 'E7'), e = await executeBrowserCase(f.p, f.deps); assert.deepEqual(e.versions_verified, ['v1', 'v2', 'v3', 'v4']); assert.equal(e.completed_turns, 4);
  for (const dir of ['', ...e.versions_verified.map(v => `versions/${v}/`)]) for (const ext of ['docx', 'xlsx']) assert.equal(await fs.readFile(path.join(f.p.out_dir, 'artifacts', dir, `plan.${ext}`), 'utf8'), `${dir ? dir.match(/v(\d)/)[1] : 4}-plan.${ext}`);
  for (const options of [{ missingVersion: true }, { lostOldVersion: true }]) { const q = await fixture(t, 'E7', options); await assert.rejects(executeBrowserCase(q.p, q.deps)); }
});
test('real CLI stdin/stdout success, invalid payload, no password, host refusal and timeout', { timeout: 20000 }, async t => {
  const f = await fixture(t), preload = `import fs from 'node:fs/promises';import assert from 'node:assert/strict';import path from 'node:path';import Module from 'node:module';const cases=${JSON.stringify(cases)},secrets=${JSON.stringify(secrets)},DRILL_SCHOOL_ID=${JSON.stringify(DRILL_SCHOOL_ID)};const f=await (${fixture.toString()})({after(){}},'E1');globalThis.fetch=f.deps.fetchImpl;const original=Module._load;Module._load=function(id,...args){return id.endsWith('playwright')?{chromium:{launch:f.deps.launchBrowser}}:original.call(this,id,...args)};`;
  for (const mode of ['ok', 'invalid', 'password', 'reject', 'timeout']) {
    const child = spawn(process.execPath, ['--import', `data:text/javascript,${encodeURIComponent(preload)}`, 'scripts/pico_deep_eval_browser.mjs'], { env: { ...process.env, EDU_ACCEPT_PASSWORD: mode === 'password' ? '' : secrets[0] } });
    t.after(() => child.kill('SIGKILL')); const messages = []; let stderr = ''; child.stderr.on('data', b => { stderr += b; });
    const exited = new Promise(resolve => child.on('close', resolve)); const lines = createInterface({ input: child.stdout });
    lines.on('line', line => { const m = JSON.parse(line); messages.push(m); if (m.type !== 'result' && mode !== 'timeout') child.stdin.write(JSON.stringify({ continue: mode !== 'reject' }) + '\n'); });
    child.stdin.write(JSON.stringify(mode === 'invalid' ? {} : { ...f.p, timeout_s: mode === 'timeout' ? 2 : 5 }) + '\n');
    assert.equal(await exited, mode === 'ok' ? 0 : 1); assert.equal(messages.some(m => m.type === 'result'), mode === 'ok');
    if (mode === 'ok') assert.deepEqual(messages.map(m => m.type), ['session', 'run', 'result']);
    if (['reject', 'timeout'].includes(mode)) assert.deepEqual(messages.map(m => m.type), ['session']);
    for (const s of secrets) assert.ok(!(stderr + JSON.stringify(messages)).includes(s));
  }
});

test('independent teachers and empty task/history states never fabricate success', async t => {
  const a = await fixture(t, 'E1', { cid: 'conversation-a' }), b = await fixture(t, 'E6', { cid: 'conversation-b', urlFromTasks: true });
  a.p.login_name = 'drill.synthetic.a'; b.p.login_name = 'drill.synthetic.b';
  const receipts = await Promise.all([executeBrowserCase(a.p, a.deps), executeBrowserCase(b.p, b.deps)]);
  assert.deepEqual(receipts.map(e => e.conversation_id), ['conversation-a', 'conversation-b']);
  for (const [id, options] of [['E1', { emptyTasks: true }], ['E4', { lostHistory: true }]]) {
    const f = await fixture(t, id, options); if (options.emptyTasks) f.p.timeout_s = .05;
    await assert.rejects(executeBrowserCase(f.p, f.deps));
  }
});

test('context close failure remains red and still removes raw credentials', async t => {
  const f = await fixture(t, 'E1', { closeFailure: true }); await assert.rejects(executeBrowserCase(f.p, f.deps));
  const files = await fs.readdir(path.join(f.p.out_dir, 'browser')); assert.ok(!files.some(n => n.startsWith('raw-')));
  const har = await fs.readFile(path.join(f.p.out_dir, 'browser/network.har'), 'utf8');
  for (const secret of secrets) assert.ok(!har.includes(secret)); assert.ok(f.state.actions.includes('browser-close'));
});
