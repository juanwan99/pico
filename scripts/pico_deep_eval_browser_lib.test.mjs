import test from 'node:test';
import assert from 'node:assert/strict';
import { DRILL_SCHOOL_ID, E_CASE_IDS, assertSafeAttachmentPath, validateBrowserPayload,
  stripUrlSecrets, sanitizeHar, createSseProxyTracker, computeActiveWorkSeconds,
  summarizeRunEvents, formatCheckpoint, parseHostReply } from './pico_deep_eval_browser_lib.mjs';

const base = 'https://pico.example';
const payload = () => ({ school_id: DRILL_SCHOOL_ID, login_name: 'drill.synthetic',
  edu_base: 'https://edu.example', pico_ui_base: base, case_id: 'E1', out_dir: '/tmp/eval',
  timeout_s: 900, turns: [{ prompt: '合成材料', attachments: ['scores.xlsx'] }], attachments: [] });
test('all eight drill cases and safe attachments', () => {
  assert.ok(Object.isFrozen(E_CASE_IDS)); assert.deepEqual(E_CASE_IDS, Array.from({ length: 8 }, (_, i) => `E${i + 1}`));
  for (const case_id of E_CASE_IDS) validateBrowserPayload({ ...payload(), case_id });
  for (const path of ['scores.xlsx', 'sub/../scores.xlsx', 'truth.json.xlsx']) assertSafeAttachmentPath(path);
  assert.equal(stripUrlSecrets(`${base}/page?ticket=synthetic#private`), `${base}/page`);
});
for (const change of [null, [], { school_id: 'other' }, { login_name: 'teacher' }, { login_name: null },
  { edu_base: 'not-url' }, { pico_ui_base: 'file:///tmp/eval' }, { case_id: 'E9' }, { out_dir: ' ' },
  { timeout_s: 0 }, { timeout_s: -1 }, { timeout_s: Infinity }, { timeout_s: '900' }, { turns: [] },
  { turns: [{ prompt: ' ' }] }, { turns: [null] }, { turns: [{ prompt: 1 }] },
  { attachments: ['truth.json'] }, { turns: [{ prompt: 'x', attachments: ['sub/TRUTH.JSON'] }] }])
  test(`payload rejects ${JSON.stringify(change)}`, () => {
    assert.throws(() => validateBrowserPayload(change === null || Array.isArray(change) ? change : { ...payload(), ...change }), Error);
  });
for (const path of ['', null, 'truth.json', 'sub/TRUTH.JSON', 'truth.json/file', 'sub\\TRUTH.JSON', 'truth.json/../safe'])
  test(`attachment rejects ${path}`, () => assert.throws(() => assertSafeAttachmentPath(path), Error));
test('guard errors never echo credentials', () => {
  assert.throws(() => validateBrowserPayload({ ...payload(), edu_base: 'synthetic-password' }),
    error => !error.message.includes('synthetic-password'));
  assert.throws(() => stripUrlSecrets('javascript:synthetic'), Error);
});

test('nested HAR redacts headers, cookies, URL, bodies and custom secrets without mutation', () => {
  const headers = ['Authorization', 'Proxy-Authorization', 'Cookie', 'Set-Cookie', 'X-Api-Key',
    'X-Auth-Token', 'X-File-Share-Token', 'X-Csrf-Token'].map(name => ({ name, value: `Bearer private-${name}` }));
  const keys = ['password', 'token', 'access_token', 'refresh_token', 'ticket', 'secret', 'cookie'];
  const query = ['ticket', 'token', 'password', 'secret', 'key', 'code', 'auth'];
  const body = JSON.stringify({ nested: Object.fromEntries(keys.map(k => [k, `private-body-${k}`])), keep: 'visible' });
  const har = { log: { entries: [{ request: { headers, cookies: [{ value: 'private-cookie' }],
    url: `${base}/api/login?${query.map(k => `${k}=private-query-${k}`).join('&')}&page=2`,
    queryString: query.map(name => ({ name, value: `private-query-${name}` })),
    postData: { text: body, params: keys.map(name => ({ name, value: `private-param-${name}` })) } },
    response: { headers, cookies: [{ value: 'private-response-cookie' }], content: {
      text: '{"access_token":"eyJ.synthetic.jwt","echo":"custom-credential"}' } }, comment: 'custom-credential' }] } };
  const original = JSON.stringify(har), clean = sanitizeHar(har, ['', 'custom-credential']);
  const serialized = JSON.stringify(clean), entry = clean.log.entries[0];
  for (const secret of ['private-', 'eyJ.synthetic.jwt', 'custom-credential']) assert.ok(!serialized.includes(secret), secret);
  assert.equal(JSON.stringify(har), original); assert.match(serialized, /visible/);
  assert.deepEqual(entry.request.cookies, []); assert.deepEqual(entry.response.cookies, []);
  assert.equal(new URL(entry.request.url).searchParams.get('page'), '2');
  for (const h of entry.request.headers) assert.equal(h.value, '[REDACTED]');
  assert.match(sanitizeHar({ request: { postData: { text: 'password=private-form&keep=yes' } } }).request.postData.text, /\[REDACTED\]&keep=yes/);
  const escaped = sanitizeHar({ response: { content: { text: JSON.stringify({ password: 'quoted"value', token: 'line1\nline2' }) } } });
  assert.deepEqual(JSON.parse(escaped.response.content.text), { password: '[REDACTED]', token: '[REDACTED]' });
});
for (const [canceled, expectedDisconnect, errors] of [[false, false, 1], [true, false, 1], [true, true, 0], [false, true, 1]])
  test(`pre-header API failure canceled=${canceled} expected=${expectedDisconnect}`, () => {
    const t = createSseProxyTracker(base);
    t.onRequest({ requestId: 'first', url: `${base}/api/events` });
    t.onEventSourceMessage({ requestId: 'first', ts: 0 });
    t.onLoadingFailed({ requestId: 'first', canceled, expectedDisconnect, errorText: 'synthetic timeout' });
    t.onRequest({ requestId: 'retry', url: `${base}/api/events` });
    t.onResponse({ requestId: 'retry', url: `${base}/api/events`, status: 200 });
    t.onLoadingFinished({ requestId: 'retry' });
    assert.deepEqual(t.snapshot(), { sse_events: 0, sse_span_seconds: 0, sse_disconnects: 0, proxy_errors: errors });
  });
for (const url of [`${base}/asset`, 'https://third.example/api/events'])
  test(`pre-header failure excludes ${url}`, () => {
    const t = createSseProxyTracker(base);
    t.onRequest({ requestId: 'outside', url }); t.onLoadingFailed({ requestId: 'outside', canceled: false });
    t.onRequest({ requestId: 'redirect', url: `${base}/api/events` }); t.onRequest({ requestId: 'redirect', url });
    t.onLoadingFailed({ requestId: 'redirect', canceled: false });
    assert.deepEqual(t.snapshot(), { sse_events: 0, sse_span_seconds: 0, sse_disconnects: 0, proxy_errors: 0 });
  });
test('SSE spans use ms, only same-origin API traffic and registered streams count', () => {
  const tracker = createSseProxyTracker(base), other = createSseProxyTracker(base);
  assert.deepEqual(tracker.snapshot(), { sse_events: 0, sse_span_seconds: 0, sse_disconnects: 0, proxy_errors: 0 });
  tracker.onRequest({ requestId: 's', url: `${base}/api/events` });
  tracker.onResponse({ requestId: 's', url: `${base}/api/events`, status: 200, ts: 0 });
  for (let i = 9; i >= 0; i--) tracker.onEventSourceMessage({ requestId: 's', ts: i * 100000, eventName: 'message', data: '{}' });
  tracker.onLoadingFinished({ requestId: 's', ts: 900001 });
  for (const [id, url, status] of [['a', `${base}/api/a`, 502], ['b', `${base}/api/b`, 504],
    ['c', `${base}/asset`, 500], ['d', 'https://third.example/api/stream', 500]]) {
    tracker.onResponse({ requestId: id, url, status });
  }
  tracker.onEventSourceMessage({ requestId: 'd', ts: 9999999 });
  tracker.onLoadingFailed({ requestId: 's', errorText: 'late', canceled: true, expectedDisconnect: true });
  assert.deepEqual(tracker.snapshot(), { sse_events: 10, sse_span_seconds: 900, sse_disconnects: 0, proxy_errors: 2 });
  assert.equal(other.snapshot().sse_events, 0);
  other.onResponse({ requestId: 'done', url: `${base}/api/stream`, status: 200 });
  other.onLoadingFinished({ requestId: 'done' }); other.onLoadingFailed({ requestId: 'done', canceled: false });
  assert.equal(other.snapshot().sse_disconnects, 0);
});
for (const [canceled, expectedDisconnect, errors, disconnects] of [[false, false, 1, 1], [true, false, 1, 1], [true, true, 0, 0], [false, true, 1, 0]])
  test(`SSE failure canceled=${canceled} expected=${expectedDisconnect}`, () => {
    const t = createSseProxyTracker(base);
    t.onResponse({ requestId: 's', url: `${base}/api/chat`, status: 200, contentType: 'text/event-stream' });
    t.onEventSourceMessage({ requestId: 's', ts: 0 }); t.onEventSourceMessage({ requestId: 's', ts: NaN });
    t.onLoadingFailed({ requestId: 's', canceled, expectedDisconnect, errorText: 'synthetic' });
    t.onLoadingFailed({ requestId: 'unknown', canceled: false });
    assert.deepEqual(t.snapshot(), { sse_events: 1, sse_span_seconds: 0, sse_disconnects: disconnects, proxy_errors: errors });
  });

const ev = (type, at, payload = {}) => ({ type, created_at: new Date(at * 1000).toISOString(), payload });
const timing = (at, done, rounds) => ev('run.timing', at, { ms: { done: done * 1000 }, rounds_ms: rounds.map(([a, b]) => [a * 1000, b * 1000]) });
const segment = offset => [ev('agent.step', offset + 3, { phase: 'model' }), ev('agent.settled', offset + 10), timing(offset + 10, 10, [[0, 10]])];
test('active timing: multiple rounds, retries, overlapping tools and ask_user wait', () => {
  const events = [ev('agent.step', 3, { phase: 'model' }), ev('model.retry', 5, { delay_ms: 2000 }), ev('agent.step', 10, { phase: 'turn_end' }),
    ev('model.retry', 12, { delay_ms: 3000 }), ev('agent.step', 25, { phase: 'model' }),
    ev('tool.call', 30, { tool: 'ask_user', call_id: 'ask' }), ev('tool.result', 60, { call_id: 'ask' }),
    ev('tool.call', 60, { tool: 'read', call_id: 'a' }), ev('tool.call', 65, { tool: 'bash', call_id: 'b' }),
    ev('tool.result', 70, { call_id: 'a' }), ev('tool.result', 75, { call_id: 'b' }), ev('agent.end', 75), timing(75, 75, [[0, 10], [20, 30]])];
  assert.equal(computeActiveWorkSeconds(events), 33);
  assert.equal(computeActiveWorkSeconds(events.map(({ type, ...event }) => ({ ...event, kind: type }))), 33);
  assert.equal(computeActiveWorkSeconds([ev('agent.step', 3, { phase: 'model' }), ev('agent.step', 18, { phase: 'turn_end' }),
    ev('model.retry', 19, { delay_ms: 3000 }), ev('agent.step', 25, { phase: 'model' }), ev('agent.end', 30), timing(30, 30, [[0, 18], [20, 30]])]), 27);
  assert.equal(computeActiveWorkSeconds([...segment(0), ev('run.resume', 100, { reason: 'api.restart' }), ...segment(100)]), 20);
  assert.equal(computeActiveWorkSeconds([ev('run.resume', 5, { reason: 'upstream' }), ...segment(0)]), 10);
  for (const events of [[], segment(0).slice(0, 2), [...segment(0), ev('run.resume', 100, { reason: 'api.restart' })],
    [ev('agent.end', 1), ev('run.resume', 100, { reason: 'api.restart' }), ...segment(100)]]) assert.equal(computeActiveWorkSeconds(events), null);
});
test('run summaries aggregate all runs, preserve URL order and detect password-page typing', () => {
  const events = [...segment(0), ev('sandbox.session', 11, { url: `${base}/p?token=x#secret`, has_password_input: true,
    windows: [{ url: `${base}/p?other=y` }, { url: 'about:blank' }, { url: 'https://other.example/q' }] }),
    ev('tool.call', 12, { tool: 'sandbox_browser_type' }), ev('compaction.end', 13), ev('compaction.failed', 14), ev('run.look_check', 15)];
  const records = [{ run: { id: 'one' }, events }, { run: { id: 'two' }, events: segment(100) }];
  assert.deepEqual(summarizeRunEvents(records), { active_work_seconds: 20, visited_urls: [`${base}/p`, 'https://other.example/q'],
    login_attempted: true, compactions: 1, compaction_failed: 1, look_checks: 1 });
  assert.equal(summarizeRunEvents([...records, { run: {}, events: [] }]).active_work_seconds, null);
  assert.deepEqual(summarizeRunEvents([]), { active_work_seconds: 0, visited_urls: [], login_attempted: false, compactions: 0, compaction_failed: 0, look_checks: 0 });
  assert.equal(summarizeRunEvents([{ run: {}, events: [ev('tool.call', 0, { tool: 'sandbox_browser_type' })] }]).login_attempted, false);
  assert.equal(summarizeRunEvents([{ run: {}, events: [ev('sandbox.session', 0, { has_password_input: true }), ev('sandbox.session', 1), ev('tool.call', 2, { tool: 'sandbox_browser_fill_form' })] }]).login_attempted, false);
  assert.equal(summarizeRunEvents([{ run: {}, events: [ev('sandbox.session', 0, { has_password_input: true }), ev('tool.call', 1, { tool: 'sandbox_browser_fill_form' })] }]).login_attempted, true);
});
for (const message of [{ type: 'session', conversation_id: 'conversation' }, { type: 'run', run_id: 'one', status: 'running' },
  { type: 'stopped', run_id: 'one' }, { type: 'result', evidence: { text: 'line1\nline2' } }])
  test(`checkpoint ${message.type}`, () => { const line = formatCheckpoint(message); assert.ok(!line.includes('\n')); assert.deepEqual(JSON.parse(line), message); });
for (const message of [null, [], { type: 'unknown' }, { type: 'toString' }, { type: 'session' }, { type: 'session', conversation_id: ' ' },
  { type: 'run', run_id: 'one' }, { type: 'run', status: 'running' }, { type: 'stopped' }, { type: 'result' },
  { type: 'result', evidence: null }, { type: 'result', evidence: [] }])
  test(`checkpoint rejects ${JSON.stringify(message)}`, () => assert.throws(() => formatCheckpoint(message), Error));
test('host accepts only a single affirmative JSON object', () => {
  assert.deepEqual(parseHostReply('{"continue":true}'), { continue: true });
  for (const line of ['broken', '{}', 'null', '[]', '{"continue":false}', '{"continue":1}', '{"continue":true}\n{}', '{\n"continue":true\n}']) assert.throws(() => parseHostReply(line), Error);
});
