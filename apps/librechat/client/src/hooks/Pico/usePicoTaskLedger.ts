import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  cancelPicoRun,
  cancelPicoTaskActiveRuns,
  getPicoTask,
  listPicoConversationArtifacts,
  listPicoRunEvents,
  listPicoTaskRuns,
  listPicoTasks,
  rebindConversation,
  retryPicoRun,
  type PicoArtifact,
  type PicoRun,
  type PicoRunEvent,
  type PicoTask,
  type PicoTaskLatestRun,
} from '~/data-provider/pico/api';
import {
  conversationFiles,
  isBookkeepingArtifact,
  isDerivedArtifact,
  latestConversationArtifacts,
  normalizeArtifactLinkName,
} from '~/utils/picoLatestArtifacts';
import { markPendingRebind, peekPendingConvoId } from '~/utils/picoPendingConvo';
import { liveAskEvent } from '~/utils/picoAskPrompt';
import { workbenchToolResultLine, workbenchToolStepLine } from '~/utils/picoWorkbenchProgress';
import { teacherSafe } from '~/utils/picoTeacherText';

export type ContinueKind = 'pause' | 'retryable' | null;
export type EventsLoadStatus = 'idle' | 'loading' | 'loaded' | 'error';
export type ContinueVerifyResult = 'ok' | 'stale' | 'error';

const PAUSE_REASON_BY_CODE: Record<string, string> = {
  'wall.stop': '到了单次时长上限',
  'spend.stop': '到了单次花费上限',
  'output.truncated': '回复写到一半',
};

export type PicoLedgerState = {
  task: PicoTask | null;
  run: (PicoRun & { request_message_id?: string | null }) | null;
  events: PicoRunEvent[];
  artifacts: PicoArtifact[];
  byFilename: ReadonlyMap<string, PicoArtifact>;
  statusLabel: string | null;
  /** Ledger label ignoring the local stream; only the 继续生成 task bar shows it. */
  cloudStatusLabel: string | null;
  continueKind: ContinueKind;
  eventsStatus: EventsLoadStatus;
  eventsError: string | null;
  /** Live one-line process for the task bar while a run is active. */
  processHint: string | null;
  loading: boolean;
  error: string | null;
  refresh: () => void;
  retryEvents: () => void;
  verifyContinueRun: (runId?: string) => Promise<ContinueVerifyResult>;
  cancelling: boolean;
  cancelRun: (runId?: string) => Promise<void>;
  rerunning: boolean;
  rerunFailedRun: (runId?: string) => Promise<void>;
};

const ACTIVE_RUN_STATUSES = new Set(['queued', 'running', 'preparing']);
/** How many newest tasks to inspect when recovering an active Run after reload. */
const ACTIVE_RUN_SCAN_LIMIT = 5;
const RECOVERY_WINDOW_MS = 30_000;
const LIVE_POLL_MS = 2000;
const TAIL_POLL_MS = 500;
const TAIL_POLL_TIMES = 2;

/** Ledger HTTP: live SSE/run only. Do not 2s-poll a finished chat for 30s. */
export function ledgerPollMode(opts: {
  isSubmitting: boolean;
  activeRun: boolean;
  recovering: boolean;
  hasRun: boolean;
}): 'live' | 'recover' | 'tail' {
  if (opts.isSubmitting || opts.activeRun) {
    return 'live';
  }
  if (opts.recovering && !opts.hasRun) {
    return 'recover';
  }
  return 'tail';
}

function isActiveRun(run: PicoRun | null | undefined): boolean {
  return Boolean(run && ACTIVE_RUN_STATUSES.has(run.status));
}

function lastRunStatusPayload(
  runId: string | null | undefined,
  events: PicoRunEvent[],
): Record<string, unknown> | null {
  if (!runId) {
    return null;
  }
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    if (event.type === 'run.status' && event.run_id === runId) {
      return event.payload ?? {};
    }
  }
  return null;
}

export function pauseCodeForRun(run: PicoRun | null, events: PicoRunEvent[]): string | null {
  if (!run || ACTIVE_RUN_STATUSES.has(run.status)) {
    return null;
  }
  if (run.status === 'cancelled' || run.cancel_requested) {
    return null;
  }
  const code = lastRunStatusPayload(run.id, events)?.code;
  return typeof code === 'string' &&
    Object.prototype.hasOwnProperty.call(PAUSE_REASON_BY_CODE, code)
    ? code
    : null;
}

export function continueKindForRun(
  run: PicoRun | null,
  events: PicoRunEvent[],
): ContinueKind {
  if (pauseCodeForRun(run, events)) {
    return 'pause';
  }
  if (run?.status !== 'failed' || run.cancel_requested) {
    return null;
  }
  return lastRunStatusPayload(run.id, events)?.retryable === true ? 'retryable' : null;
}

/** Do not let an older poll undo a locally acknowledged stop for the same Run. */
export function mergePolledRun(current: PicoRun | null, incoming: PicoRun | null): PicoRun | null {
  if (!current || !incoming || current.id !== incoming.id) {
    return incoming;
  }
  if (current.status === 'cancelled' && isActiveRun(incoming)) {
    return current;
  }
  if (
    isActiveRun(current) &&
    current.cancel_requested &&
    isActiveRun(incoming) &&
    !incoming.cancel_requested
  ) {
    return current;
  }
  return incoming;
}

/** Prefer an active Run over a merely newest terminal Run (runs are newest-first). */
export function pickPreferredRun(runs: PicoRun[]): PicoRun | null {
  if (!runs.length) {
    return null;
  }
  return runs.find((r) => isActiveRun(r)) ?? runs[0] ?? null;
}

// Tasks are ordered by creation, but retrying an old task creates a new run.
function latestByRun<T>(items: T[], getRun: (item: T) => PicoTaskLatestRun | null | undefined) {
  let latest: T | undefined;
  let latestTime: string | null | undefined;
  for (const item of items) {
    const run = getRun(item);
    if (!run) {
      continue;
    }
    // A queued cancellation never starts. Keep API order if dates are unavailable.
    const time = 'created_at' in run && typeof run.created_at === 'string'
      ? run.created_at
      : run.started_at;
    if (!latest || (time && latestTime && time > latestTime)) {
      latest = item;
      latestTime = time;
    }
  }
  return latest;
}

export function pickPreferredTaskRuns(
  entries: Array<{ task: PicoTask; runs: PicoRun[] }>,
): { task: PicoTask; run: PicoRun | null } | null {
  if (!entries.length) {
    return null;
  }
  // Keep cancellation available while any task is active. Once all finish,
  // completion order cannot change which turn was submitted last.
  const active = entries.filter(({ runs }) => runs.some(isActiveRun));
  const chosen =
    latestByRun(active.length ? active : entries, (entry) => pickPreferredRun(entry.runs)) ??
    entries[0];
  return {
    task: chosen.task,
    run: pickPreferredRun(chosen.runs),
  };
}

/**
 * Before 「继续生成」 sends anything, re-read the conversation's latest task/run
 * so a stale cold/expired pause can never supersede a newer active run.
 */
export async function verifyLatestRunForContinue(
  conversationId: string | null | undefined,
  expectedRun: PicoRun,
): Promise<ContinueVerifyResult> {
  if (!conversationId || conversationId === 'new') {
    return 'stale';
  }
  if (isActiveRun(expectedRun) || expectedRun.cancel_requested) {
    return 'stale';
  }
  try {
    const tasks = await conversationTasks(conversationId);
    const summary = tasks.find(({ id }) => id === expectedRun.task_id)?.latest_run;
    if (summary && (summary.id !== expectedRun.id || summary.cancel_requested)) {
      return 'stale';
    }
    // Only the selected task and tasks without a summary need a runs request.
    const entries = await Promise.all(
      tasks.map(async (task) => {
        if (task.latest_run && task.id !== expectedRun.task_id) {
          return { task, runs: [{ ...task.latest_run, task_id: task.id }] };
        }
        const { runs } = await listPicoTaskRuns(task.id);
        return { task, runs };
      }),
    );
    const latest = pickPreferredTaskRuns(entries)?.run;
    return latest &&
      latest.id === expectedRun.id &&
      latest.task_id === expectedRun.task_id &&
      latest.status === expectedRun.status &&
      !latest.cancel_requested
      ? 'ok'
      : 'stale';
  } catch {
    return 'error';
  }
}

function eventsLoadErrorMessage(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error);
  if (message.includes('401')) {
    return '登录已失效，请刷新页面后重新登录';
  }
  if (message.includes('502') || message.includes('unavailable')) {
    return '账本服务暂时不可用，请稍后重试';
  }
  return '任务结果读取失败，请重试';
}

async function mergeConversationArtifacts(
  conversationId: string,
  taskArtifacts: PicoArtifact[],
): Promise<PicoArtifact[]> {
  let convo: PicoArtifact[] = [];
  try {
    const listed = await listPicoConversationArtifacts(conversationId);
    convo = listed.artifacts || [];
  } catch {
    /* keep this-task chips */
  }
  if (failure) throw failure.reason;
}

function createHistory() {
  return {
    tasks: new Map<string, { runId?: string; artifacts: PicoArtifact[] }>(),
    pending: null as Promise<void> | null,
    recheck: false,
    listed: new Map<string, PicoArtifact>(),
    tail: [] as PicoArtifact[],
    cursor: 0,
    selections: new Map<string, Map<string, string>>(),
  };
}

type TaskHistory = ReturnType<typeof createHistory>;

// The task endpoint orders versions within each task. Only names that compete
// across tasks outside the conversation window need the selection timestamps
// used by artifact_version_time (restoring a version preserves created_at).
async function orderHistory(items: PicoArtifact[], history: TaskHistory) {
  const first = new Map<string, PicoArtifact>();
  const runs = new Set<string>();
  for (const item of items) {
    if (isBookkeepingArtifact(item)) {
      continue;
    }
    const name = normalizeArtifactLinkName(item.user_label || item.title);
    const other = first.get(name);
    if (!other) {
      first.set(name, item);
    } else {
      if (other.run_id) runs.add(other.run_id);
      if (item.run_id) runs.add(item.run_id);
    }
  }
  await inBatches([...runs], async (id) => {
    if (history.selections.has(id)) return;
    const { events } = await listPicoRunEvents(id);
    const times = new Map<string, string>();
    for (const event of events) {
      if (event.type === 'artifact.selected' && event.created_at) {
        times.set(String(event.payload.artifact_id), event.created_at);
      }
    }
    history.selections.set(id, times);
  });
  const version = (item: PicoArtifact) =>
    history.selections.get(item.run_id ?? '')?.get(item.id) ?? item.created_at ?? '';
  return items.sort((a, b) => version(b).localeCompare(version(a)));
}

function recordTaskFiles(history: TaskHistory, task: PicoTask, artifacts: PicoArtifact[]) {
  const previous = history.tasks.get(task.id);
  history.tasks.set(task.id, { runId: task.latest_run?.id, artifacts });
  if (!previous || !history.tail.length) return;
  // A later failure must not restore a file this task no longer owns.
  const removed = new Set(previous.artifacts.map((item) => item.id));
  for (const item of artifacts) removed.delete(item.id);
  if (removed.size) history.tail = history.tail.filter((item) => !removed.has(item.id));
}

// Share one pass across live polls. Fill the first task page in batches, then
// revisit one batch per poll: moving a file does not change its parent run.
async function refreshHistory(
  tasks: PicoTask[],
  history: TaskHistory,
  listed: Map<string, PicoArtifact>,
  joined: boolean,
) {
  const recheck = history.recheck;
  history.recheck = false;
  const missing = tasks.filter((task) => {
    const cached = history.tasks.get(task.id);
    // A row leaving the window may have been moved, or displaced by a new
    // revision. Only fresh task details can distinguish those cases.
    return (
      recheck ||
      !cached ||
      cached.runId !== task.latest_run?.id ||
      cached.artifacts.some((item) => history.listed.has(item.id) && !listed.has(item.id))
    );
  });
  let batch = missing;
  if (!batch.length && !joined) {
    batch = tasks.slice(history.cursor, history.cursor + HISTORY_BATCH_SIZE);
    history.cursor += batch.length;
    if (history.cursor >= tasks.length) history.cursor = 0;
  }
  await inBatches(batch, async (task) => {
    const { artifacts } = await getPicoTask(task.id);
    recordTaskFiles(history, task, artifacts);
  });
  history.listed = listed;
}

async function mergeConversationArtifacts(
  convo: PicoArtifact[],
  { tasks, current }: FileSource,
  currentFiles: PicoArtifact[],
  history: TaskHistory,
  joined: boolean,
) {
  const convoById = new Map(convo.map((item) => [item.id, item]));
  const batches = [currentFiles];
  if (convo.length >= CONVERSATION_ARTIFACT_LIMIT) {
    const past = tasks.filter((task) => task.id !== current.id);
    recordTaskFiles(history, current, currentFiles);
    await refreshHistory(past, history, convoById, joined);
    for (const task of past) {
      const cached = history.tasks.get(task.id);
      if (cached && cached.runId === task.latest_run?.id) {
        batches.push(cached.artifacts);
      }
    }
  }
  // Enrich matching IDs in place without disturbing conversation version order.
  const listedNames = new Set(
    convo
      .filter((item) => !isDerivedArtifact(item))
      .map((item) => normalizeArtifactLinkName(item.user_label || item.title)),
  );
  const extras = batches.flatMap((batch) => {
    const missing: PicoArtifact[] = [];
    for (const item of batch) {
      const match = convoById.get(item.id);
      if (match) {
        convoById.set(item.id, {
          ...match,
          ...item,
          created_at: item.created_at ?? match.created_at,
          byte_size: item.byte_size ?? match.byte_size,
          run_id: item.run_id ?? match.run_id,
        });
      } else if (
        !listedNames.has(normalizeArtifactLinkName(item.user_label || item.title))
      ) {
        missing.push(item);
      }
    }
    return latestConversationArtifacts(missing);
  });
  const tail = batches.length > 1 ? await orderHistory(extras, history) : extras;
  return { listed: [...convoById.values()], tail };
}

export function recoveryTaskCandidates(
  tasks: PicoTask[],
  trackedTaskId: string | null,
  exhaustive: boolean,
): PicoTask[] {
  if (exhaustive || tasks.length <= ACTIVE_RUN_SCAN_LIMIT) {
    return tasks;
  }
  const candidates = tasks.slice(0, ACTIVE_RUN_SCAN_LIMIT);
  const tracked = trackedTaskId
    ? tasks.find((candidate) => candidate.id === trackedTaskId)
    : undefined;
  const latest = latestByRun(tasks, (task) => task.latest_run);
  const active = tasks.filter(({ latest_run }) => latest_run && ACTIVE_RUN_STATUSES.has(latest_run.status));
  for (const task of [tracked, latest, ...active]) {
    if (task && !candidates.includes(task)) {
      candidates.push(task);
    }
  }
  return candidates;
}

export function failedRunUserMessage(events: PicoRunEvent[]): string | null {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    if (event.type !== 'run.status' && event.type !== 'run.error') {
      continue;
    }
    const userMessage = event.payload?.user_message;
    if (typeof userMessage === 'string' && userMessage.trim()) {
      return userMessage.trim();
    }
  }
  return null;
}

/** Client fallback when ledger events lack user_message (older tips / raw error). */
export function mapRawRunErrorToUserMessage(raw: string): string {
  const text = raw.trim();
  const low = text.toLowerCase();
  if (!text) {
    return '出了点问题，请重试';
  }
  if (low.includes('owner was lost') || low.includes('api restart') || low.includes('greenlet')) {
    return '服务维护或重启导致本次任务中断。请点「重新运行」继续';
  }
  if (/traceback|filenotfound|sqlite|toolcall|event_contract/i.test(text)) {
    return '智能体任务未正常完成，请重试';
  }
  if (text.length > 80) {
    return '服务暂时出错，请点「重新运行」或稍后重试';
  }
  return text;
}

export function friendlyFailureLabel(run: PicoRun, events: PicoRunEvent[]): string {
  const userMessage = failedRunUserMessage(events);
  if (userMessage) {
    return `失败：${teacherSafe(userMessage)}`;
  }
  const raw = (run.error || '').trim();
  if (!raw) {
    return '失败';
  }
  return `失败：${teacherSafe(mapRawRunErrorToUserMessage(raw))}`;
}

function runtimeHint(events: PicoRunEvent[]): string | null {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    if (event.type !== 'run.status') {
      continue;
    }
    const runtime = event.payload?.runtime;
    if (runtime === 'kimi-agent') {
      return '智能体';
    }
  }
  return null;
}

function toolName(event: PicoRunEvent): string | null {
  const value = event.payload?.tool ?? event.payload?.name;
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function describeSearchOrTool(event: PicoRunEvent): string | null {
  if (event.type === 'search.sources') {
    const sources = Array.isArray(event.payload?.sources) ? event.payload.sources : [];
    if (event.payload?.honest_miss === true || sources.length === 0) {
      return '未检索到可用来源';
    }
    return `已检索 ${sources.length} 条来源`;
  }
  if (event.type === 'tool.drafting') {
    // A long tool call's arguments are still streaming (「正在写文件（已写 12 KB）」).
    const line = event.payload?.step_line;
    return typeof line === 'string' && line.trim() ? line.trim() : null;
  }
  if (event.type === 'tool.call') {
    const tool = toolName(event);
    if (!tool) {
      return null;
    }
    const fromEvent = event.payload?.step_line;
    if (typeof fromEvent === 'string' && fromEvent.trim()) {
      return fromEvent.trim();
    }
    return workbenchToolStepLine(tool);
  }
  if (event.type === 'tool.result') {
    const tool = toolName(event);
    if (!tool) {
      return null;
    }
    const ok = event.payload?.ok !== false;
    const userMessage = event.payload?.user_message;
    if (!ok && typeof userMessage === 'string' && userMessage.trim()) {
      return userMessage.trim();
    }
    return workbenchToolResultLine(tool, ok);
  }
  if (event.type === 'compaction.begin') {
    const text = event.payload?.text;
    if (typeof text === 'string' && text.trim()) {
      return text.trim();
    }
    return '在整理上文';
  }
  if (event.type === 'compaction.end') {
    const text = event.payload?.text;
    if (typeof text === 'string' && text.trim()) {
      return text.trim();
    }
    return '已压缩';
  }
  if (event.type === 'compaction.failed') {
    const text = event.payload?.text;
    if (typeof text === 'string' && text.trim()) {
      return text.trim();
    }
    return '压缩失败';
  }
  if (event.type === 'run.resume') {
    // Retry status lives in the step box, never in the reply (pico#1320).
    const text = event.payload?.text;
    return typeof text === 'string' && text.trim() ? text.trim() : '正在重试';
  }
  if (event.type === 'ui.prompt.begin') {
    return '在等你选';
  }
  if (event.type === 'ui.prompt.end') {
    return '已选';
  }
  return null;
}

/**
 * Every step of the run as one line each, oldest first, for the rolling box
 * above the reply (#1169). A tool's drafting progress and then its call share
 * one line that updates in place; a result only adds a line when it failed.
 */
export function processStepLines(events: PicoRunEvent[]): string[] {
  const lines: string[] = [];
  let openTool: string | null = null;
  for (const event of events) {
    if (event.type === 'tool.result' && event.payload?.ok !== false) {
      openTool = null;
      continue;
    }
    const line = describeSearchOrTool(event);
    if (!line) {
      continue;
    }
    const tool = toolName(event);
    const inPlace =
      (event.type === 'tool.drafting' || event.type === 'tool.call') && tool && tool === openTool;
    if (inPlace) {
      lines[lines.length - 1] = line;
    } else if (lines[lines.length - 1] !== line) {
      lines.push(line);
    }
    openTool = event.type === 'tool.drafting' ? tool : null;
  }
  return lines;
}

export function lastProcessStep(events: PicoRunEvent[]): string | null {
  if (liveAskEvent(events)) {
    return '在等你选';
  }
  let latestTool: string | null = null;
  let latestAgent: string | null = null;
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    if (!latestTool) {
      latestTool = describeSearchOrTool(event);
    }
    if (!latestAgent && event.type === 'agent.step') {
      const n = event.payload?.n ?? event.payload?.step;
      const phase = event.payload?.phase;
      latestAgent = [
        typeof n === 'number' || typeof n === 'string' ? `步骤 ${n}` : '智能体步骤',
        typeof phase === 'string' && phase.trim() ? phase.trim() : null,
      ]
        .filter(Boolean)
        .join(' · ');
    }
    if (latestTool && latestAgent) {
      break;
    }
  }
  // Search/tool copy wins over later bookkeeping agent.step so「正在检索」stays.
  return latestTool || latestAgent;
}

/** Silence after the last ledger event before the strip says the model is thinking. */
export const THINKING_QUIET_MS = 10_000;

/** While a tool runs or a choice waits, silence is not the model thinking. */
const NOT_THINKING_AFTER = new Set(['tool.call', 'ui.prompt.begin']);

/**
 * 「正在思考 · 已 N 秒」when an active run has been quiet a while. Between
 * tool.result and the next tool, the model (or a slow first token) often gives
 * no event for 10–60s+ and the strip would sit on the last finished step (#1090).
 * ``quietMs`` is client-observed time since the event list last grew.
 */
export function thinkingLine(events: PicoRunEvent[], quietMs: number): string | null {
  if (quietMs < THINKING_QUIET_MS) {
    return null;
  }
  const last = events[events.length - 1];
  if (last && NOT_THINKING_AFTER.has(last.type)) {
    return null;
  }
  return `正在思考 · 已 ${Math.floor(quietMs / 1000)} 秒`;
}

/**
 * 「排队中 · 前面还有 N 个」while the workspace runner is full and this run
 * waits in its line (#1135). ``started`` marks the run leaving the line.
 */
export function queueLine(events: PicoRunEvent[]): string | null {
  const last = events[events.length - 1];
  if (!last || last.type !== 'run.queued' || last.payload?.started) {
    return null;
  }
  const ahead = Number(last.payload?.ahead ?? 0);
  return ahead > 0 ? `排队中 · 前面还有 ${ahead} 个任务` : '排队中 · 马上轮到你';
}

export function composeProcessHint(
  run: PicoRun | null,
  events: PicoRunEvent[],
  quietMs = 0,
): string | null {
  // Teachers need a fixed process strip: runtime · step/tool · terminal when known.
  const runtime = runtimeHint(events);
  const step = lastProcessStep(events);
  if (run?.cancel_requested && isActiveRun(run)) {
    return ['停止请求已提交', runtime, step].filter(Boolean).join(' · ');
  }
  if (isActiveRun(run)) {
    if (liveAskEvent(events)) {
      return '在等你选';
    }
    // Package B: job lives on the server; tab close does not stop it.
    const cloud = '云端继续中';
    const queue = queueLine(events);
    if (queue) {
      return [cloud, queue].join(' · ');
    }
    const thinking = thinkingLine(events, quietMs);
    if (thinking) {
      return [cloud, runtime, thinking].filter(Boolean).join(' · ');
    }
    if (step) {
      return [cloud, runtime, step].filter(Boolean).join(' · ');
    }
    return runtime
      ? `${cloud} · ${runtime} · 正在检索或作答`
      : `${cloud} · 正在检索或作答`;
  }
  if (!run && !runtime && !step) {
    return null;
  }
  const terminal =
    run?.status === 'cancelled' || (run?.cancel_requested && run?.status === 'succeeded')
      ? '终态 · 已停止'
      : run?.status === 'succeeded'
        ? '终态 · 成功'
        : run?.status === 'failed'
          ? '终态 · 失败'
          : null;
  const settledStep = step && step.includes('正在') ? null : step;
  const bits = [runtime ? `运行时 · ${runtime}` : null, settledStep, terminal].filter(Boolean);
  return bits.length ? bits.join(' · ') : null;
}

/**
 * Ledger terminal status always wins over client stream ``isSubmitting``.
 * Prevents「侧栏失败 / 主区永久正在准备」when the API restarted mid-run.
 */
function downloadableArtifactCount(artifacts: PicoArtifact[]): number {
  return artifacts.filter(
    (a) => !(a.kind === 'doc' && (a.title || '').trim() === '回复摘要'),
  ).length;
}

export function computeRunStatusLabel(
  run: PicoRun | null,
  isSubmitting: boolean,
  artifacts: PicoArtifact[],
  events: PicoRunEvent[] = [],
  options: { eventsStatus?: EventsLoadStatus } = {},
): string | null {
  const eventsStatus = options.eventsStatus ?? 'loaded';
  if (run?.cancel_requested && isActiveRun(run)) {
    return '正在停止';
  }
  // Terminal first — never mask failure/cancel behind local stream flags.
  if (run?.status === 'cancelled' || (run?.cancel_requested && run?.status === 'succeeded')) {
    return '已停止';
  }
  // A succeeded run may still be a pause (wall.stop / spend.stop); wait for
  // its run.status event before claiming success.
  if (run?.status === 'succeeded' && eventsStatus !== 'loaded') {
    return null;
  }
  const pauseCode = pauseCodeForRun(run, events);
  if (pauseCode) {
    const base = `先停在这里 · ${PAUSE_REASON_BY_CODE[pauseCode]}`;
    const artN = downloadableArtifactCount(artifacts);
    return artN > 0 ? `${base} · ${artN} 个可下载文件` : base;
  }
  if (run?.status === 'failed') {
    return friendlyFailureLabel(run, events);
  }
  if (run?.status === 'succeeded') {
    const runtime = runtimeHint(events);
    let base = '已完成';
    if (run.started_at && run.ended_at) {
      const ms = Date.parse(run.ended_at) - Date.parse(run.started_at);
      if (!Number.isNaN(ms) && ms > 0) {
        base = `已完成 ${Math.max(1, Math.round(ms / 1000))}s`;
      }
    }
    const artN = downloadableArtifactCount(artifacts);
    if (artN > 0) {
      base = `${base} · ${artN} 个可下载文件`;
    }
    return runtime ? `${base} · ${runtime}` : base;
  }
  if (liveAskEvent(events) && (isActiveRun(run) || isSubmitting)) {
    return '在等你选';
  }
  if (isSubmitting) {
    return '等待回复';
  }
  if (!run) {
    if (artifacts.length) {
      return '已完成';
    }
    return null;
  }
  if (isActiveRun(run)) {
    const runtime = runtimeHint(events);
    // Durable default: ledger is source of truth after reload / tab close.
    return runtime ? `云端运行中 · ${runtime}` : '云端运行中（关闭页面不中断）';
  }
  return run.status;
}

function pendingForConversation(conversationId: string) {
  const from = sessionStorage.getItem('pico:rebindFrom');
  return from?.startsWith('pending_') && sessionStorage.getItem('pico:rebindTo') === conversationId
    ? from
    : null;
}

async function conversationTasks(conversationId: string) {
  const { tasks } = await listPicoTasks(conversationId);
  const pending = !tasks.length && pendingForConversation(conversationId);
  return pending ? (await listPicoTasks(pending)).tasks : tasks;
}

export function usePicoTaskLedger(
  conversationId: string | undefined | null,
  isSubmitting: boolean,
): PicoLedgerState {
  const [task, setTask] = useState<PicoTask | null>(null);
  const [run, setRun] = useState<PicoRun | null>(null);
  const [events, setEvents] = useState<PicoRunEvent[]>([]);
  const [eventsStatus, setEventsStatus] = useState<EventsLoadStatus>('idle');
  const [eventsError, setEventsError] = useState<string | null>(null);
  const [artifacts, setArtifacts] = useState<PicoArtifact[]>([]);
  const [loading, setLoading] = useState(false);
  const [cancellingTaskId, setCancellingTaskId] = useState<string | null>(null);
  const [rerunningTaskId, setRerunningTaskId] = useState<string | null>(null);
  const [cancelRequestedRunId, setCancelRequestedRunId] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [rerunError, setRerunError] = useState<string | null>(null);
  // pending_* → real conversation rebind failed: the paperclip the teacher
  // attached on /c/new did not follow. Say so instead of swallowing (#985).
  const [rebindError, setRebindError] = useState<string | null>(null);
  const [recovering, setRecovering] = useState(true);
  const [tick, setTick] = useState(0);
  const activeRun = isActiveRun(run);
  const hasRun = Boolean(run);
  const runRef = useRef(run);
  const taskRef = useRef(task);
  const recoveryDeadlineRef = useRef(0);
  const cancelRequestRunIdRef = useRef<string | null>(null);
  const cancelErrorRunIdRef = useRef<string | null>(null);
  const quietRef = useRef({ key: '', at: 0 });
  const eventsStateRef = useRef({ status: 'idle' as EventsLoadStatus, sent: 0, applied: 0 });
  runRef.current = run;
  taskRef.current = task;

  const refresh = useCallback(() => setTick((n) => n + 1), []);
  const beginEventPhase = useCallback((status: 'idle' | 'loading') => {
    eventsStateRef.current = { status, sent: 0, applied: 0 };
    setEventsStatus(status);
    setEventsError(null);
  }, []);
  const resetEvents = useCallback((status: 'idle' | 'loading') => {
    // The result panel treats a fresh empty array as a successful event read.
    setEvents((current) => (current.length ? [] : current));
    beginEventPhase(status);
  }, [beginEventPhase]);
  const retryEvents = useCallback(() => {
    beginEventPhase('loading');
    refresh();
  }, [refresh, beginEventPhase]);
  const verifyContinueRun = useCallback(
    async (runId?: string): Promise<ContinueVerifyResult> => {
      const current = runRef.current;
      if (!current || (runId && current.id !== runId)) {
        return 'stale';
      }
      const result = await verifyLatestRunForContinue(conversationId, current);
      if (runRef.current?.id !== current.id || runRef.current.status !== current.status) {
        return 'stale';
      }
      if (result === 'stale') {
        setTick((n) => n + 1);
      }
      return result;
    },
    [conversationId],
  );
  const cancelRun = useCallback(async (runId?: string) => {
    const currentRun = runRef.current;
    const targetRunId = runId ?? (isActiveRun(currentRun) ? currentRun?.id : undefined);
    const taskId = taskRef.current?.id;
    const isCurrent = () => taskRef.current?.id === taskId;
    // Allow cancel by task when stream is live but run id not yet bound (V-D).
    if (!targetRunId) {
      if (!taskId) {
        setCancelError('停止运行失败：未找到正在运行的任务');
        return;
      }
      setCancellingTaskId(taskId);
      setCancelError(null);
      try {
        const batch = await cancelPicoTaskActiveRuns(taskId);
        if (!isCurrent()) return;
        const resultRun = batch.runs[0] ?? null;
        if (resultRun) {
          runRef.current = resultRun;
          setRun(resultRun);
        }
        setTick((n) => n + 1);
      } catch (e) {
        if (!isCurrent()) return;
        const message = e instanceof Error ? e.message : String(e);
        setCancelError(
          message.includes('401')
            ? '停止运行失败：登录已失效，请刷新页面后重新登录'
            : '停止运行失败，请稍后重试',
        );
      } finally {
        setCancellingTaskId((owner) => owner === taskId ? null : owner);
      }
      return;
    }
    if (currentRun?.id === targetRunId && !isActiveRun(currentRun)) {
      setCancelError('停止运行失败：未找到正在运行的任务');
      return;
    }
    if (
      (currentRun?.id === targetRunId && currentRun.cancel_requested) ||
      cancelRequestRunIdRef.current === targetRunId
    ) {
      return;
    }
    cancelRequestRunIdRef.current = targetRunId;
    cancelErrorRunIdRef.current = null;
    setCancellingTaskId(taskId ?? null);
    setCancelRequestedRunId(targetRunId);
    setCancelError(null);
    try {
      let resultRun: PicoRun | null = null;
      try {
        const result = await cancelPicoRun(targetRunId);
        resultRun = result.run;
      } catch (firstError) {
        if (!isCurrent()) return;
        const message = firstError instanceof Error ? firstError.message : String(firstError);
        if (taskId && (message.includes('409') || message.includes('404'))) {
          const batch = await cancelPicoTaskActiveRuns(taskId);
          resultRun = batch.runs[0] ?? runRef.current;
        } else {
          throw firstError;
        }
      }
      if (!isCurrent()) return;
      if (resultRun) {
        runRef.current = resultRun;
        setRun(resultRun);
      }
      cancelErrorRunIdRef.current = null;
      if (!resultRun || !isActiveRun(resultRun)) {
        cancelRequestRunIdRef.current = null;
        setCancelRequestedRunId(null);
      } else if (!resultRun.cancel_requested) {
        cancelRequestRunIdRef.current = null;
        setCancelRequestedRunId(null);
      }
      setTick((n) => n + 1);
    } catch (e) {
      if (!isCurrent()) return;
      const message = e instanceof Error ? e.message : String(e);
      cancelErrorRunIdRef.current = targetRunId;
      cancelRequestRunIdRef.current = null;
      if (message.includes('401')) {
        setCancelError('停止运行失败：登录已失效，请刷新页面后重新登录');
      } else if (message.includes('403')) {
        setCancelError('停止运行失败：当前账号没有停止权限');
      } else if (message.includes('404')) {
        setCancelError('停止运行失败：运行不存在或无权限');
      } else if (message.includes('409')) {
        setCancelError('停止运行失败：任务已结束，请核对最新状态');
      } else if (message.includes('502') || message.includes('unavailable')) {
        setCancelError('停止运行失败：账本服务暂时不可用，请稍后重试');
      } else {
        setCancelError('停止运行失败，请稍后重试');
      }
      setCancelRequestedRunId(null);
      setTick((n) => n + 1);
    } finally {
      setCancellingTaskId((owner) => owner === taskId ? null : owner);
    }
  }, []);

  useEffect(() => {
    if (!run || !isActiveRun(run)) {
      cancelRequestRunIdRef.current = null;
    } else if (run.cancel_requested) {
      cancelRequestRunIdRef.current = run.id;
    }
    const failedRunId = cancelErrorRunIdRef.current;
    if (
      cancelError &&
      failedRunId &&
      (!run || run.id !== failedRunId || !isActiveRun(run) || Boolean(run.cancel_requested))
    ) {
      cancelErrorRunIdRef.current = null;
      setCancelError(null);
    }
  }, [cancelError, run]);
  const rerunFailedRun = useCallback(
    async (runId?: string) => {
      const current = runRef.current;
      const taskId = taskRef.current?.id;
      const isCurrent = () => taskRef.current?.id === taskId;
      // H8: terminal runs (failed/succeeded/cancelled) may be re-run
      const terminal =
        current &&
        ['failed', 'succeeded', 'cancelled'].includes(current.status || '');
      const targetRunId = runId ?? (terminal ? current.id : undefined);
      if (!targetRunId) {
        setRerunError('重新运行失败：未找到可重跑的任务');
        return;
      }
      setRerunningTaskId(taskId ?? null);
      setRerunError(null);
      try {
        const result = await retryPicoRun(targetRunId);
        if (!isCurrent() || result.run.task_id !== taskId) return;
        runRef.current = result.run;
        setRun(result.run);
        resetEvents('loading');
        setCancelError(null);
        setCancelRequestedRunId(null);
        cancelRequestRunIdRef.current = null;
        setTick((n) => n + 1);
      } catch (e) {
        if (!isCurrent()) return;
        const message = e instanceof Error ? e.message : String(e);
        if (message.includes('401')) {
          setRerunError('重新运行失败：登录已失效，请刷新页面后重新登录');
        } else if (message.includes('404')) {
          setRerunError('重新运行失败：运行不存在或无权限');
        } else if (message.includes('409')) {
          setRerunError('重新运行失败：该任务当前不可重跑，请刷新后再试');
        } else if (message.includes('502') || message.includes('unavailable')) {
          setRerunError('重新运行失败：账本服务暂时不可用，请稍后重试');
        } else {
          setRerunError('重新运行失败，请稍后重试');
        }
      } finally {
        setRerunningTaskId((owner) => owner === taskId ? null : owner);
      }
    },
    [resetEvents],
  );

  // A route change alone cannot claim the paperclip draft. The first
  // submitted message carries its Pico-Convo marker through SSE hydration.
  const [pendingId, setPendingId] = useState<string | null>(null);
  const confirmFirstTurn = useCallback((savedId: string, text: string) => {
    if (savedId !== conversationId || savedId === 'new' || savedId.startsWith('pending_')) return;
    const from = text.match(/【Pico-Convo:(pending_[^】]+)】/)?.[1];
    if (!from) return;
    if (from === peekPendingConvoId()) {
      markPendingRebind(savedId);
    } else if (
      sessionStorage.getItem('pico:rebindFrom') !== from ||
      sessionStorage.getItem('pico:rebindTo') !== savedId
    ) {
      return;
    }
    setPendingId(from);
  }, [conversationId]);

  useEffect(() => {
    if (!conversationId || !pendingId) return;
    let cancelled = false;
    (async () => {
      try {
        const from = pendingForConversation(conversationId);
        if (from) {
          await rebindConversation(from, conversationId);
          if (!cancelled) {
            sessionStorage.removeItem('pico:rebindFrom');
            sessionStorage.removeItem('pico:rebindTo');
            setRebindError(null);
            setTick((n) => n + 1);
          }
        }
        setRebindError(null);
        setPendingId(null);
      } catch {
        if (!cancelled) {
          setRebindError('刚才附的文件没接上这个会话。请重新用回形针传一次，或刷新页面。');
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [conversationId, pendingId]);

  // Reset during render: the new route's children must never commit the previous
  // conversation's run, events or file links, even for the first effect pass.
  if (ledgerConversationId !== conversationId) {
    setLedgerConversationId(conversationId);
    setFileSource(null);
    setPendingId(null);
    setCancellingTaskId(null);
    setRerunningTaskId(null);
    setTask(null);
    setRun(null);
    resetEvents('idle');
    setArtifacts([]);
    setCancelError(null);
    setRerunError(null);
    setRebindError(null);
    setCancelRequestedRunId(null);
  }

  useEffect(() => {
    cancelRequestRunIdRef.current = null;
    cancelErrorRunIdRef.current = null;
    if (!conversationId || conversationId === 'new') {
      recoveryDeadlineRef.current = 0;
      setRecovering(false);
      return;
    }
    recoveryDeadlineRef.current = Date.now() + RECOVERY_WINDOW_MS;
    setRecovering(true);
    const timeout = window.setTimeout(() => {
      recoveryDeadlineRef.current = 0;
      setRecovering(false);
    }, RECOVERY_WINDOW_MS);
    return () => window.clearTimeout(timeout);
  }, [conversationId, resetEvents]);

  useEffect(() => {
    if (!conversationId || conversationId === 'new') {
      setTask(null);
      setRun(null);
      resetEvents('idle');
      setArtifacts([]);
      return;
    }
    let cancelled = false;
    const reportEventsError = (error: unknown) => {
      eventsStateRef.current.status = 'error';
      setEventsStatus('error');
      setEventsError(eventsLoadErrorMessage(error));
    };
    const load = async () => {
      setLoading(true);
      try {
        const tasks = await conversationTasks(conversationId);
        if (cancelled) {
          return;
        }
        if (!tasks.length) {
          // Transient empty list must not drop an active Run we already follow
          // (reload recovery would otherwise fall into the short terminal tail).
          if (!isActiveRun(runRef.current)) {
            setTask(null);
            setRun(null);
            resetEvents('idle');
            setArtifacts([]);
          }
          return;
        }

        const scan = recoveryTaskCandidates(
          tasks,
          taskRef.current?.id ?? null,
          recoveryDeadlineRef.current > Date.now(),
        );
        const entries = await Promise.all(
          scan.map(async (candidate) => ({
            task: candidate,
            runs: (await listPicoTaskRuns(candidate.id)).runs || [],
          })),
        );
        if (cancelled) {
          return;
        }

        const preferred = pickPreferredTaskRuns(entries);
        if (!preferred) {
          if (!isActiveRun(runRef.current)) {
            setTask(null);
            setRun(null);
            resetEvents('idle');
            setArtifacts([]);
          }
          return;
        }

        try {
          const { artifacts: listed = [] } = await listPicoConversationArtifacts(conversationId);
          if (cancelled) return;
          setFileSource({ listed, tasks, current: preferred.task });
          setLoadError(null);
        } catch {
          // Leave the last successful snapshot intact, and keep tracking the live run.
          if (!cancelled) {
            setFileSource({ listed: null, tasks, current: preferred.task });
            setLoadError('会话文件列表刷新失败，请刷新页面重试');
          }
        }
        if (cancelled) {
          return;
        }
        setTask(preferred.task);
        taskRef.current = preferred.task;
        const nextRun = mergePolledRun(runRef.current, preferred.run);
        // A live snapshot cannot confirm a terminal result, even for the same run.
        const previousRun = runRef.current;
        runRef.current = nextRun;
        setRun(nextRun);
        recoveryDeadlineRef.current = 0;
        setRecovering(false);
        if (!nextRun) {
          if (!cancelled) {
            resetEvents('idle');
          }
          return;
        }
        if (previousRun?.id !== nextRun.id) {
          resetEvents('loading');
        } else if (isActiveRun(previousRun) !== isActiveRun(nextRun)) {
          beginEventPhase('loading');
        }
        // A slower-than-poll request is still useful until a later result lands.
        const phase = eventsStateRef.current;
        const request = ++phase.sent;
        const superseded = () => phase !== eventsStateRef.current || request <= phase.applied;
        try {
          const eventsRes = await listPicoRunEvents(nextRun.id);
          if (superseded()) {
            return;
          }
          const currentEvents = eventsRes.events.filter((event) => event.run_id === nextRun.id);
          phase.applied = request;
          setEvents(currentEvents);
          phase.status = 'loaded';
          setEventsStatus('loaded');
          setEventsError(null);
        } catch (error) {
          if (!superseded()) {
            phase.applied = request;
            reportEventsError(error);
          }
        }
      } catch (e) {
        if (!cancelled) {
          if (eventsStateRef.current.status === 'loading' && !isActiveRun(runRef.current)) {
            reportEventsError(e);
            return;
          }
          const msg = e instanceof Error ? e.message : String(e);
          // user-facing short Chinese for common fetch failures
          if (msg.includes('401')) {
            setLoadError('登录已失效，请刷新页面后重新登录');
          } else if (msg.includes('502') || msg.includes('unavailable')) {
            setLoadError('账本服务暂时不可用，请稍后重试');
          } else {
            setLoadError(msg.slice(0, 120));
          }
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, [conversationId, tick, isSubmitting, resetEvents, beginEventPhase]);

  // Live run: poll. Finished chat: short artifact tail. Not 30s of 2s traffic.
  useEffect(() => {
    if (!conversationId || conversationId === 'new') {
      return;
    }
    const mode = ledgerPollMode({
      isSubmitting,
      activeRun,
      recovering,
      hasRun,
    });
    if (mode === 'live' || mode === 'recover') {
      const id = window.setInterval(() => setTick((n) => n + 1), LIVE_POLL_MS);
      return () => window.clearInterval(id);
    }
    let n = 0;
    setTick((t) => t + 1);
    const id = window.setInterval(() => {
      n += 1;
      setTick((t) => t + 1);
      if (n >= TAIL_POLL_TIMES) {
        window.clearInterval(id);
      }
    }, TAIL_POLL_MS);
    return () => window.clearInterval(id);
  }, [isSubmitting, conversationId, activeRun, recovering, hasRun]);

  // When did this browser last see the event list grow? Client clock only:
  // ledger created_at is naive UTC and teachers' clocks drift.
  const lastSeq = events.length ? events[events.length - 1].seq : -1;
  const quietKey = `${run?.id ?? ''}:${lastSeq}`;
  if (quietRef.current.key !== quietKey) {
    quietRef.current = { key: quietKey, at: Date.now() };
  }

  return {
    task,
    run,
    events,
    artifacts,
    statusLabel: computeRunStatusLabel(run, isSubmitting, artifacts, events, { eventsStatus }),
    cloudStatusLabel: computeRunStatusLabel(run, false, artifacts, events, { eventsStatus }),
    continueKind: eventsStatus === 'loaded' ? continueKindForRun(run, events) : null,
    eventsStatus,
    eventsError,
    processHint: composeProcessHint(run, events, Date.now() - quietRef.current.at),
    loading,
    error: rerunError ?? cancelError ?? rebindError ?? loadError,
    refresh,
    retryEvents,
    verifyContinueRun,
    cancelling:
      cancellingTaskId === task?.id ||
      Boolean(run?.cancel_requested && isActiveRun(run)) ||
      Boolean(cancelRequestedRunId && cancelRequestedRunId === run?.id && isActiveRun(run)),
    cancelRun,
    rerunning: rerunningTaskId === task?.id,
    rerunFailedRun,
  };
}
