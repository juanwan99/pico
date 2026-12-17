/**
 * #461 PR-A2: after a run reaches a terminal state, the ledger must refresh
 * artifacts immediately (and on a tight 500 ms poll) so multi-file chips
 * (e.g. C2 5 files) appear without the old 4×1.5 s lag that left "1 file"
 * visible right after completion.
 */
import { memo } from 'react';
import {
  PicoArtifactLinkProvider,
  usePicoArtifactLinkContext,
} from '~/Providers/PicoArtifactLinkContext';
import { render, renderHook, act, waitFor } from '@testing-library/react';
import { ledgerPollMode, usePicoTaskLedger } from '~/hooks/Pico/usePicoTaskLedger';
import * as picoApi from '~/data-provider/pico/api';

jest.mock('~/data-provider/pico/api', () => ({
  listPicoTasks: jest.fn(),
  getPicoTask: jest.fn(),
  listPicoConversationArtifacts: jest.fn(),
  listPicoTaskRuns: jest.fn(),
  listPicoRunEvents: jest.fn(),
  cancelPicoRun: jest.fn(),
  cancelPicoTaskActiveRuns: jest.fn(),
  retryPicoRun: jest.fn(),
  rebindConversation: jest.fn(),
}));

const mockedApi = picoApi as jest.Mocked<typeof picoApi>;

const convId = 'conv-123';
const taskId = 'task-456';
const runId = 'run-789';

function terminalTask() {
  return {
    id: taskId,
    school_id: 's1',
    membership_id: 'm1',
    title: 'test task',
    conversation_id: convId,
    created_at: '2026-08-11T00:00:00Z',
  };
}

function terminalRun(status: 'succeeded' | 'failed' = 'succeeded') {
  return {
    id: runId,
    task_id: taskId,
    status,
    model: 'pico-agent',
    prompt: 'test',
    error: null,
    cancel_requested: false,
  };
}

function setupDefaults() {
  mockedApi.listPicoTasks.mockResolvedValue({ tasks: [terminalTask()] });
  mockedApi.listPicoTaskRuns.mockResolvedValue({ runs: [terminalRun()] });
  mockedApi.getPicoTask.mockResolvedValue({
    task: terminalTask(),
    artifacts: [
      { id: 'a1', kind: 'doc', title: '项目一页纸.md', user_label: '项目一页纸.md', run_id: runId },
      { id: 'a2', kind: 'csv', title: '里程碑.csv', user_label: '里程碑.csv', run_id: runId },
      { id: 'a3', kind: 'doc', title: '风险清单.md', user_label: '风险清单.md', run_id: runId },
      { id: 'a4', kind: 'doc', title: '周报模板.md', user_label: '周报模板.md', run_id: runId },
      { id: 'a5', kind: 'txt', title: '给老板的3句口头汇报.txt', user_label: '给老板的3句口头汇报.txt', run_id: runId },
    ],
  });
  mockedApi.listPicoRunEvents.mockResolvedValue({ events: [] });
  mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: [] });
}

describe('ledgerPollMode', () => {
  it('polls only while submitting or the run is live', () => {
    expect(
      ledgerPollMode({ isSubmitting: true, activeRun: false, recovering: false, hasRun: false }),
    ).toBe('live');
    expect(
      ledgerPollMode({ isSubmitting: false, activeRun: true, recovering: false, hasRun: true }),
    ).toBe('live');
  });

  it('does not 2s-poll a finished chat during the recovery window', () => {
    expect(
      ledgerPollMode({ isSubmitting: false, activeRun: false, recovering: true, hasRun: true }),
    ).toBe('tail');
  });

  it('recovers only when the ledger has not bound a run yet', () => {
    expect(
      ledgerPollMode({ isSubmitting: false, activeRun: false, recovering: true, hasRun: false }),
    ).toBe('recover');
  });
});

describe('usePicoTaskLedger — terminal artifacts refresh (#461 PR-A2)', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    sessionStorage.clear();
    mockedApi.rebindConversation.mockResolvedValue({ updated: 0, from: '', to: '' });
    setupDefaults();
  });

  afterEach(() => {
    jest.useRealTimers();
  });

  /**
   * PR-A2 makes the ledger refresh artifacts immediately after a terminal run
   * (plus a tight 500 ms poll) so multi-file chips render without the old
   * 4×1.5 s lag. This test uses real timers because React 18 + jest fake
   * timers do not reliably drive the hook's interval scheduler.
   */
  it('refreshes all artifacts shortly after a terminal run (real timers)', async () => {
    jest.useRealTimers();
    const { result } = renderHook(() => usePicoTaskLedger(convId, false));
    // initial load
    await act(async () => {
      await new Promise((r) => setTimeout(r, 150));
    });
    expect(result.current.artifacts).toHaveLength(5);

    const afterLoad = mockedApi.getPicoTask.mock.calls.length;
    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600));
    });
    expect(result.current.artifacts).toHaveLength(5);
    expect(result.current.run?.status).toBe('succeeded');
    const afterTail = mockedApi.getPicoTask.mock.calls.length;
    expect(afterTail).toBeGreaterThan(afterLoad);
    await act(async () => {
      await new Promise((r) => setTimeout(r, 2500));
    });
    expect(mockedApi.getPicoTask.mock.calls.length).toBe(afterTail);
  }, 15_000);

  it('links both classes after the conversation window truncates the first 45 reports', async () => {
    const current = terminalTask();
    const past = { ...current, id: 'first' };
    const reports = (className: string) => Array.from({ length: 45 }, (_, i) => ({
      id: className + i, title: className + i + '评语.docx', kind: 'docx',
    }));
    const first = reports('甲班');
    const second = reports('乙班');
    const listed = [...second, ...first.slice(0, 35)];
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [current, past] });
    mockedApi.listPicoTaskRuns.mockImplementation(async (id) => ({
      runs: id === current.id ? [terminalRun()] : [],
    }));
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: listed });
    mockedApi.getPicoTask.mockImplementation(async (id) => id === current.id
      ? { task: current, artifacts: second }
      : { task: past, artifacts: [
          { ...first[44], id: 'excerpt', kind: 'edu_excerpt' },
          ...first, { ...second[0], id: 'older' }, { ...first[44], id: 'old' },
          { id: 'plan', title: '计划.md', kind: 'plan' },
        ] });
    for (let i = 0; i < 2; i++) {
      const { result, unmount } = renderHook(() => usePicoTaskLedger(convId, false));
      await waitFor(() => expect(result.current.byFilename.size).toBe(90));
      expect(result.current.artifacts.map((f) => f.id)).toEqual(listed.map((f) => f.id));
      for (const file of [...first, ...second]) {
        expect(result.current.byFilename.get(file.title)?.id).toBe(file.id);
      }
      const links = result.current.byFilename;
      await act(async () => result.current.refresh());
      expect(result.current.byFilename).toBe(links);
      unmount();
    }
    expect(mockedApi.getPicoTask.mock.calls.filter(([id]) => id === past.id)).toHaveLength(2);
  });

  it.each([false, true])('links the rerun beyond 80 files after reload (v2 active=%s)', async (active) => {
    const current = terminalTask();
    const later = { ...current, id: 'later', created_at: '2026-08-10T00:00:00Z' };
    const first = { ...current, id: 'first', created_at: '2026-08-09T00:00:00Z' };
    const reports = Array.from({ length: 81 }, (_, i) => ({
      id: 'report-' + i,
      title: i + '评语.docx',
      kind: 'docx',
      created_at: '2026-08-11T01:00:00Z',
    }));
    const sheet = { title: '课表.xlsx', kind: 'xlsx' };
    const v1 = { ...sheet, id: 'v1', created_at: first.created_at };
    const v2 = { ...sheet, id: 'v2', created_at: later.created_at };
    const v3 = { ...sheet, id: 'rerun', created_at: '2026-08-10T12:00:00Z' };
    const tasks = [
      { task: current, artifacts: reports },
      { task: later, artifacts: [v2] },
      { task: first, artifacts: [v3, v1] },
    ];
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: tasks.map(({ task }) => task) });
    mockedApi.listPicoTaskRuns.mockImplementation(async (id) => ({
      runs: [{
        ...terminalRun(),
        task_id: id,
        id: 'run-' + id,
        status: active && id === later.id ? 'running' : 'succeeded',
      }],
    }));
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: reports.slice(0, 80) });
    mockedApi.getPicoTask.mockImplementation(async (id) => tasks.find(({ task }) => task.id === id)!);

    for (let i = 0; i < 2; i++) {
      const { result, unmount } = renderHook(() => usePicoTaskLedger(convId, false));
      await waitFor(() => expect(result.current.byFilename.size).toBe(82));
      expect(result.current.byFilename.get(sheet.title)?.id).toBe(v3.id);
      expect(result.current.artifacts).toEqual(active ? [v2, ...reports.slice(0, 80)] : reports);
      await act(async () => result.current.refresh());
      expect(result.current.byFilename.get(sheet.title)?.id).toBe(v3.id);
      unmount();
    }
  });

  it('uses the last selection across tasks outside the 80-file window after reload', async () => {
    const current = terminalTask();
    const a = { ...current, id: 'task-a' };
    const b = { ...current, id: 'task-b' };
    const sheet = { title: '课表.xlsx', kind: 'xlsx' };
    const original = { ...sheet, id: 'a', run_id: 'run-a', created_at: '2026-08-09T09:00:00' };
    const revision = { ...sheet, id: 'b', run_id: 'run-b', created_at: '2026-08-09T11:00:00' };
    const reports = Array.from({ length: 80 }, (_, i) => ({
      id: 'report-' + i, title: i + '评语.docx', kind: 'docx', run_id: runId,
      created_at: '2026-08-10T01:00:00',
    }));
    const tasks = [
      { task: current, artifacts: reports },
      { task: b, artifacts: [revision] },
      { task: a, artifacts: [original] },
    ];
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: tasks.map(({ task }) => task) });
    mockedApi.listPicoTaskRuns.mockImplementation(async (id) => ({
      runs: id === current.id ? [terminalRun()] : [],
    }));
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: reports });
    mockedApi.getPicoTask.mockImplementation(async (id) => tasks.find(({ task }) => task.id === id)!);
    mockedApi.listPicoRunEvents.mockImplementation(async (id) => ({
      events: id === original.run_id ? ['10', '12'].map((hour, i) => ({
        id: 'select-' + i, run_id: id, seq: i + 1, type: 'artifact.selected',
        payload: { artifact_id: original.id }, created_at: '2026-08-09T' + hour + ':00:00',
      })) : [],
    }));

    for (let i = 0; i < 2; i++) {
      const { result, unmount } = renderHook(() => usePicoTaskLedger(convId, false));
      await waitFor(() => expect(result.current.byFilename.size).toBe(81));
      expect(result.current.byFilename.get(sheet.title)).toEqual(original);
      await act(async () => result.current.refresh());
      expect(result.current.byFilename.get(sheet.title)).toEqual(original);
      expect(result.current.artifacts).toEqual(reports);
      unmount();
    }
    for (const file of [original, revision]) {
      expect(mockedApi.listPicoRunEvents.mock.calls.filter(([id]) => id === file.run_id)).toHaveLength(2);
    }
  });

  it('keeps conversation version order while tracking an older active task', async () => {
    const old = { id: 'v1', title: '教案.docx', kind: 'docx', run_id: runId };
    const notes = { id: 'notes', title: '笔记.md', kind: 'markdown' };
    const latest = { ...old, id: 'v3', run_id: 'new-run' };
    const current = terminalTask();
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [{ ...current, id: 'new' }, current] });
    mockedApi.listPicoTaskRuns.mockImplementation(async (id) => ({
      runs: id === taskId
        ? [{ ...terminalRun(), status: 'running' }]
        : [{ ...terminalRun(), id: 'new-run', task_id: 'new' }],
    }));
    mockedApi.getPicoTask.mockResolvedValue({
      task: current,
      artifacts: [old, { ...notes, inline: '任务详情' }, { ...notes, id: 'extra', title: '附录.md' }],
    });
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({
      artifacts: [latest, { ...notes, byte_size: 12 }, { ...old, id: 'v2' }, old],
    });

    const { result } = renderHook(() => usePicoTaskLedger(convId, false));
    await waitFor(() => expect(result.current.run?.id).toBe(runId));
    await waitFor(() => expect(result.current.artifacts).toHaveLength(3));
    expect(result.current.artifacts).toMatchObject([
      old,
      { ...notes, inline: '任务详情', byte_size: 12 },
      { id: 'extra' },
    ]);
    expect(result.current.byFilename.get(latest.title)?.id).toBe('v3');
  });

  it('keeps the original upload when derived kb_text/edu_excerpt share its filename', async () => {
    const shared = [
      { id: 'kb', kind: 'kb_text', title: '教案.docx', user_label: '教案.docx', run_id: runId },
      { id: 'excerpt', kind: 'edu_excerpt', title: '教案.docx', user_label: '教案.docx', run_id: runId },
      { id: 'orig', kind: 'docx', title: '教案.docx', user_label: '教案.docx', run_id: runId },
    ];
    mockedApi.getPicoTask.mockResolvedValue({ task: terminalTask(), artifacts: shared });
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: shared });

    const { result, unmount } = renderHook(() => usePicoTaskLedger(convId, false));
    await waitFor(() => expect(result.current.artifacts).toHaveLength(1));
    expect(result.current.artifacts[0]).toMatchObject(shared[0]);
    expect(result.current.byFilename.get('教案.docx')).toMatchObject(shared[2]);
    unmount();
  });

  it('counts the new plan and both derived files without making them links', async () => {
    const plan = { id: 'plan', title: '计划.md', kind: 'plan', run_id: runId };
    const files = [
      plan,
      { id: 'text', title: '资料.pdf', kind: 'kb_text', run_id: runId },
      { id: 'excerpt', title: '摘要.json', kind: 'edu_excerpt', run_id: runId },
    ];
    mockedApi.getPicoTask.mockResolvedValue({ task: terminalTask(), artifacts: files });
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({
      artifacts: [...files, { ...plan, id: 'old', kind: 'md', run_id: 'past' }],
    });
    const { result } = renderHook(() => usePicoTaskLedger(convId, false));
    await waitFor(() => expect(result.current.statusLabel).toContain('3 个可下载文件'));
    expect(result.current.artifacts).toEqual(files);
    expect(result.current.byFilename.size).toBe(0);
  });

  it('only rerenders stored links when a linkable filename or its version changes', async () => {
    const seen = jest.fn();
    const Reply = memo(function Reply() {
      seen(usePicoArtifactLinkContext()?.findArtifact('课表.xlsx')?.id);
      return null;
    });
    let version = 'v1';
    mockedApi.getPicoTask.mockImplementation(async () => ({
      task: terminalTask(),
      artifacts: [
        { id: version, title: '课表.xlsx', kind: 'xlsx' },
        { id: 'plan-' + mockedApi.getPicoTask.mock.calls.length, title: '计划.md', kind: 'plan' },
      ],
    }));
    let refresh!: () => void;
    function Chat() {
      const ledger = usePicoTaskLedger(convId, true);
      refresh = ledger.refresh;
      return (
        <PicoArtifactLinkProvider byFilename={ledger.byFilename}>
          <Reply />
        </PicoArtifactLinkProvider>
      );
    }
    render(<Chat />);
    await waitFor(() => expect(seen).toHaveBeenLastCalledWith('v1'));
    seen.mockClear();
    await act(async () => refresh());
    expect(seen).not.toHaveBeenCalled();
    version = 'v2';
    await act(async () => refresh());
    expect(seen).toHaveBeenCalledTimes(1);
    expect(seen).toHaveBeenLastCalledWith('v2');
  });

  it('keeps the empty link map stable on an empty chat poll', async () => {
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [] });
    const { result } = renderHook(() => usePicoTaskLedger(convId, true));
    await waitFor(() => expect(result.current.loading).toBe(false));
    const before = result.current.byFilename;
    await act(async () => result.current.refresh());
    expect(result.current.byFilename).toBe(before);
  });

  it('isolates simultaneous teachers and starts empty after signing in again', async () => {
    mockedApi.listPicoTasks.mockImplementation(async (id) => ({
      tasks: id === convId ? [terminalTask()] : [],
    }));
    const first = renderHook(() => usePicoTaskLedger(convId, true));
    await waitFor(() => expect(first.result.current.byFilename.size).toBe(5));
    const second = renderHook(() => usePicoTaskLedger('other', true));
    await waitFor(() => expect(second.result.current.loading).toBe(false));
    expect(second.result.current.byFilename.size).toBe(0);
    first.unmount();
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [] });
    const signedInAgain = renderHook(() => usePicoTaskLedger(convId, true));
    await waitFor(() => expect(signedInAgain.result.current.loading).toBe(false));
    expect(signedInAgain.result.current.byFilename.size).toBe(0);
  });
});
