import { memo } from 'react';
import {
  PicoArtifactLinkProvider,
  usePicoArtifactLinkContext,
} from '~/Providers/PicoArtifactLinkContext';
/**
 * #461 PR-A2: after a run reaches a terminal state, the ledger must refresh
 * artifacts immediately (and on a tight 500 ms poll) so multi-file chips
 * (e.g. C2 5 files) appear without the old 4×1.5 s lag that left "1 file"
 * visible right after completion.
 */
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
    expect(result.current.artifacts).toMatchObject([
      latest,
      { ...notes, inline: '任务详情', byte_size: 12 },
      { id: 'extra' },
    ]);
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
    expect(result.current.artifacts[0]).toMatchObject({ id: 'orig', kind: 'docx' });
    unmount();
  });

  it('keeps all last successful versions on file refresh failure and retries', async () => {
    const old = { id: 'v1', title: '课表.xlsx', kind: 'xlsx' };
    const other = { id: 'doc', title: '教案.docx', kind: 'docx' };
    mockedApi.getPicoTask.mockResolvedValue({ task: terminalTask(), artifacts: [old] });
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({
      artifacts: [{ ...old, id: 'v2' }, other, old],
    });
    const { result } = renderHook(() => usePicoTaskLedger(convId, true));
    await waitFor(() => expect(result.current.artifacts).toHaveLength(2));
    mockedApi.listPicoConversationArtifacts.mockRejectedValue(new Error('unavailable'));
    mockedApi.listPicoRunEvents.mockResolvedValue({ events: [
      { id: 'step', run_id: runId, seq: 1, type: 'agent.step', payload: {} },
    ] });
    await act(async () => result.current.refresh());
    expect(result.current.artifacts.map((a) => a.id)).toEqual(['v2', 'doc']);
    expect(result.current.error).toMatch(/文件.*刷新失败/);
    expect(result.current.events[0].id).toBe('step');

    mockedApi.listPicoConversationArtifacts.mockResolvedValue({
      artifacts: [{ ...old, id: 'v3' }, other],
    });
    await act(async () => result.current.refresh());
    expect(result.current.error).toBeNull();
    expect(result.current.artifacts[0].id).toBe('v3');
  });

  it('restores older originals outside the latest 80 records, including after reload', async () => {
    const current = terminalTask();
    const history = { ...current, id: 'past', latest_run: { id: 'past-run', status: 'succeeded' } };
    const file = { id: 'newest', title: '课表.xlsx', kind: 'xlsx' };
    const early = { id: 'early', title: '教案.docx', kind: 'docx' };
    const recent = Array.from({ length: 80 }, (_, i) => ({
      ...file, id: String(i), kind: i % 2 ? 'xlsx' : 'kb_text',
    }));
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [current, history] });
    mockedApi.getPicoTask.mockImplementation(async (id) => id === current.id
      ? { task: current, artifacts: recent }
      : { task: history, artifacts: [
          { ...early, kind: 'edu_excerpt', id: 'excerpt' }, early,
          { ...early, id: 'old' }, { ...file, id: 'old-sheet' },
        ] });
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: recent });
    for (let i = 0; i < 2; i++) {
      const { result, unmount } = renderHook(() => usePicoTaskLedger(convId, true));
      await waitFor(() => expect(result.current.run?.id).toBe(runId));
      await act(async () => result.current.refresh());
      expect(result.current.artifacts.map((a) => a.id)).toEqual(['1', 'early']);
      expect(result.current.byFilename.get('教案.docx')?.id).toBe('early');
      unmount();
    }
    expect(mockedApi.getPicoTask.mock.calls.filter(([id]) => id === history.id)).toHaveLength(2);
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

  it.each(['retry', 'cancel'])('ignores a late %s from a previous conversation', async (action) => {
    const running = { ...terminalRun(), status: 'running' };
    if (action === 'cancel') {
      mockedApi.listPicoTaskRuns.mockResolvedValue({ runs: [running] });
    }
    let finish!: () => void;
    const delayed = new Promise<{ run: picoApi.PicoRun; retried_from_run_id: string }>((resolve) => {
      finish = () => resolve({ run: { ...running, id: 'late' }, retried_from_run_id: runId });
    });
    mockedApi.retryPicoRun.mockReturnValue(delayed);
    mockedApi.cancelPicoRun.mockReturnValue(delayed);
    const { result, rerender } = renderHook((id) => usePicoTaskLedger(id, true), {
      initialProps: convId,
    });
    await waitFor(() => expect(result.current.run?.id).toBe(runId));
    act(() => {
      void (action === 'retry' ? result.current.rerunFailedRun() : result.current.cancelRun());
    });
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [] });
    rerender('other');
    await act(async () => finish());
    expect(result.current.run).toBeNull();
    expect(result.current.byFilename.size).toBe(0);
  });

  it.each([false, true])('uses version order across tasks beyond the window (restored: %s)', async (restored) => {
    const current = terminalTask();
    const older = { ...current, id: 'older' };
    const sheet = { id: 'v1', run_id: runId, title: '表.xlsx', kind: 'xlsx', created_at: '2026-12-01T09:00:00' };
    const revised = { ...sheet, id: 'v2', run_id: 'past-run', created_at: '2026-12-02T09:00:00' };
    mockedApi.listPicoRunEvents.mockImplementation(async (id) => ({
      events: restored && id === 'past-run' ? [{
        id: 'select', run_id: id, seq: 3, type: 'artifact.selected',
        payload: { artifact_id: 'v2' }, created_at: '2026-12-02T12:00:00',
      }] : [],
    }));
    if (restored) {
      revised.created_at = '2026-11-30T09:00:00';
    }
    const recent = Array.from({ length: 80 }, (_, i) => ({
      id: 'recent-' + i, title: '报告.md', kind: 'md', created_at: '2026-12-03T09:00:00',
    }));
    mockedApi.listPicoTasks.mockResolvedValue({ tasks: [current, older] });
    mockedApi.getPicoTask.mockImplementation(async (id) => id === current.id
      ? { task: current, artifacts: [...recent, sheet] }
      : { task: older, artifacts: [revised] });
    mockedApi.listPicoConversationArtifacts.mockResolvedValue({ artifacts: recent });
    const { result } = renderHook(() => usePicoTaskLedger(convId, true));
    await waitFor(() => expect(result.current.run?.id).toBe(runId));
    expect(result.current.byFilename.get('表.xlsx')?.id).toBe('v2');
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
