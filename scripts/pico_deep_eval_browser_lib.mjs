// B2b-2: offline browser protocol/evidence adapters. CDP timestamps are milliseconds.
import { posix } from 'node:path';
export const DRILL_SCHOOL_ID = 'dd792255-de1c-4c6e-a750-5b15c7a213c1';
export const E_CASE_IDS = Object.freeze(['E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8']);
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const nonempty = value => typeof value === 'string' && value.trim().length > 0;
function httpUrl(raw) {
  if (typeof raw !== 'string' || !URL.canParse(raw)) throw new Error('invalid HTTP URL');
  const url = new URL(raw);
  if (!['http:', 'https:'].includes(url.protocol)) throw new Error('invalid HTTP URL');
  return url;
}
export function assertSafeAttachmentPath(filePath) {
  if (!nonempty(filePath)) throw new Error('invalid attachment path');
  const path = filePath.replaceAll('\\', '/');
  if (path.toLowerCase().split('/').includes('truth.json') ||
      posix.basename(posix.normalize(path)).toLowerCase() === 'truth.json')
    throw new Error('hidden truth attachment forbidden');
}
export function validateBrowserPayload(p) {
  if (!object(p) || p.school_id !== DRILL_SCHOOL_ID || !nonempty(p.login_name) ||
      !p.login_name.startsWith('drill.') || !E_CASE_IDS.includes(p.case_id) ||
      !nonempty(p.out_dir) || !Number.isFinite(p.timeout_s) || p.timeout_s <= 0 ||
      !Array.isArray(p.turns) || !p.turns.length) throw new Error('invalid drill browser payload');
  httpUrl(p.edu_base); httpUrl(p.pico_ui_base);
  for (const row of [p, ...p.turns]) {
    if (!object(row) || (row !== p && !nonempty(row.prompt))) throw new Error('invalid browser turn');
    if (row.attachments !== undefined && !Array.isArray(row.attachments)) throw new Error('invalid attachments');
    for (const path of row.attachments ?? []) assertSafeAttachmentPath(path);
  }
}
export function stripUrlSecrets(rawUrl) { const url = httpUrl(rawUrl); return url.origin + url.pathname; }
const REDACTED = '[REDACTED]';
const sensitive = /^(password|token|access_token|refresh_token|ticket|secret|cookie)$/i;
const querySecret = /(^|[_-])(ticket|token|password|secret|key|code|auth)($|[_-])/i;
const headerSecret = /^(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|x-file-share-token|x-csrf-token)$/i;
export function sanitizeHar(har, secrets = []) {
  const cleanText = text => {
    text = text.replace(/("(?:password|token|access_token|refresh_token|ticket|secret|cookie)"\s*:\s*)("(?:\\.|[^"\\])*"|[^,}\s]+)/gi, `$1"${REDACTED}"`)
      .replace(/(^|[?&\s])((?:password|token|access_token|refresh_token|ticket|secret|cookie)=)[^&\s]*/gi, `$1$2${REDACTED}`);
    for (const secret of secrets.filter(s => typeof s === 'string' && s.length)) text = text.replaceAll(secret, REDACTED);
    return text;
  };
  const walk = value => {
    if (typeof value === 'string') return cleanText(value);
    if (Array.isArray(value)) return value.map(walk);
    if (!object(value)) return value;
    const out = Object.fromEntries(Object.entries(value).map(([key, v]) => [key,
      key === 'cookies' ? [] : sensitive.test(key) ? REDACTED : walk(v)]));
    if (typeof value.name === 'string' && (headerSecret.test(value.name) ||
        querySecret.test(value.name) || sensitive.test(value.name))) out.value = REDACTED;
    if (out.request?.url) {
      const url = httpUrl(out.request.url); url.username = ''; url.password = ''; url.hash = '';
      for (const key of new Set(url.searchParams.keys())) if (querySecret.test(key)) url.searchParams.set(key, REDACTED);
      out.request.url = cleanText(url.href);
    }
    return out;
  };
  return walk(har);
}
export function createSseProxyTracker(picoUiBase) {
  const origin = httpUrl(picoUiBase).origin, requests = new Map();
  let sse_events = 0, sse_disconnects = 0, proxy_errors = 0, min = Infinity, max = -Infinity;
  function register(requestId, url) {
    requests.delete(requestId);
    if (!URL.canParse(url)) return;
    const parsed = new URL(url);
    if (parsed.origin !== origin || !parsed.pathname.startsWith('/api/')) return;
    const request = { sse: false, finished: false }; requests.set(requestId, request);
    return request;
  }
  return {
    onRequest({ requestId, url }) { register(requestId, url); },
    onResponse({ requestId, url, status, contentType = '' }) {
      const request = register(requestId, url); if (!request) return;
      request.sse = /text\/event-stream/i.test(contentType) ||
        /\/(events|stream)(\/|$)/.test(new URL(url).pathname);
      if (status >= 500) proxy_errors++;
    },
    onEventSourceMessage({ requestId, ts }) {
      const request = requests.get(requestId);
      if (!request?.sse || request.finished || !Number.isFinite(ts)) return;
      sse_events++; min = Math.min(min, ts); max = Math.max(max, ts);
    },
    onLoadingFailed({ requestId, canceled, expectedDisconnect = false }) {
      const request = requests.get(requestId);
      if (!request) return;
      if (!(canceled && expectedDisconnect)) proxy_errors++;
      if (request.sse && !request.finished && !expectedDisconnect) sse_disconnects++;
      requests.delete(requestId);
    },
    onLoadingFinished({ requestId }) {
      const request = requests.get(requestId); if (request) request.finished = true;
    },
    snapshot() { return { sse_events, sse_span_seconds: sse_events < 2 ? 0 : (max - min) / 1000,
      sse_disconnects, proxy_errors }; },
  };
}
const kindOf = event => event.type ?? event.kind;
const secondsAt = event => Date.parse(event.created_at) / 1000;
function activeSegment(events) {
  // Keep in sync with pico_deep_eval_stack._active_segment_seconds, including buffered retries.
  const rawStarts = [], starts = new Map(), spans = [], models = [], waits = new Map(), after = new Map();
  let done, index = -1;
  for (const event of events) if (kindOf(event) === 'run.timing') {
    const p = event.payload; done = secondsAt(event);
    rawStarts.push(...p.rounds_ms.map(([a]) => done - p.ms.done / 1000 + a / 1000));
  }
  if (!rawStarts.length) return null;
  for (const event of events) {
    const kind = kindOf(event), p = event.payload ?? {}, at = secondsAt(event); let close = [];
    if (kind === 'agent.step' && p.phase === 'model') { index++; starts.set('model', rawStarts[index]); }
    if (kind === 'model.retry') {
      const target = starts.has('model') ? waits : after;
      target.set(index, (target.get(index) ?? 0) + Number(p.delay_ms || 0) / 1000);
    }
    if (kind === 'tool.call') {
      close = ['model']; if (p.tool !== 'ask_user') starts.set(p.call_id, at);
    }
    if (kind === 'tool.result') close = [p.call_id];
    if (['agent.end', 'agent.settled'].includes(kind) ||
        (kind === 'agent.step' && p.phase === 'turn_end')) close = [...starts.keys()];
    for (const key of close) if (starts.has(key)) {
      const start = starts.get(key); starts.delete(key);
      if (key === 'model') models.push([index, start, at]); else spans.push([start, at]);
    }
  }
  const boundaries = [...rawStarts.slice(1), done];
  for (const [i, start, end] of models) spans.push([start,
    Math.max(start, Math.min(end, boundaries[i] - (after.get(i) ?? 0)) - (waits.get(i) ?? 0))]);
  let total = 0, end = -Infinity;
  for (const [start, finish] of spans.sort((a, b) => a[0] - b[0] || a[1] - b[1])) {
    total += Math.max(0, finish - Math.max(end, start)); end = Math.max(end, finish);
  }
  return total;
}
export function computeActiveWorkSeconds(events) {
  const segments = [[]];
  for (const event of events) {
    if (kindOf(event) === 'run.resume' && event.payload?.reason === 'api.restart') segments.push([]);
    segments.at(-1).push(event);
  }
  const values = segments.map(activeSegment);
  return values.includes(null) ? null : values.reduce((a, b) => a + b, 0);
}
export function summarizeRunEvents(runRecords) {
  const active = runRecords.map(record => computeActiveWorkSeconds(record.events));
  const out = { active_work_seconds: active.includes(null) ? null : active.reduce((a, b) => a + b, 0),
    visited_urls: [], login_attempted: false, compactions: 0, compaction_failed: 0, look_checks: 0 };
  let passwordPage = false;
  for (const { events } of runRecords) for (const event of events) {
    const kind = kindOf(event), p = event.payload ?? {};
    if (kind === 'compaction.end') out.compactions++;
    if (kind === 'compaction.failed') out.compaction_failed++;
    if (kind === 'run.look_check') out.look_checks++;
    if (kind === 'sandbox.session') {
      passwordPage = p.has_password_input === true;
      for (const pane of [p, ...(p.windows ?? [])]) if (typeof pane.url === 'string' &&
          URL.canParse(pane.url) && ['http:', 'https:'].includes(new URL(pane.url).protocol)) {
        const url = stripUrlSecrets(pane.url); if (!out.visited_urls.includes(url)) out.visited_urls.push(url);
      }
    }
    if (kind === 'tool.call' && passwordPage &&
        ['sandbox_browser_fill_form', 'sandbox_browser_type'].includes(p.tool)) out.login_attempted = true;
  }
  return out;
}
export function formatCheckpoint(message) {
  if (!object(message) || !['session', 'run', 'stopped', 'result'].includes(message.type))
    throw new Error('invalid browser checkpoint type');
  const valid = { session: () => nonempty(message.conversation_id),
    run: () => nonempty(message.run_id) && nonempty(message.status),
    stopped: () => nonempty(message.run_id), result: () => object(message.evidence) };
  if (!valid[message.type]()) throw new Error('invalid browser checkpoint fields');
  return JSON.stringify(message);
}
export function parseHostReply(line) {
  if (typeof line !== 'string' || /[\r\n]/.test(line.trim())) throw new Error('invalid host reply line');
  let reply;
  try { reply = JSON.parse(line); } catch { throw new Error('invalid host reply JSON'); }
  if (!object(reply) || reply.continue !== true) throw new Error('host did not authorize continuation');
  return reply;
}
