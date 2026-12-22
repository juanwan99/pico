/**
 * Browser → LibreChat `/api/pico` → Pico ledger (Task/Run/Artifact/Workspace).
 * Must send LibreChat JWT (same as other API clients).
 */
import { getTokenHeader, request } from 'librechat-data-provider';
import { PAUSE_REASON_BY_CODE } from '~/hooks/Pico/usePicoTaskLedger';
import { splitSseEvents } from '~/utils/picoSse';
import { teacherSafe } from '~/utils/picoTeacherText';

export type PicoArtifact = {
  id: string;
  kind: string;
  title: string;
  /** Human-facing label (filename); never prefer UUID in UI. */
  user_label?: string;
  /** UTF-8 text only; binary artifacts omit this and must be fetched via content API. */
  inline?: string | null;
  run_id?: string | null;
  content_encoding?: 'utf8' | 'base64' | string;
  byte_size?: number;
  content_sha256?: string;
  /** Relative download path on Pico API (proxied via /api/pico). */
  download_path?: string;
  folder_id?: string;
  created_at?: string | null;
};

export type PicoPersonalFolder = {
  id: string;
  name?: string;
  parent_id?: string;
  created_at?: string | null;
};

export type PicoTaskLatestRun = {
  id: string;
  status: string;
  code?: string | null;
  cancel_requested?: boolean;
  model?: string | null;
  error?: string | null;
  /** Server-mapped Chinese failure line when status=failed. */
  user_message?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
};

export type PicoTask = {
  id: string;
  title: string;
  conversation_id?: string | null;
  workspace_id?: string | null;
  created_at?: string | null;
  latest_run?: PicoTaskLatestRun | null;
};

/** Teacher-facing one-line status for task lists. */
export function labelForLatestRun(run?: PicoTaskLatestRun | null): string | null {
  if (!run) {
    return null;
  }
  if (run.cancel_requested && ['queued', 'preparing', 'running'].includes(run.status)) {
    return '停止中';
  }
  switch (run.status) {
    case 'queued':
    case 'preparing':
    case 'running':
      return '仍在处理…';
    case 'succeeded':
    case 'failed':
      if (run.cancel_requested) {
        return run.status === 'succeeded' ? '已停止' : '失败';
      }
      if (run.code && Object.prototype.hasOwnProperty.call(PAUSE_REASON_BY_CODE, run.code)) {
        return '先停在这里';
      }
      return run.status === 'succeeded' ? '已完成' : '失败';
    case 'cancelled':
      return '已停止';
    default:
      return run.status;
  }
}

/** Map raw ledger error → short Chinese for list UIs (client fallback). */
export function humanizeRunError(raw?: string | null, userMessage?: string | null): string | null {
  const shown = humanizeRunErrorText(raw, userMessage);
  return shown === null ? null : teacherSafe(shown);
}

function humanizeRunErrorText(raw?: string | null, userMessage?: string | null): string | null {
  if (typeof userMessage === 'string' && userMessage.trim()) {
    return userMessage.trim();
  }
  const text = (raw || '').trim();
  if (!text) {
    return null;
  }
  const low = text.toLowerCase();
  if (
    low.includes('owner was lost') ||
    low.includes('api restart') ||
    low.includes('greenlet') ||
    low.includes('terminated') ||
    low.includes('processing the request: terminated')
  ) {
    return '服务维护或重启导致任务中断，请打开后点「重新运行」。';
  }
  if (low.includes('traceback') || text.length > 120) {
    return '任务失败，请打开查看详情后重试。';
  }
  return text.length > 80 ? `${text.slice(0, 80)}…` : text;
}

export type PicoRun = {
  id: string;
  task_id: string;
  status: string;
  cancel_requested?: boolean;
  model?: string;
  error?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  token_usage?: Record<string, unknown>;
};

export type PicoRunEvent = {
  id: string;
  run_id: string;
  seq: number;
  type: string;
  payload: Record<string, unknown>;
  created_at?: string | null;
};

export type PicoWorkspace = {
  id: string;
  name: string;
  kind: string;
  note?: string;
  created_at?: string | null;
};

export type PicoSkillPolicy = {
  id: string;
  name: string;
  tools: string[];
  risk: string;
  requires_s7: boolean;
};

function authHeaders(): Record<string, string> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  try {
    const auth = getTokenHeader();
    if (typeof auth === 'string' && auth.startsWith('Bearer ')) {
      headers.Authorization = auth;
    } else if (typeof auth === 'string' && auth.length > 0) {
      headers.Authorization = auth.startsWith('Bearer') ? auth : `Bearer ${auth}`;
    }
  } catch {
    /* ignore */
  }
  return headers;
}

/** Same-origin LibreChat file bytes. JWT is in axios, not a cookie — do not bare-fetch. */
export async function picoAuthedGet(url: string): Promise<Response> {
  return fetch(url, {
    credentials: 'include',
    headers: authHeaders(),
  });
}

export async function picoAuthedPost(url: string, body?: unknown): Promise<Response> {
  return fetch(url, {
    method: 'POST',
    credentials: 'include',
    headers: {
      ...authHeaders(),
      'Content-Type': 'application/json',
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export class PicoHttpError extends Error {
  constructor(message: string, readonly created = 0, readonly status = 0) {
    super(message);
  }
}

async function picoFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api/pico${path}`, {
    credentials: 'include',
    ...init,
    headers: {
      ...authHeaders(),
      ...(init?.body ? { 'Content-Type': 'application/json' } : {}),
      ...(init?.headers || {}),
    },
  });
  return picoResponse<T>(res);
}

async function picoResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    try {
      const parsed = JSON.parse(text) as {
        detail?: { message?: string } | string;
        message?: string;
        user_message?: string;
        created?: number;
      };
      const detail =
        typeof parsed.detail === 'string'
          ? parsed.detail
          : parsed.detail && typeof parsed.detail === 'object'
            ? parsed.detail.message
            : '';
      const msg = parsed.user_message || parsed.message || detail || text;
      throw new PicoHttpError(teacherSafe(String(msg).slice(0, 200)), parsed.created, res.status);
    } catch (err) {
      if (err instanceof SyntaxError) {
        throw new PicoHttpError(teacherSafe(text.slice(0, 200)), 0, res.status);
      }
      throw err;
    }
  }
  return res.json() as Promise<T>;
}

export async function syncPicoTaskConversations(model: string, signal?: AbortSignal) {
  const res = await request.authenticatedFetch('/api/pico/task-conversations/sync', {
    method: 'POST',
    credentials: 'include',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
    signal,
  });
  return picoResponse<{ created: number }>(res);
}

export async function getPicoArtifactContent(
  id: string,
  download = false,
  opts?: { preview?: boolean },
): Promise<Blob> {
  const query = download ? '?download=true' : opts?.preview ? '?preview=1' : '';
  const res = await fetch(`/api/pico/v1/artifacts/${encodeURIComponent(id)}/content${query}`, {
    credentials: 'include',
    headers: authHeaders(),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`pico ${res.status}: ${text.slice(0, 200)}`);
  }
  return res.blob();
}

export async function listPicoTasks(conversationId?: string) {
  const q = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : '';
  return picoFetch<{ tasks: PicoTask[] }>(`/v1/tasks${q}`);
}

export async function getPicoTask(taskId: string) {
  return picoFetch<{ task: PicoTask; artifacts: PicoArtifact[] }>(`/v1/tasks/${taskId}`);
}

/** All files on this chat, not only the latest task/run. */
export async function listPicoConversationArtifacts(conversationId: string) {
  const cid = conversationId.trim();
  if (!cid) {
    return { count: 0, artifacts: [] as PicoArtifact[] };
  }
  const params = new URLSearchParams({ conversation_id: cid });
  return picoFetch<{ count?: number; artifacts?: PicoArtifact[] }>(`/v1/artifacts?${params}`);
}

export async function listPicoTaskRuns(taskId: string) {
  return picoFetch<{ runs: PicoRun[] }>(`/v1/tasks/${taskId}/runs`);
}

export async function listPicoRunEvents(runId: string) {
  // server_now (#1967): naive-UTC isoformat, lets the client clock-correct
  // the task bar's elapsed-time walk without trusting the teacher's clock.
  return picoFetch<{ events: PicoRunEvent[]; server_now?: string | null }>(
    `/v1/runs/${runId}/events`,
  );
}

export async function cancelPicoRun(runId: string) {
  return picoFetch<{ run: PicoRun }>(`/v1/runs/${runId}/cancel`, { method: 'POST' });
}

export async function cancelPicoTaskActiveRuns(taskId: string) {
  return picoFetch<{ runs: PicoRun[]; cancelled: number }>(
    `/v1/tasks/${taskId}/cancel-active`,
    { method: 'POST' },
  );
}

export async function retryPicoRun(runId: string) {
  return picoFetch<{ run: PicoRun; retried_from_run_id: string }>(`/v1/runs/${runId}/retry`, {
    method: 'POST',
  });
}

export async function answerPicoAsk(runId: string, answer: string, eventId: string) {
  return picoFetch<{ ok: boolean; run_id: string }>(`/v1/runs/${runId}/ask-answer`, {
    method: 'POST',
    body: JSON.stringify({ answer, event_id: eventId }),
  });
}

export async function listPicoWorkspaces() {
  return picoFetch<{ workspaces: PicoWorkspace[] }>(`/v1/workspaces`);
}

export type PicoMemoryFile = { name: string; text: string };

export async function listPicoMemory() {
  return picoFetch<{ files: PicoMemoryFile[] }>(`/v1/memory`);
}

export async function deletePicoMemory(name: string) {
  return picoFetch<{ ok: boolean; name: string }>(
    `/v1/memory?name=${encodeURIComponent(name)}`,
    { method: 'DELETE' },
  );
}

export async function listPicoSkillCatalog() {
  return picoFetch<{ skills: PicoSkillPolicy[] }>(`/v1/skills/catalog`);
}

export async function createPicoWorkspace(name: string, note = '') {
  return picoFetch<{ workspace: PicoWorkspace }>(`/v1/workspaces`, {
    method: 'POST',
    body: JSON.stringify({ name, note, kind: 'managed' }),
  });
}

export async function deletePicoWorkspace(id: string) {
  return picoFetch<{ ok: boolean }>(`/v1/workspaces/${id}`, { method: 'DELETE' });
}

export async function rebindConversation(fromId: string, toId: string) {
  return picoFetch<{ updated: number; from: string; to: string }>(`/v1/tasks/rebind-conversation`, {
    method: 'POST',
    body: JSON.stringify({ from_conversation_id: fromId, to_conversation_id: toId }),
  });
}

export type PicoAutomation = {
  id: string;
  name: string;
  prompt: string;
  schedule_kind: string;
  schedule: Record<string, unknown>;
  workspace_id?: string | null;
  enabled: boolean;
  last_run_at?: string | null;
  next_run_at?: string | null;
};

export async function listPicoAutomations() {
  return picoFetch<{ automations: PicoAutomation[] }>(`/v1/automations`);
}

export async function createPicoAutomation(body: {
  name: string;
  prompt: string;
  schedule_kind: string;
  schedule: Record<string, unknown>;
  workspace_id?: string;
}) {
  return picoFetch<{ automation: PicoAutomation }>(`/v1/automations`, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export async function setPicoAutomationEnabled(id: string, enabled: boolean) {
  const path = enabled ? `/v1/automations/${id}/enable` : `/v1/automations/${id}/disable`;
  return picoFetch<{ automation: PicoAutomation }>(path, { method: 'POST' });
}

export async function runPicoAutomation(id: string) {
  return picoFetch<{ automation: PicoAutomation; task: PicoTask; run: PicoRun }>(
    `/v1/automations/${id}/run`,
    { method: 'POST' },
  );
}

export async function deletePicoAutomation(id: string) {
  return picoFetch<{ ok: boolean }>(`/v1/automations/${id}`, { method: 'DELETE' });
}

export type PicoChange = {
  id: string;
  task_id?: string | null;
  run_id?: string | null;
  title: string;
  summary: string;
  payload?: Record<string, unknown>;
  status: 'proposed' | 'confirmed' | 'rejected';
  created_at?: string | null;
  confirmed_by?: string | null;
  confirmed_at?: string | null;
  audit?: unknown[];
};

export async function listPicoChanges(options?: {
  taskId?: string;
  status?: PicoChange['status'];
}) {
  const params = new URLSearchParams();
  if (options?.taskId) {
    params.set('task_id', options.taskId);
  }
  if (options?.status) {
    params.set('status', options.status);
  }
  const query = params.toString();
  return picoFetch<{ changes: PicoChange[] }>(`/v1/changes${query ? `?${query}` : ''}`);
}

export async function getPicoChange(id: string) {
  return picoFetch<{ change: PicoChange }>(`/v1/changes/${id}`);
}

export async function createPicoChange(body: {
  title: string;
  summary: string;
  payload?: Record<string, unknown>;
  task_id?: string;
  run_id?: string;
}) {
  return picoFetch<{ change: PicoChange }>(`/v1/changes`, {
    method: 'POST',
    body: JSON.stringify({
      title: body.title,
      summary: body.summary,
      payload: body.payload || {},
      task_id: body.task_id,
      run_id: body.run_id,
    }),
  });
}

export async function confirmPicoChange(id: string) {
  return picoFetch<{ change: PicoChange }>(`/v1/changes/${id}/confirm`, { method: 'POST' });
}

export async function rejectPicoChange(id: string) {
  return picoFetch<{ change: PicoChange }>(`/v1/changes/${id}/reject`, { method: 'POST' });
}

export type PicoSandboxWindow = {
  window_id: string;
  kind: string;
  title?: string;
  focused?: string;
};

export type PicoSandboxSessionMeta = {
  ok?: boolean;
  session_id?: string;
  artifact_id?: string;
  view?: string;
  filename?: string;
  url?: string;
  title?: string;
  human_copy?: string;
  engine?: string;
  kind?: string;
  windows?: PicoSandboxWindow[];
  focused_window_id?: string;
  files?: Array<{ name: string }>;
  clicked?: boolean;
  typed?: boolean;
  has_text_input?: boolean;
  has_password_input?: boolean;
  /** Takeover (#1230): the teacher holds the page; the AI's hands are refused. */
  human_hold?: boolean;
  /** The AI touched this page in the last minute. */
  ai_acting?: boolean;
};

export async function openPicoSandboxSession(body: {
  url?: string;
  artifact_id?: string;
  filename?: string;
  kind?: string;
  body?: string;
}) {
  return picoFetch<PicoSandboxSessionMeta>(`/v1/sandbox/sessions`, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export async function openPicoSandboxBrowser(url: string) {
  return openPicoSandboxSession({ url });
}

export async function openPicoSandboxDocument(body: {
  artifact_id?: string;
  filename?: string;
  kind?: string;
  body?: string;
}) {
  const filename = body.filename || '';
  const inferred = /\.(xlsx?|ods|csv)$/i.test(filename)
    ? 'calc'
    : /\.(pptx?|odp)$/i.test(filename)
      ? 'impress'
      : 'writer';
  return openPicoSandboxSession({ kind: body.kind || inferred, ...body });
}

export async function getPicoSandboxSession(sessionId: string, signal: AbortSignal) {
  return picoFetch<PicoSandboxSessionMeta & { alive: boolean }>(
    `/v1/sandbox/sessions/${encodeURIComponent(sessionId)}`,
    { cache: 'no-store', signal },
  );
}

export async function getPicoSandboxScreenshot(sessionId: string, signal: AbortSignal): Promise<Blob> {
  const res = await fetch(
    `/api/pico/v1/sandbox/sessions/${encodeURIComponent(sessionId)}/screenshot`,
    { credentials: 'include', headers: authHeaders(), cache: 'no-store', signal },
  );
  if (!res.ok) {
    throw new PicoHttpError(`pico ${res.status}`, 0, res.status);
  }
  return res.blob();
}

export type PicoSandboxFrame = {
  jpeg?: string;
  width?: number;
  height?: number;
  frame_id?: string;
  poll?: boolean;
  ping?: boolean;
  window_id?: string;
};

/** Live pane (#1215): SSE of JPEG frames pushed when the page repaints. Resolves when it ends. */
export async function streamPicoSandbox(
  sessionId: string,
  onEvent: (event: PicoSandboxFrame) => void | Promise<void>,
  signal: AbortSignal,
): Promise<void> {
  const res = await fetch(
    `/api/pico/v1/sandbox/sessions/${encodeURIComponent(sessionId)}/stream?ack=1`,
    {
      credentials: 'include',
      headers: { ...authHeaders(), Accept: 'text/event-stream' },
      cache: 'no-store',
      signal,
    },
  );
  if (!res.ok || !res.body) {
    throw new PicoHttpError(`pico ${res.status}`, 0, res.status);
  }
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) {
        return;
      }
      const { events, rest } = splitSseEvents<PicoSandboxFrame>(buf + value);
      buf = rest;
      for (const event of events) {
        await onEvent(event);
        if (event.frame_id && !signal.aborted) {
          void postPicoSandboxInput(sessionId, { frame_ack: event.frame_id }, signal).catch(
            (err) => {
              if (!signal.aborted) {
                console.warn('Sandbox frame acknowledgement failed', err);
              }
            },
          );
        }
      }
    }
  } finally {
    await reader.cancel();
  }
}

export async function focusPicoSandboxWindow(
  sessionId: string,
  body: { window_id?: string; kind?: string },
) {
  return picoFetch<PicoSandboxSessionMeta>(
    `/v1/sandbox/sessions/${encodeURIComponent(sessionId)}/focus`,
    {
      method: 'POST',
      body: JSON.stringify(body),
    },
  );
}

/** 接管 (hold=true) / 交还 AI (hold=false) — #1230. */
export async function holdPicoSandboxSession(sessionId: string, hold: boolean) {
  return picoFetch<PicoSandboxSessionMeta>(
    `/v1/sandbox/sessions/${encodeURIComponent(sessionId)}/hold`,
    {
      method: 'POST',
      body: JSON.stringify({ hold }),
    },
  );
}

export async function destroyPicoSandboxSession(sessionId: string) {
  return picoFetch<{ ok?: boolean; destroyed?: boolean; persist?: boolean; human_copy?: string }>(
    `/v1/sandbox/sessions/${encodeURIComponent(sessionId)}`,
    { method: 'DELETE' },
  );
}

export async function getPicoSandboxDisk() {
  return picoFetch<{
    ok?: boolean;
    persist?: boolean;
    files?: Array<{ name: string }>;
    disk_bytes?: number;
    disk_quota_bytes?: number;
    human_copy?: string;
  }>(`/v1/sandbox/disk`);
}

export async function clearPicoSandboxDisk() {
  return picoFetch<{ ok?: boolean; cleared?: boolean; removed?: number }>(`/v1/sandbox/disk/clear`, {
    method: 'POST',
    body: JSON.stringify({ confirm: true }),
  });
}

export async function postPicoSandboxInput(
  sessionId: string,
  body: {
    click_x?: number;
    click_y?: number;
    text?: string;
    secret?: string;
    scroll_dy?: number;
    key?: string;
    viewport_width?: number;
    viewport_height?: number;
    device_pixel_ratio?: number;
    drag?: 'down' | 'move' | 'up';
    frame_ack?: string;
  },
  signal?: AbortSignal,
) {
  return picoFetch<PicoSandboxSessionMeta>(
    `/v1/sandbox/sessions/${encodeURIComponent(sessionId)}/input`,
    {
      method: 'POST',
      body: JSON.stringify(body),
      headers: { Accept: 'application/json' },
      signal,
    },
  );
}

export type EduSchoolMaterial = {
  id: string;
  fieldId?: string | null;
  kind?: string | null;
  title?: string;
  excerpt?: string;
  unread?: boolean;
  publishState?: string | null;
};

export type EduSchoolField = {
  id: string;
  name?: string;
  type?: string | null;
  followed?: boolean;
};

export async function searchEduSchoolMaterials(q = '', fieldId = '') {
  const params = new URLSearchParams();
  if (q) params.set('q', q);
  if (fieldId) params.set('field_id', fieldId);
  const qs = params.toString();
  return picoFetch<{ items?: EduSchoolMaterial[]; dumped?: boolean; configured?: boolean }>(
    `/v1/edu/materials${qs ? `?${qs}` : ''}`,
  );
}

export async function getEduSchoolMaterial(itemId: string) {
  return picoFetch<EduSchoolMaterial>(`/v1/edu/materials/${encodeURIComponent(itemId)}`);
}

export type EduNamedSearch = {
  school?: boolean;
  fieldIds?: string[];
};

export async function getEduNamedIds(conversationId = '') {
  const qs = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : '';
  return picoFetch<{
    ids?: string[];
    field_id?: string;
    search_school?: boolean;
    search_field_ids?: string[];
    dumped?: boolean;
  }>(`/v1/edu/named${qs}`);
}

export async function putEduNamedIds(
  conversationId: string,
  ids: string[],
  fieldId = '',
  search?: EduNamedSearch,
) {
  const body: Record<string, unknown> = {
    conversation_id: conversationId || '',
    ids,
    field_id: fieldId || '',
  };
  if (search) {
    body.search_school = !!search.school;
    body.search_field_ids = Array.isArray(search.fieldIds) ? search.fieldIds : [];
  }
  return picoFetch<{
    ids?: string[];
    field_id?: string;
    search_school?: boolean;
    search_field_ids?: string[];
    dumped?: boolean;
  }>(`/v1/edu/named`, {
    method: 'PUT',
    body: JSON.stringify(body),
  });
}

export async function listEduFields() {
  return picoFetch<{ fields?: EduSchoolField[]; dumped?: boolean; configured?: boolean }>(
    `/v1/edu/fields`,
  );
}

export async function listMyPicoArtifacts(
  folderId?: string | null,
  opts?: { limit?: number; offset?: number },
) {
  const params = new URLSearchParams({ mine: 'true' });
  if (folderId !== undefined && folderId !== null) {
    params.set('folder_id', folderId);
  }
  if (opts?.limit !== undefined) {
    params.set('limit', String(opts.limit));
  }
  if (opts?.offset !== undefined) {
    params.set('offset', String(opts.offset));
  }
  return picoFetch<{
    count?: number;
    has_more?: boolean;
    next_offset?: number | null;
    artifacts?: PicoArtifact[];
  }>(`/v1/artifacts?${params}`);
}

export async function listMyFolders() {
  return picoFetch<{ folders?: PicoPersonalFolder[]; count?: number }>(`/v1/my/folders`);
}

export async function createMyFolder(name = '', parentId = '') {
  return picoFetch<{ folder?: PicoPersonalFolder }>(`/v1/my/folders`, {
    method: 'POST',
    body: JSON.stringify({ name, parent_id: parentId || '' }),
  });
}

export async function renameMyFolder(folderId: string, name: string) {
  return picoFetch<{ folder?: PicoPersonalFolder }>(
    `/v1/my/folders/${encodeURIComponent(folderId)}`,
    {
      method: 'PATCH',
      body: JSON.stringify({ name }),
    },
  );
}

export async function deleteMyFolder(folderId: string) {
  return picoFetch<{ ok?: boolean; id?: string }>(
    `/v1/my/folders/${encodeURIComponent(folderId)}`,
    { method: 'DELETE' },
  );
}

export async function getMyArchiveFolder(conversationId = '') {
  const qs = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : '';
  return picoFetch<{ folder_id?: string; folder_name?: string }>(`/v1/my/archive${qs}`);
}

export async function putMyArchiveFolder(conversationId: string, folderId = '') {
  return picoFetch<{ folder_id?: string; folder_name?: string }>(`/v1/my/archive`, {
    method: 'PUT',
    body: JSON.stringify({
      conversation_id: conversationId || '',
      folder_id: folderId || '',
    }),
  });
}

export async function placeMyArtifact(artifactId: string, folderId = '') {
  return picoFetch<{ id?: string; folder_id?: string }>(
    `/v1/my/artifacts/${encodeURIComponent(artifactId)}/place`,
    {
      method: 'POST',
      body: JSON.stringify({ folder_id: folderId || '' }),
    },
  );
}

export type PicoTransferResult = {
  ok?: boolean;
  landed?: boolean;
  moved?: boolean;
  mode?: string;
  code?: string;
  error?: string;
  user_message?: string;
};

export async function transferMyArtifact(
  artifactId: string,
  fieldId: string,
  mode: 'copy' | 'move' = 'copy',
) {
  return picoFetch<PicoTransferResult>(
    `/v1/my/artifacts/${encodeURIComponent(artifactId)}/transfer`,
    {
      method: 'POST',
      body: JSON.stringify({ field_id: fieldId || '', mode }),
    },
  );
}

export type PicoPointsPhase = 'live' | 'pending' | 'settled';

export type PicoPointsView = {
  phase: PicoPointsPhase;
  points: string | null;
  wallet?: boolean;
  run_id?: string;
};

export async function getPicoRunPoints(runId: string): Promise<PicoPointsView> {
  return picoFetch<PicoPointsView>(`/v1/usage/points?run_id=${encodeURIComponent(runId)}`);
}

export async function getPicoConversationPoints(conversationId: string): Promise<{
  turns?: PicoPointsView[];
}> {
  const cid = (conversationId || '').trim();
  if (!cid || cid === 'new') {
    return { turns: [] };
  }
  return picoFetch<{ turns?: PicoPointsView[] }>(
    `/v1/usage/points?conversation_id=${encodeURIComponent(cid)}`,
  );
}

// pico#1331「我的接口」: teacher's own OpenAI-compatible model endpoint.
// The key never round-trips in full — only `sk-…` + the last 4 chars.
export type PicoModelEndpoint = {
  configured: boolean;
  enabled: boolean;
  base_url: string;
  model: string;
  masked_key: string;
  updated_at: string | null;
};

export async function getMyModelEndpoint() {
  return picoFetch<PicoModelEndpoint>(`/v1/me/model-endpoint`);
}

export async function putMyModelEndpoint(body: {
  base_url: string;
  model: string;
  api_key?: string;
  enabled: boolean;
}) {
  return picoFetch<PicoModelEndpoint>(`/v1/me/model-endpoint`, {
    method: 'PUT',
    body: JSON.stringify({
      base_url: body.base_url,
      model: body.model,
      api_key: body.api_key || '',
      enabled: body.enabled,
    }),
  });
}

export async function deleteMyModelEndpoint() {
  return picoFetch<{ ok?: boolean }>(`/v1/me/model-endpoint`, { method: 'DELETE' });
}

export type PicoModelEndpointTestResult = {
  ok: boolean;
  model?: string;
  latency_ms?: number;
  reason?: string;
};

export async function testMyModelEndpoint(body: {
  base_url?: string;
  model?: string;
  api_key?: string;
}) {
  return picoFetch<PicoModelEndpointTestResult>(`/v1/me/model-endpoint/test`, {
    method: 'POST',
    body: JSON.stringify({
      base_url: body.base_url || '',
      model: body.model || '',
      api_key: body.api_key || '',
    }),
  });
}
