import { act, renderHook, waitFor } from '@testing-library/react';
import {
  cancelPicoRun,
  getPicoTask,
  listPicoConversationArtifacts,
  listPicoRunEvents,
  listPicoTaskRuns,
  listPicoTasks,
  rebindConversation,
  retryPicoRun,
} from '~/data-provider/pico/api';
import {
  composeProcessHint,
  computeRunStatusLabel,
  continueKindForRun,
  elapsedStartAtMsFor,
  friendlyFailureLabel,
  lastProcessStep,
  mapRawRunErrorToUserMessage,
  mergePolledRun,
  nextClockSkewMs,
  pauseCodeForRun,
  pickPreferredRun,
  pickPreferredTaskRuns,
  recoveryTaskCandidates,
  stepCountLabel,
  usePicoTaskLedger,
  verifyLatestRunForContinue,
} from './usePicoTaskLedger';

jest.mock('~/data-provider/pico/api', () => ({
  cancelPicoRun: jest.fn(),
  getPicoTask: jest.fn(),
  listPicoConversationArtifacts: jest.fn(),
  listPicoRunEvents: jest.fn(),
  listPicoTaskRuns: jest.fn(),
  listPicoTasks: jest.fn(),
  rebindConversation: jest.fn(),
  retryPicoRun: jest.fn(),
}));

const mockedListTasks = jest.mocked(listPicoTasks);
const mockedGetTask = jest.mocked(getPicoTask);
const mockedListConvoArts = jest.mocked(listPicoConversationArtifacts);
const mockedListRuns = jest.mocked(listPicoTaskRuns);
const mockedListEvents = jest.mocked(listPicoRunEvents);
const mockedCancelRun = jest.mocked(cancelPicoRun);
const mockedRetryRun = jest.mocked(retryPicoRun);

describe('workbench Chinese progress (T-AGENT-FACE-V1)', () => {
  it('labels generate_docx_document as 正在写 Word', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'tool.call',
          payload: { tool: 'generate_docx_document' },
        },
      ]),
    ).toBe('正在写 Word');
  });

  it('shows tool.drafting while long tool arguments stream', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'agent.step',
          payload: { step: 3, phase: 'model' },
        },
        {
          id: 'e2',
          run_id: 'r1',
          seq: 2,
          type: 'tool.drafting',
          payload: { tool: 'write', chars: 12400, step_line: '正在写文件（已写 12 KB）' },
        },
      ]),
    ).toBe('正在写文件（已写 12 KB）');
  });

  it('falls back to 正在调工具 for unknown tools', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'tool.call',
          payload: { tool: 'calculator' },
        },
      ]),
    ).toBe('正在调工具');
  });

  it('does not keep 正在 on a succeeded run', () => {
    const hint = composeProcessHint({ id: 'r1', task_id: 't1', status: 'succeeded' }, [
      {
        id: 'e1',
        run_id: 'r1',
        seq: 1,
        type: 'tool.call',
        payload: { tool: 'generate_docx_document' },
      },
    ]);
    expect(hint).not.toMatch(/正在/);
    expect(hint).toMatch(/成功/);
  });

  it('labels compaction.begin as 在整理上文', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'compaction.begin',
          payload: { text: '在整理上文', source: 'true-pi' },
        },
      ]),
    ).toBe('在整理上文');
  });

  it('keeps parked ask_user as 在等你选 even if a later tool.call exists', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'ui.prompt.begin',
          payload: { text: '在等你选', options: ['A', 'B'] },
        },
        {
          id: 'e2',
          run_id: 'r1',
          seq: 2,
          type: 'tool.call',
          payload: { tool: 'ask_user' },
        },
      ]),
    ).toBe('在等你选');
  });

  it('keeps 等待回复 while the local stream is open and shows cloud running after it closes', () => {
    const running = { id: 'r2', task_id: 't1', status: 'running' } as const;
    expect(computeRunStatusLabel(null, true, [])).toBe('等待回复');
    expect(computeRunStatusLabel(running, true, [])).toBe('等待回复');
    expect(computeRunStatusLabel(running, false, [])).toBe('云端运行中（关闭页面不中断）');
  });

  it('labels an active run parked on ask_user, not 云端继续中', () => {
    const events = [
      {
        id: 'e1',
        run_id: 'r1',
        seq: 1,
        type: 'ui.prompt.begin',
        payload: { text: '在线数据提交到哪里?', options: ['HTTPS', '暂无'] },
      },
    ];
    expect(composeProcessHint({ id: 'r1', task_id: 't1', status: 'running' }, events)).toBe(
      '在等你选',
    );
    expect(
      computeRunStatusLabel({ id: 'r1', task_id: 't1', status: 'running' }, true, [], events),
    ).toBe('在等你选');
    expect(
      computeRunStatusLabel({ id: 'r1', task_id: 't1', status: 'succeeded' }, true, [], events),
    ).toBe('已完成');
  });

  it('says 已完成 · 用时 … in naive-UTC, not the browser zone (#1967)', () => {
    const run = {
      id: 'r1',
      task_id: 't1',
      status: 'succeeded',
      started_at: '2026-12-14T06:00:00',
      ended_at: '2026-12-14T09:02:00',
    };
    expect(computeRunStatusLabel(run, false, [])).toBe('已完成 · 用时 3 小时 2 分');
  });

  it('labels compaction.end as 已压缩 and ui.prompt as 在等你选', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'compaction.end',
          payload: { text: '已压缩', source: 'true-pi' },
        },
      ]),
    ).toBe('已压缩');
    expect(
      lastProcessStep([
        {
          id: 'e2',
          run_id: 'r1',
          seq: 2,
          type: 'ui.prompt.begin',
          payload: { text: '在等你选', source: 'true-pi' },
        },
      ]),
    ).toBe('在等你选');
  });

  it('labels run.resume with its own text, not a generic 正在重试 (pico#1320)', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'run.resume',
          payload: { attempt: 1, text: '正在重试（第 1 次）', source: 'true-pi' },
        },
      ]),
    ).toBe('正在重试（第 1 次）');
    expect(
      lastProcessStep([
        {
          id: 'e2',
          run_id: 'r1',
          seq: 1,
          type: 'run.resume',
          payload: { attempt: 1, source: 'true-pi' },
        },
      ]),
    ).toBe('正在重试');
  });

  it('does not paint cancel_requested succeeded as 成功', () => {
    const hint = composeProcessHint(
      { id: 'r1', task_id: 't1', status: 'succeeded', cancel_requested: true },
      [],
    );
    expect(hint).toMatch(/已停止/);
    expect(hint).not.toMatch(/成功/);
  });

  it('shows Chinese image failure on the process strip while running', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'tool.result',
          payload: {
            tool: 'generate_image',
            ok: false,
            user_message: '出图服务未配置。请管理员在主机写入密钥后重试，不能编造图片。',
          },
        },
      ]),
    ).toMatch(/不能编造/);
  });
});

describe('search process copy (#537)', () => {
  it('labels an in-flight web_search as 正在检索', () => {
    expect(
      lastProcessStep([
        {
          id: 'e1',
          run_id: 'r1',
          seq: 1,
          type: 'tool.call',
          payload: { tool: 'web_search' },
        },
      ]),
    ).toBe('正在检索');
  });

  it('labels search.sources with a count even after later agent.step', () => {
    expect(
      lastProcessStep([
        {
          id: 'e2',
          run_id: 'r1',
          seq: 2,
          type: 'search.sources',
          payload: {
            tool: 'web_search',
            honest_miss: false,
            sources: [{ url: 'https://www.gov.cn/a' }],
          },
        },
        {
          id: 'e3',
          run_id: 'r1',
          seq: 3,
          type: 'agent.step',
          payload: { step: 2, phase: 'turn_end' },
        },
      ]),
    ).toBe('已检索 1 条来源');
  });
});

describe('failure / restart status labels (#443)', () => {
  it('maps raw owner-lost error to human Chinese with rerun CTA', () => {
    const msg = mapRawRunErrorToUserMessage('run owner was lost during API restart');
    expect(msg).toMatch(/重启|维护/);
    expect(msg).toMatch(/重新运行/);
    expect(msg.toLowerCase()).not.toContain('owner was lost');
  });

  it('prefers event user_message over raw English error', () => {
    const label = friendlyFailureLabel(
      { id: 'r1', task_id: 't1', status: 'failed', error: 'run owner was lost during API restart' },
      [
        {
          id: 'e1',
          run_id: 'r1',
          type: 'run.status',
          payload: {
            status: 'failed',
            user_message: '服务维护或重启导致本次任务中断。请点「重新运行」继续',
          },
        } as never,
      ],
    );
    expect(label.startsWith('失败：')).toBe(true);
    expect(label).toContain('重新运行');
    expect(label.toLowerCase()).not.toContain('owner was lost');
  });

  it('terminal failed wins over isSubmitting (no permanent 等待/准备)', () => {
    const label = computeRunStatusLabel(
      { id: 'r1', task_id: 't1', status: 'failed', error: 'run owner was lost during API restart' },
      true,
      [],
      [],
    );
    expect(label?.startsWith('失败：')).toBe(true);
    expect(label).not.toContain('等待');
  });

  it('terminal cancelled wins over isSubmitting', () => {
    const label = computeRunStatusLabel(
      { id: 'r1', task_id: 't1', status: 'cancelled' },
      true,
      [],
      [],
    );
    expect(label).toBe('已停止');
  });
});

describe('pickPreferredRun / pickPreferredTaskRuns', () => {
  it('does not regress an acknowledged stop when an older poll arrives', () => {
    const cancelled = { id: 'run-1', task_id: 'task-1', status: 'cancelled' };
    expect(mergePolledRun(cancelled, { id: 'run-1', task_id: 'task-1', status: 'running' })).toBe(
      cancelled,
    );

    const stopping = {
      id: 'run-2',
      task_id: 'task-1',
      status: 'running',
      cancel_requested: true,
    };
    expect(
      mergePolledRun(stopping, {
        id: 'run-2',
        task_id: 'task-1',
        status: 'running',
        cancel_requested: false,
      }),
    ).toBe(stopping);
  });

  it('prefers an active run over a newer terminal run on the same task', () => {
    const preferred = pickPreferredRun([
      { id: 'run-new', task_id: 't1', status: 'succeeded' },
      { id: 'run-old-active', task_id: 't1', status: 'running' },
    ]);
    expect(preferred?.id).toBe('run-old-active');
  });

  it('prefers a task that still has an active run over a newer terminal task', () => {
    const preferred = pickPreferredTaskRuns([
      {
        task: { id: 'task-new', title: 'newer terminal' },
        runs: [{ id: 'run-new', task_id: 'task-new', status: 'succeeded' }],
      },
      {
        task: { id: 'task-old', title: 'older active' },
        runs: [{ id: 'run-old', task_id: 'task-old', status: 'running' }],
      },
    ]);
    expect(preferred?.task.id).toBe('task-old');
    expect(preferred?.run?.id).toBe('run-old');
  });

  it('scans every task during reload recovery and keeps the tracked task afterward', () => {
    const tasks = Array.from({ length: 6 }, (_value, index) => ({
      id: `task-${index + 1}`,
      title: `task ${index + 1}`,
    }));

    expect(recoveryTaskCandidates(tasks, null, true)).toHaveLength(6);
    expect(recoveryTaskCandidates(tasks, 'task-6', false).map((task) => task.id)).toEqual([
      'task-1',
      'task-2',
      'task-3',
      'task-4',
      'task-5',
      'task-6',
    ]);
  });
});

describe('usePicoTaskLedger', () => {
  beforeEach(() => {
    jest.resetAllMocks();
    sessionStorage.clear();
    mockedListConvoArts.mockResolvedValue({ artifacts: [] });
  });

  it('loads the selected historical conversation run and its timeline', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-history', title: '历史任务', conversation_id: 'conversation-history' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-history', title: '历史任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-history', task_id: 'task-history', status: 'succeeded' }],
    });
    mockedListEvents.mockResolvedValue({
      events: [
        {
          id: 'event-history',
          run_id: 'run-history',
          seq: 1,
          type: 'skill.snapshot',
          payload: { id: 'research' },
        },
      ],
    });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-history', false));

    await waitFor(() => expect(result.current.run?.id).toBe('run-history'));
    expect(mockedListTasks).toHaveBeenCalledWith('conversation-history');
    expect(mockedListEvents).toHaveBeenCalledWith('run-history');
    expect(result.current.events).toHaveLength(1);
    unmount();
  });

  it('keeps an empty historical timeline as an empty state', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-empty', title: '无步骤任务' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-empty', title: '无步骤任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-empty', task_id: 'task-empty', status: 'succeeded' }],
    });
    mockedListEvents.mockResolvedValue({ events: [] });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-empty', false));

    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.events).toEqual([]);
    unmount();
  });

  it('keeps polling an active ledger run after a historical page reload', async () => {
    jest.useFakeTimers();
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-active', title: '长任务', conversation_id: 'conversation-active' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-active', title: '长任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-active', task_id: 'task-active', status: 'running' }],
    });
    mockedListEvents.mockResolvedValue({ events: [] });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-active', false));

    try {
      await waitFor(() => expect(result.current.run?.status).toBe('running'));
      expect(mockedListRuns).toHaveBeenCalledTimes(1);

      for (let tick = 0; tick < 5; tick += 1) {
        await act(async () => {
          jest.advanceTimersByTime(2000);
        });
        await waitFor(() => expect(mockedListRuns).toHaveBeenCalledTimes(tick + 2));
      }
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  it('walks the clock off server_now, immune to a skewed local clock, stable through jitter (#1967)', async () => {
    jest.useFakeTimers();
    // Teacher's clock reads 10min fast; the run truly started 10min before server "now".
    jest.setSystemTime(new Date('2026-12-14T10:10:00Z'));
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-clock', title: '长任务', conversation_id: 'conversation-clock' }],
    });
    mockedGetTask.mockResolvedValue({ task: { id: 'task-clock', title: '长任务' }, artifacts: [] });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-clock', task_id: 'task-clock', status: 'running', started_at: '2026-12-14T09:50:00' }],
    });
    mockedListEvents.mockResolvedValue({ events: [], server_now: '2026-12-14T10:00:00' });
    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-clock', false));
    try {
      await waitFor(() => expect(result.current.elapsedStartAtMs).not.toBeNull());
      expect(Math.abs(Date.now() - result.current.elapsedStartAtMs! - 10 * 60_000)).toBeLessThan(2000);
      const firstStart = result.current.elapsedStartAtMs;
      mockedListEvents.mockResolvedValue({ events: [], server_now: '2026-12-14T10:00:01' });
      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListEvents.mock.calls.length).toBeGreaterThanOrEqual(2));
      expect(result.current.elapsedStartAtMs).toBe(firstStart);
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  it('keeps the reload recovery window open until a delayed active task appears', async () => {
    jest.useFakeTimers();
    mockedListTasks
      .mockResolvedValueOnce({ tasks: [] })
      .mockResolvedValueOnce({ tasks: [] })
      .mockResolvedValueOnce({ tasks: [] })
      .mockResolvedValueOnce({ tasks: [] })
      .mockResolvedValueOnce({ tasks: [] })
      .mockResolvedValue({
        tasks: [{ id: 'task-delayed', title: '延迟任务' }],
      });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-delayed', title: '延迟任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-delayed', task_id: 'task-delayed', status: 'running' }],
    });
    mockedListEvents.mockResolvedValue({ events: [] });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-delayed', false));

    try {
      for (let attempt = 0; attempt < 5; attempt += 1) {
        await act(async () => {
          jest.advanceTimersByTime(2000);
        });
      }
      await waitFor(() => expect(result.current.run?.id).toBe('run-delayed'));
      expect(result.current.statusLabel).toBe('云端运行中（关闭页面不中断）');
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  it('tracks a reloaded latest active run through status changes until terminal', async () => {
    jest.useFakeTimers();
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-long', title: '长任务', conversation_id: 'conversation-long' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-long', title: '长任务' },
      artifacts: [],
    });
    mockedListEvents.mockResolvedValue({ events: [] });
    mockedListRuns
      .mockResolvedValueOnce({
        runs: [{ id: 'run-long', task_id: 'task-long', status: 'running' }],
      })
      .mockResolvedValueOnce({
        runs: [{ id: 'run-long', task_id: 'task-long', status: 'running' }],
      })
      .mockResolvedValueOnce({
        runs: [{ id: 'run-long', task_id: 'task-long', status: 'running' }],
      })
      .mockResolvedValue({
        runs: [{ id: 'run-long', task_id: 'task-long', status: 'succeeded' }],
      });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-long', false));

    try {
      await waitFor(() => expect(result.current.run?.status).toBe('running'));
      expect(result.current.statusLabel).toBe('云端运行中（关闭页面不中断）');

      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListRuns).toHaveBeenCalledTimes(2));
      expect(result.current.run?.status).toBe('running');

      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListRuns).toHaveBeenCalledTimes(3));

      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(result.current.run?.status).toBe('succeeded'));
      expect(result.current.statusLabel).toBe('已完成');

      const callsAtTerminal = mockedListRuns.mock.calls.length;
      // Terminal path uses a short 1.5s × 4 tail, then must stop continuous polling.
      await act(async () => {
        jest.advanceTimersByTime(1500 * 4 + 500);
      });
      await waitFor(() =>
        expect(mockedListRuns.mock.calls.length).toBeGreaterThan(callsAtTerminal),
      );
      const callsAfterTail = mockedListRuns.mock.calls.length;

      await act(async () => {
        jest.advanceTimersByTime(10000);
      });
      expect(mockedListRuns.mock.calls.length).toBe(callsAfterTail);
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  it('resumes polling for queued/preparing runs after reload (isSubmitting=false)', async () => {
    jest.useFakeTimers();
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-queued', title: '排队任务' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-queued', title: '排队任务' },
      artifacts: [],
    });
    mockedListEvents.mockResolvedValue({ events: [] });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-queued', task_id: 'task-queued', status: 'queued' }],
    });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-queued', false));

    try {
      await waitFor(() => expect(result.current.run?.status).toBe('queued'));
      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListRuns).toHaveBeenCalledTimes(2));

      mockedListRuns.mockResolvedValue({
        runs: [{ id: 'run-queued', task_id: 'task-queued', status: 'preparing' }],
      });
      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(result.current.run?.status).toBe('preparing'));
      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListRuns).toHaveBeenCalledTimes(4));
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  it('follows a conversation active run even when a newer task is already terminal', async () => {
    jest.useFakeTimers();
    mockedListTasks.mockResolvedValue({
      tasks: [
        { id: 'task-new', title: '新任务已完成', conversation_id: 'conversation-mixed' },
        { id: 'task-2', title: '已完成 2', conversation_id: 'conversation-mixed' },
        { id: 'task-3', title: '已完成 3', conversation_id: 'conversation-mixed' },
        { id: 'task-4', title: '已完成 4', conversation_id: 'conversation-mixed' },
        { id: 'task-5', title: '已完成 5', conversation_id: 'conversation-mixed' },
        { id: 'task-old', title: '旧任务仍运行', conversation_id: 'conversation-mixed' },
      ],
    });
    mockedGetTask.mockImplementation(async (taskId: string) => ({
      task: { id: taskId, title: taskId },
      artifacts: [],
    }));
    mockedListRuns.mockImplementation(async (taskId: string) => {
      if (taskId === 'task-new') {
        return { runs: [{ id: 'run-new', task_id: 'task-new', status: 'succeeded' }] };
      }
      if (taskId !== 'task-old') {
        return { runs: [{ id: `run-${taskId}`, task_id: taskId, status: 'succeeded' }] };
      }
      return { runs: [{ id: 'run-old', task_id: 'task-old', status: 'running' }] };
    });
    mockedListEvents.mockResolvedValue({ events: [] });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-mixed', false));

    try {
      await waitFor(() => expect(result.current.run?.id).toBe('run-old'));
      expect(result.current.task?.id).toBe('task-old');
      expect(result.current.run?.status).toBe('running');

      const runsBefore = mockedListRuns.mock.calls.length;
      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListRuns.mock.calls.length).toBeGreaterThan(runsBefore));
      expect(result.current.run?.id).toBe('run-old');
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  it('clears an active run when navigating to a different conversation', async () => {
    mockedListTasks.mockImplementation(async (conversationId?: string) => {
      if (conversationId === 'conversation-a') {
        return { tasks: [{ id: 'task-a', title: 'A' }] };
      }
      return { tasks: [] };
    });
    mockedGetTask.mockResolvedValue({ task: { id: 'task-a', title: 'A' }, artifacts: [] });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-a', task_id: 'task-a', status: 'running' }],
    });
    mockedListEvents.mockResolvedValue({ events: [] });

    const { result, rerender, unmount } = renderHook(
      ({ conversationId }) => usePicoTaskLedger(conversationId, false),
      { initialProps: { conversationId: 'conversation-a' } },
    );
    await waitFor(() => expect(result.current.run?.id).toBe('run-a'));

    rerender({ conversationId: 'conversation-b' });
    await waitFor(() => expect(result.current.run).toBeNull());
    expect(result.current.task).toBeNull();
    unmount();
  });

  it('does not drop an active run when a poll briefly returns an empty task list', async () => {
    jest.useFakeTimers();
    mockedListTasks
      .mockResolvedValueOnce({
        tasks: [{ id: 'task-sticky', title: '粘性活跃', conversation_id: 'conversation-sticky' }],
      })
      .mockResolvedValue({ tasks: [] });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-sticky', title: '粘性活跃' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-sticky', task_id: 'task-sticky', status: 'running' }],
    });
    mockedListEvents.mockResolvedValue({ events: [] });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-sticky', false));

    try {
      await waitFor(() => expect(result.current.run?.status).toBe('running'));

      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      await waitFor(() => expect(mockedListTasks.mock.calls.length).toBeGreaterThanOrEqual(2));
      expect(result.current.run?.id).toBe('run-sticky');
      expect(result.current.run?.status).toBe('running');
    } finally {
      unmount();
      jest.useRealTimers();
    }
  });

  describe('polling on a slow network (#1792)', () => {
    const later = <T,>(value: T, ms = 800) => {
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      return new Promise<T>((resolve) =>
        setTimeout(() => {
          inFlight -= 1;
          resolve(value);
        }, ms),
      );
    };
    let inFlight = 0;
    let peak = 0;
    const step = async (ms: number) => {
      for (let waited = 0; waited < ms; waited += 100) {
        await act(async () => {
          jest.advanceTimersByTime(100);
        });
      }
    };
    const event = {
      id: 'event-slow',
      run_id: 'run-slow',
      seq: 1,
      type: 'ui.prompt.end',
      payload: { pending: true },
    };

    beforeEach(() => {
      jest.useFakeTimers();
      inFlight = 0;
      peak = 0;
      mockedListTasks.mockImplementation((conversationId?: string) =>
        later({
          tasks:
            conversationId === 'conversation-slow' ? [{ id: 'task-slow', title: '慢网任务' }] : [],
        }),
      );
      mockedListRuns.mockImplementation(() =>
        later({ runs: [{ id: 'run-slow', task_id: 'task-slow', status: 'running' }] }),
      );
      mockedGetTask.mockImplementation(() =>
        later({ task: { id: 'task-slow', title: '慢网任务' }, artifacts: [] }),
      );
      mockedListConvoArts.mockImplementation(() => later({ artifacts: [] }));
      mockedListEvents.mockResolvedValue({ events: [event] });
    });
    afterEach(() => {
      jest.useRealTimers();
    });

    it('reads run events even when one poll round outlasts the poll interval', async () => {
      const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-slow', false));
      try {
        await step(4000);
        expect(mockedListEvents).toHaveBeenCalledWith('run-slow');
        expect(result.current.events).toEqual([event]);
        expect(result.current.eventsStatus).toBe('loaded');
      } finally {
        unmount();
      }
    });

    it('keeps one poll round in flight at a time and keeps polling after it lands', async () => {
      const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-slow', false));
      try {
        await step(12000);
        expect(peak).toBe(1);
        expect(mockedListEvents.mock.calls.length).toBeGreaterThanOrEqual(2);
        expect(result.current.run?.status).toBe('running');
      } finally {
        unmount();
      }
    });

    it('drops an in-flight snapshot taken before the teacher reran the run', async () => {
      const failed = { id: 'run-failed', task_id: 'task-slow', status: 'failed' };
      const retry = { id: 'run-retry', task_id: 'task-slow', status: 'queued' };
      mockedListRuns.mockImplementation(() => later({ runs: [failed] }));
      mockedRetryRun.mockResolvedValue({ run: retry, retried_from_run_id: failed.id });
      const seen: Array<string | undefined> = [];
      const { result, unmount } = renderHook(() => {
        const ledger = usePicoTaskLedger('conversation-slow', false);
        seen.push(ledger.run?.id);
        return ledger;
      });
      try {
        await step(40000);
        expect(result.current.run?.id).toBe(failed.id);
        act(() => result.current.refresh());
        await step(2000);
        mockedListRuns.mockImplementation(() => later({ runs: [retry, failed] }));
        seen.length = 0;
        await act(async () => result.current.rerunFailedRun());
        await step(8000);
        expect(seen[0]).toBe(retry.id);
        expect(seen).not.toContain(failed.id);
        expect(result.current.run?.id).toBe(retry.id);
      } finally {
        unmount();
      }
    });

    it('drops the in-flight round when the teacher switches conversation', async () => {
      const { result, rerender, unmount } = renderHook(
        ({ conversationId }) => usePicoTaskLedger(conversationId, false),
        { initialProps: { conversationId: 'conversation-slow' } },
      );
      try {
        await step(1200);
        rerender({ conversationId: 'conversation-other' });
        await step(4000);
        expect(result.current.run).toBeNull();
        expect(result.current.task).toBeNull();
        expect(result.current.events).toEqual([]);
        expect(mockedListEvents).not.toHaveBeenCalled();
      } finally {
        unmount();
      }
    });
  });

  it('cancels a running historical run and refreshes its terminal state', async () => {
    mockedListTasks.mockResolvedValue({ tasks: [{ id: 'task-running', title: '运行中任务' }] });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-running', title: '运行中任务' },
      artifacts: [],
    });
    mockedListRuns
      .mockResolvedValueOnce({
        runs: [{ id: 'run-running', task_id: 'task-running', status: 'running' }],
      })
      .mockResolvedValue({
        runs: [{ id: 'run-running', task_id: 'task-running', status: 'cancelled' }],
      });
    mockedListEvents.mockResolvedValue({ events: [] });
    mockedCancelRun.mockResolvedValue({
      run: { id: 'run-running', task_id: 'task-running', status: 'cancelled' },
    });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-running', false));
    await waitFor(() => expect(result.current.run?.status).toBe('running'));

    await act(async () => result.current.cancelRun());

    expect(mockedCancelRun).toHaveBeenCalledWith('run-running');
    await waitFor(() => expect(result.current.run?.status).toBe('cancelled'));
    expect(result.current.statusLabel).toBe('已停止');
    unmount();
  });

  it('retries a failed run as a distinct queued ledger run', async () => {
    mockedListTasks.mockResolvedValue({ tasks: [{ id: 'task-failed', title: '失败任务' }] });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-failed', title: '失败任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [
        {
          id: 'run-failed',
          task_id: 'task-failed',
          status: 'failed',
          error: 'provider unavailable',
        },
      ],
    });
    mockedListEvents.mockResolvedValue({ events: [] });
    mockedRetryRun.mockResolvedValue({
      run: { id: 'run-retry', task_id: 'task-failed', status: 'queued' },
      retried_from_run_id: 'run-failed',
    });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-failed', false));
    await waitFor(() => expect(result.current.run?.status).toBe('failed'));
    mockedListRuns.mockResolvedValue({
      runs: [
        { id: 'run-retry', task_id: 'task-failed', status: 'queued' },
        { id: 'run-failed', task_id: 'task-failed', status: 'failed' },
      ],
    });

    await act(async () => result.current.rerunFailedRun());

    expect(mockedRetryRun).toHaveBeenCalledWith('run-failed');
    expect(result.current.run).toMatchObject({ id: 'run-retry', status: 'queued' });
    expect(result.current.statusLabel).toBe('云端运行中（关闭页面不中断）');
    unmount();
  });

  it('cancels the run rendered by the button even if polling has replaced ledger state', async () => {
    mockedListTasks.mockResolvedValue({ tasks: [] });
    mockedCancelRun.mockResolvedValue({
      run: { id: 'run-rendered', task_id: 'task-running', status: 'cancelled' },
    });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-running', false));
    await waitFor(() => expect(result.current.loading).toBe(false));

    await act(async () => result.current.cancelRun('run-rendered'));

    expect(mockedCancelRun).toHaveBeenCalledWith('run-rendered');
    unmount();
  });

  it('keeps conversation files in 结果区 when the latest task has none', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-followup', title: '做完了吗', conversation_id: 'c-keep' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-followup', title: '做完了吗' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-followup', task_id: 'task-followup', status: 'succeeded' }],
    });
    mockedListEvents.mockResolvedValue({ events: [] });
    mockedListConvoArts.mockResolvedValue({
      artifacts: [
        { id: 'html-1', kind: 'html', title: '春天来了.html' },
        { id: 'ppt-1', kind: 'pptx', title: '春天来了.pptx' },
      ],
    });

    const { result, unmount } = renderHook(() => usePicoTaskLedger('c-keep', false));
    await waitFor(() => expect(result.current.artifacts).toHaveLength(2));
    expect(result.current.artifacts.map((a) => a.title)).toEqual([
      '春天来了.html',
      '春天来了.pptx',
    ]);
    expect(mockedListConvoArts).toHaveBeenCalledWith('c-keep');
    unmount();
  });
});

describe('pause and continue kind (#1607)', () => {
  const succeeded = () => ({
    id: 'run-pause',
    task_id: 'task-1',
    status: 'succeeded',
  });
  const statusEvent = (payload: Record<string, unknown>, runId = 'run-pause') => [
    {
      id: 'ev-status',
      run_id: runId,
      seq: 1,
      type: 'run.status',
      payload,
    },
  ];

  it('labels wall.stop and spend.stop as paused instead of completed', () => {
    const wall = computeRunStatusLabel(
      succeeded(),
      false,
      [{ id: 'a1', kind: 'docx', title: '教案.docx' }],
      statusEvent({ status: 'succeeded', code: 'wall.stop' }),
    );
    expect(wall).toBe('先停在这里 · 到了单次时长上限 · 1 个可下载文件');
    expect(pauseCodeForRun(succeeded(), statusEvent({ status: 'succeeded', code: 'wall.stop' }))).toBe(
      'wall.stop',
    );

    const spend = computeRunStatusLabel(
      succeeded(),
      false,
      [],
      statusEvent({ status: 'succeeded', code: 'spend.stop' }),
    );
    expect(spend).toBe('先停在这里 · 到了单次花费上限');
    expect(
      continueKindForRun(succeeded(), statusEvent({ status: 'succeeded', code: 'spend.stop' })),
    ).toBe('pause');
    expect(
      continueKindForRun(
        succeeded(),
        statusEvent({ status: 'succeeded', code: 'wall.stop', source: 'mobile-bridge' }),
      ),
    ).toBe('pause');
  });

  it('labels output.truncated as paused even though the run failed', () => {
    const run = { id: 'run-cut', task_id: 'task-1', status: 'failed', error: 'truncated' };
    const events = statusEvent({
      status: 'failed',
      code: 'output.truncated',
      retryable: false,
      user_message: '回复写到一半',
    }, 'run-cut');
    expect(computeRunStatusLabel(run, false, [], events)).toBe('先停在这里 · 回复写到一半');
    expect(continueKindForRun(run, events)).toBe('pause');
  });

  it('classifies failed runs with retryable true as retryable only', () => {
    const run = { id: 'run-fail', task_id: 'task-1', status: 'failed', error: 'upstream' };
    const events = statusEvent({
      status: 'failed',
      code: 'true_pi.assistant_error',
      retryable: true,
      user_message: '模型服务暂时出错，请稍后重试',
    }, 'run-fail');
    expect(continueKindForRun(run, events)).toBe('retryable');
    const label = computeRunStatusLabel(run, false, [], events);
    expect(label?.startsWith('失败：')).toBe(true);
    expect(label).not.toContain('先停在这里');
  });

  it.each([
    { code: 'runner.error', retryable: true },
    { code: 'output.truncated', retryable: false },
  ])('never continues a failed run after cancellation (%j)', (payload) => {
    const run = { ...succeeded(), status: 'failed', cancel_requested: true };
    expect(continueKindForRun(run, statusEvent(payload))).toBeNull();
  });

  it('returns no continue for non-retryable, missing field, cancelled, active or normal completed runs', () => {
    const failed = { id: 'run-fail', task_id: 'task-1', status: 'failed' };
    expect(
      continueKindForRun(
        failed,
        statusEvent({ status: 'failed', retryable: false, user_message: '输入过长' }, 'run-fail'),
      ),
    ).toBeNull();
    expect(continueKindForRun(failed, statusEvent({ status: 'failed' }, 'run-fail'))).toBeNull();
    expect(continueKindForRun(failed, [])).toBeNull();

    const cancelled = { id: 'run-cancel', task_id: 'task-1', status: 'cancelled' };
    expect(
      continueKindForRun(
        cancelled,
        statusEvent({ status: 'cancelled', retryable: true }, 'run-cancel'),
      ),
    ).toBeNull();
    expect(
      computeRunStatusLabel(cancelled, false, [], statusEvent({ status: 'cancelled' }, 'run-cancel')),
    ).toBe('已停止');
    expect(
      continueKindForRun(
        { id: 'run-stop', task_id: 'task-1', status: 'succeeded', cancel_requested: true },
        statusEvent({ status: 'succeeded', code: 'wall.stop' }, 'run-stop'),
      ),
    ).toBeNull();
    expect(
      continueKindForRun(
        { id: 'run-active', task_id: 'task-1', status: 'running' },
        statusEvent({ status: 'succeeded', code: 'wall.stop' }, 'run-active'),
      ),
    ).toBeNull();
    expect(
      continueKindForRun(
        succeeded(),
        statusEvent({ status: 'succeeded', code: 'normal' }),
      ),
    ).toBeNull();
    expect(
      computeRunStatusLabel(succeeded(), false, [], statusEvent({ status: 'succeeded' })),
    ).toBe('已完成');
  });
});

describe('ledger continueKind only reads the latest run (#1607)', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    sessionStorage.clear();
    mockedListConvoArts.mockResolvedValue({ artifacts: [] });
  });

  it('ignores pause codes carried by an older run', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-latest', title: '最新任务' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-latest', title: '最新任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [
        { id: 'run-new', task_id: 'task-latest', status: 'succeeded' },
        { id: 'run-old', task_id: 'task-latest', status: 'succeeded' },
      ],
    });
    mockedListEvents.mockImplementation(async (runId: string) => ({
      events:
        runId === 'run-old'
          ? [
              {
                id: 'ev-old',
                run_id: 'run-old',
                seq: 1,
                type: 'run.status',
                payload: { status: 'succeeded', code: 'wall.stop' },
              },
            ]
          : [],
    }));

    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-latest', false));
    await waitFor(() => expect(result.current.run?.id).toBe('run-new'));
    expect(result.current.continueKind).toBeNull();
    expect(result.current.statusLabel).toBe('已完成');
    unmount();
  });
});

describe('review round 1 fixes (#1607)', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    sessionStorage.clear();
    mockedListConvoArts.mockResolvedValue({ artifacts: [] });
  });

  it('only reads run.status events whose run_id is the displayed run', () => {
    const run = { id: 'run-new', task_id: 'task-1', status: 'succeeded' };
    const mixed = [
      {
        id: 'ev-old',
        run_id: 'run-old',
        seq: 1,
        type: 'run.status',
        payload: { status: 'succeeded', code: 'wall.stop' },
      },
      {
        id: 'ev-new',
        run_id: 'run-new',
        seq: 2,
        type: 'run.status',
        payload: { status: 'succeeded' },
      },
    ];
    expect(pauseCodeForRun(run, mixed)).toBeNull();
    expect(continueKindForRun(run, mixed)).toBeNull();
    expect(computeRunStatusLabel(run, false, [], mixed)).toBe('已完成');
  });

  it('drops old run events when the ledger switches runs even if the new events fetch fails', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ id: 'task-1', title: '任务' }],
    });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-1', title: '任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [{ id: 'run-old', task_id: 'task-1', status: 'succeeded', started_at: '2026-12-14T10:00:00' }],
    });
    mockedListEvents.mockResolvedValue({
      events: [
        {
          id: 'ev-old',
          run_id: 'run-old',
          seq: 1,
          type: 'run.status',
          payload: { status: 'succeeded', code: 'wall.stop' },
        },
      ],
    });
    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-switch', false));
    await waitFor(() => expect(result.current.continueKind).toBe('pause'));
    expect(result.current.statusLabel).toBe('先停在这里 · 到了单次时长上限');

    mockedListRuns.mockResolvedValue({
      runs: [
        { id: 'run-new', task_id: 'task-1', status: 'succeeded', started_at: '2026-12-14T11:00:00' },
        { id: 'run-old', task_id: 'task-1', status: 'succeeded', started_at: '2026-12-14T10:00:00' },
      ],
    });
    mockedListEvents.mockRejectedValue(new Error('events unavailable'));
    act(() => result.current.refresh());
    await waitFor(() => expect(result.current.run?.id).toBe('run-new'));
    await waitFor(() => expect(result.current.eventsStatus).toBe('error'));
    expect(result.current.events).toEqual([]);
    expect(result.current.continueKind).toBeNull();
    expect(result.current.statusLabel).toBeNull();
    unmount();
  });

  it('picks the newest task that has a run when newer upload-only tasks have none', () => {
    const preferred = pickPreferredTaskRuns([
      { task: { id: 'task-upload', title: 'edu-read · 附件' }, runs: [] },
      {
        task: { id: 'task-paused', title: '暂停任务' },
        runs: [{ id: 'run-pause', task_id: 'task-paused', status: 'succeeded' }],
      },
      {
        task: { id: 'task-older', title: '更旧' },
        runs: [{ id: 'run-older', task_id: 'task-older', status: 'succeeded' }],
      },
    ]);
    expect(preferred?.task.id).toBe('task-paused');
    expect(preferred?.run?.id).toBe('run-pause');
  });

  it('stays pending until terminal events load, then confirms pause vs normal success', async () => {
    let resolveEvents!: (value: { events: never[] }) => void;
    const eventsPromise = new Promise<{ events: never[] }>((resolve) => {
      resolveEvents = resolve;
    });
    mockedListTasks.mockResolvedValue({ tasks: [{ id: 'task-slow', title: '历史任务' }] });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-slow', title: '历史任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [
        {
          id: 'run-slow',
          task_id: 'task-slow',
          status: 'succeeded',
          started_at: '2026-12-14T10:00:00',
        },
      ],
    });
    mockedListEvents.mockReturnValue(eventsPromise as never);
    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-slow', false));
    await waitFor(() => expect(result.current.run?.id).toBe('run-slow'));
    expect(result.current.eventsStatus).toBe('loading');
    expect(result.current.statusLabel).toBeNull();
    expect(result.current.continueKind).toBeNull();

    resolveEvents({ events: [] });
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));
    expect(result.current.events).toEqual([]);
    expect(result.current.statusLabel).toBe('已完成');
    unmount();
  });

  it('surfaces terminal event load failure with retry instead of swallowing it', async () => {
    mockedListTasks.mockResolvedValue({ tasks: [{ id: 'task-fail-events', title: '历史任务' }] });
    mockedGetTask.mockResolvedValue({
      task: { id: 'task-fail-events', title: '历史任务' },
      artifacts: [],
    });
    mockedListRuns.mockResolvedValue({
      runs: [
        {
          id: 'run-fail-events',
          task_id: 'task-fail-events',
          status: 'succeeded',
          started_at: '2026-12-14T10:00:00',
        },
      ],
    });
    mockedListEvents.mockRejectedValue(new Error('502 unavailable'));
    const { result, unmount } = renderHook(() =>
      usePicoTaskLedger('conversation-events-fail', false),
    );
    await waitFor(() => expect(result.current.eventsStatus).toBe('error'));
    expect(result.current.eventsError).toBe('账本服务暂时不可用，请稍后重试');
    expect(result.current.statusLabel).toBeNull();
    expect(result.current.continueKind).toBeNull();

    mockedListEvents.mockResolvedValue({ events: [] });
    act(() => result.current.retryEvents());
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));
    expect(result.current.eventsError).toBeNull();
    expect(result.current.statusLabel).toBe('已完成');
    unmount();
  });

  it('confirms the latest conversation run is still the expected paused run and no run is active', async () => {
    const expected = {
      id: 'run-pause',
      task_id: 'task-1',
      status: 'succeeded',
      started_at: '2026-12-14T10:00:00',
    };
    mockedListTasks.mockResolvedValue({
      tasks: [
        { id: 'task-upload', title: 'edu-read · 附件', latest_run: null },
        {
          id: 'task-1',
          title: '暂停任务',
          latest_run: { id: 'run-pause', status: 'succeeded', cancel_requested: false },
        },
      ],
    });
    mockedListRuns.mockImplementation(async (id) => ({
      runs: id === 'task-upload' ? [] : [expected],
    }));
    await expect(verifyLatestRunForContinue('conversation-1', expected)).resolves.toBe('ok');
    expect(mockedListRuns).toHaveBeenCalledWith('task-1');

    mockedListTasks.mockResolvedValue({
      tasks: [
        {
          id: 'task-new',
          title: '手机新任务',
          latest_run: { id: 'run-new', status: 'running', cancel_requested: false },
        },
        {
          id: 'task-1',
          title: '暂停任务',
          latest_run: { id: 'run-pause', status: 'succeeded', cancel_requested: false },
        },
      ],
    });
    await expect(verifyLatestRunForContinue('conversation-1', expected)).resolves.toBe('stale');

    mockedListTasks.mockResolvedValue({
      tasks: [
        {
          id: 'task-1',
          title: '暂停任务',
          latest_run: { id: 'run-pause', status: 'succeeded', cancel_requested: false },
        },
      ],
    });
    mockedListRuns.mockResolvedValue({
      runs: [
        { id: 'run-new', task_id: 'task-1', status: 'succeeded' },
        { id: 'run-pause', task_id: 'task-1', status: 'succeeded' },
      ],
    });
    await expect(verifyLatestRunForContinue('conversation-1', expected)).resolves.toBe('stale');

    mockedListRuns.mockRejectedValue(new Error('runs unavailable'));
    await expect(verifyLatestRunForContinue('conversation-1', expected)).resolves.toBe('error');
    mockedListTasks.mockRejectedValue(new Error('tasks unavailable'));
    await expect(verifyLatestRunForContinue('conversation-1', expected)).resolves.toBe('error');
  });

  it('refreshes the ledger when pre-send verification finds a stale run', async () => {
    let tasks: Array<{
      id: string;
      title: string;
      latest_run?: { id: string; status: string; cancel_requested?: boolean } | null;
    }> = [
      {
        id: 'task-paused',
        title: '暂停任务',
      },
    ];
    mockedListTasks.mockImplementation(async () => ({ tasks }));
    mockedGetTask.mockImplementation(async (taskId: string) => ({
      task: { id: taskId, title: taskId },
      artifacts: [],
    }));
    mockedListEvents.mockResolvedValue({ events: [] });
    mockedListRuns.mockImplementation(async (taskId: string) => ({
      runs:
        taskId === 'task-paused'
          ? [
              {
                id: 'run-paused',
                task_id: 'task-paused',
                status: 'succeeded',
                started_at: '2026-12-14T10:00:00',
              },
            ]
          : [{ id: 'run-new', task_id: 'task-new', status: 'running' }],
    }));
    const { result, unmount } = renderHook(() => usePicoTaskLedger('conversation-verify', false));
    await waitFor(() => expect(result.current.run?.id).toBe('run-paused'));

    tasks = [
      {
        id: 'task-new',
        title: '手机新任务',
        latest_run: { id: 'run-new', status: 'running', cancel_requested: false },
      },
      {
        id: 'task-paused',
        title: '暂停任务',
        latest_run: { id: 'run-paused', status: 'succeeded', cancel_requested: false },
      },
    ];
    await act(async () => {
      await expect(result.current.verifyContinueRun('run-paused')).resolves.toBe('stale');
    });
    await waitFor(() => expect(result.current.run?.id).toBe('run-new'));
    unmount();
  });
});

describe('continue across ledger updates (#1607)', () => {
  const task = { id: 'task', title: '任务' };
  const run = {
    id: 'run',
    task_id: task.id,
    status: 'succeeded',
    started_at: '2026-12-14T10:00:00',
  };
  const pause = {
    id: 'end',
    run_id: run.id,
    seq: 2,
    type: 'run.status',
    payload: { status: 'succeeded', code: 'wall.stop' },
  };

  beforeEach(() => {
    jest.useFakeTimers();
    mockedListTasks.mockResolvedValue({ tasks: [{ ...task, latest_run: run }] });
    mockedListRuns.mockResolvedValue({ runs: [run] });
    mockedGetTask.mockResolvedValue({ task, artifacts: [] });
    mockedListConvoArts.mockResolvedValue({ artifacts: [] });
    mockedListEvents.mockResolvedValue({ events: [pause] });
  });
  afterEach(() => {
    jest.useRealTimers();
  });

  it.each([undefined, null])('checks runs when latest_run is %s', async (latest_run) => {
    mockedListTasks.mockResolvedValue({ tasks: [{ ...task, latest_run }] });
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('ok');
    expect(mockedListRuns).toHaveBeenCalledTimes(1);
    mockedListRuns.mockRejectedValueOnce(new Error('unavailable'));
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('error');
  });

  it('checks other unsummarized tasks for newer or active runs, ignoring uploads', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ ...task, latest_run: run }, { id: 'old', title: '旧任务' }],
    });
    const retry = { ...run, id: 'retry', task_id: 'old', started_at: '2026-12-14T11:00:00' };
    mockedListRuns.mockImplementation(async (id) => ({ runs: id === 'old' ? [retry] : [run] }));
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('stale');
    await expect(verifyLatestRunForContinue('conversation', retry)).resolves.toBe('ok');
    retry.status = 'running';
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('stale');
    mockedListRuns.mockImplementation(async (id) => ({ runs: id === 'old' ? [] : [run] }));
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('ok');
  });

  it('rejects a cancellation already visible on the task summary', async () => {
    mockedListTasks.mockResolvedValue({
      tasks: [{ ...task, latest_run: { ...run, cancel_requested: true } }],
    });
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('stale');
  });

  it('rejects cancellation recorded in runs after the task list was read', async () => {
    mockedListRuns.mockResolvedValue({ runs: [{ ...run, cancel_requested: true }] });
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('stale');
  });

  it('does not attach a pending first turn to a different conversation', async () => {
    sessionStorage.setItem('pico:pendingConvo', 'pending_first');
    mockedListTasks.mockImplementation(async (id) => ({
      tasks: id === 'pending_first' ? [{ ...task, latest_run: run }] : [],
    }));
    const { result } = renderHook(() => usePicoTaskLedger('existing', false));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(rebindConversation).not.toHaveBeenCalled();
    expect(result.current.run).toBeNull();
    await expect(verifyLatestRunForContinue('existing', run)).resolves.toBe('stale');
    sessionStorage.clear();
  });

  it('uses the pending id when the first turn has an explicit destination', async () => {
    sessionStorage.setItem('pico:rebindFrom', 'pending_first');
    sessionStorage.setItem('pico:rebindTo', 'chat-a');
    mockedListTasks.mockImplementation(async (id) => ({
      tasks: id === 'pending_first' ? [{ ...task, latest_run: run }] : [],
    }));
    await expect(verifyLatestRunForContinue('chat-b', run)).resolves.toBe('stale');
    await expect(verifyLatestRunForContinue('chat-a', run)).resolves.toBe('ok');
    sessionStorage.clear();
  });

  it('publishes only the mobile turn’s own final body and last status on each tail poll', async () => {
    const mobile = { ...task, source: 'mobile' };
    const cut = { ...run, status: 'failed' };
    mockedListTasks.mockResolvedValue({ tasks: [{ ...mobile, latest_run: cut }] });
    mockedListRuns.mockResolvedValue({ runs: [cut] });
    const status = { ...pause, payload: { status: 'failed', code: 'output.truncated', retryable: false } };
    const body = { id: 'body', run_id: cut.id, seq: 3, type: 'message.final', payload: { text: '正文' } };
    mockedListEvents.mockResolvedValue({
      events: [
        { ...pause, seq: 1, payload: { status: 'running' } },
        status,
        { ...body, run_id: 'other' },
      ],
    });
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.continueKind).toBe('pause'));
    expect(result.current.events.at(-1)).toEqual(status);
    mockedListEvents.mockResolvedValue({ events: [status, body] });
    await act(async () => { jest.advanceTimersByTime(500); });
    expect(result.current.events).toEqual([status, body]);
    expect(result.current.statusLabel).toBe('先停在这里 · 回复写到一半');
  });

  it('keeps live sources, steps and workspace events during terminal failure and retry', async () => {
    const events = ['search.sources', 'agent.step', 'sandbox.session'].map((type, seq) => ({
      id: type, run_id: run.id, seq, type, payload: {},
    }));
    mockedListRuns.mockResolvedValue({ runs: [{ ...run, status: 'running' }] });
    mockedListEvents.mockResolvedValue({ events });
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.events).toEqual(events));
    mockedListRuns.mockResolvedValue({ runs: [run] });
    mockedListEvents.mockRejectedValue(new Error('502 unavailable'));
    await act(async () => result.current.refresh());
    expect(result.current.eventsStatus).toBe('error');
    expect(result.current.statusLabel).toBeNull();
    expect(result.current.events).toEqual(events);
    await act(async () => result.current.retryEvents());
    expect(result.current.events).toEqual(events);
    mockedListRuns.mockResolvedValue({ runs: [{ ...run, id: 'other' }] });
    await act(async () => result.current.refresh());
    expect(result.current.events).toEqual([]);
  });

  it('publishes live events even when each fetch takes longer than a poll', async () => {
    const question = {
      ...pause, type: 'ui.prompt.begin', payload: { text: '请选择', options: ['甲', '乙'] },
    };
    mockedListRuns.mockResolvedValue({ runs: [{ ...run, status: 'running' }] });
    mockedListEvents.mockImplementation(() =>
      new Promise((resolve) => setTimeout(() => resolve({ events: [question] }), 3000)),
    );
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(mockedListEvents).toHaveBeenCalled());
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(mockedListEvents).toHaveBeenCalledTimes(1);
    await act(async () => { jest.advanceTimersByTime(1100); });
    expect(result.current.events).toEqual([question]);
    expect(result.current.statusLabel).toBe('在等你选');
  });

  it('reads again once a slow live round lands when refreshed mid-flight', async () => {
    mockedListRuns.mockResolvedValue({ runs: [{ ...run, status: 'running' }] });
    let finish!: () => void;
    mockedListEvents.mockReturnValueOnce(new Promise((resolve) => {
      finish = () => resolve({ events: [] });
    }));
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(mockedListEvents).toHaveBeenCalled());
    await act(async () => result.current.refresh());
    await act(async () => finish());
    expect(result.current.events).toEqual([pause]);
  });

  it('confirms terminal events afresh after a slow live round lands', async () => {
    mockedListRuns.mockResolvedValue({ runs: [{ ...run, status: 'running' }] });
    mockedListEvents.mockResolvedValue({ events: [] });
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));

    let finishLive!: (value: { events: never[] }) => void;
    mockedListEvents.mockReturnValueOnce(
      new Promise((resolve) => {
        finishLive = resolve;
      }),
    );
    await act(async () => result.current.refresh());

    mockedListRuns.mockResolvedValue({ runs: [run] });
    let failTerminal!: (error: Error) => void;
    const terminal = new Promise<never>((_, reject) => {
      failTerminal = reject;
    });
    mockedListEvents.mockReturnValue(terminal);
    await act(async () => result.current.refresh());
    expect(result.current.run?.status).toBe('running');

    await act(async () => finishLive({ events: [] }));
    expect(result.current.run?.status).toBe('succeeded');
    expect(result.current.statusLabel).toBeNull();
    expect(result.current.eventsStatus).toBe('loading');

    await act(async () => failTerminal(new Error('502 unavailable')));
    expect(result.current.eventsStatus).toBe('error');
    expect(result.current.statusLabel).toBeNull();
    mockedListEvents.mockResolvedValue({ events: [pause] });
    await act(async () => result.current.retryEvents());
    expect(result.current.continueKind).toBe('pause');
    expect(result.current.statusLabel).toBe('先停在这里 · 到了单次时长上限');
  });

  it.each([mockedListTasks, mockedListRuns, mockedGetTask])(
    'allows another event retry after an outer request fails (#%#)',
    async (request) => {
      mockedListEvents.mockRejectedValue(new Error('events'));
      const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
      await waitFor(() => expect(result.current.eventsStatus).toBe('error'));
      await act(async () => {
        jest.advanceTimersByTime(2000);
      });
      request.mockRejectedValueOnce(new Error('502 unavailable'));
      await act(async () => result.current.retryEvents());
      expect(result.current.eventsStatus).toBe('error');
      expect(result.current.eventsError).toContain('暂时不可用');
      mockedListEvents.mockResolvedValue({ events: [pause] });
      await act(async () => result.current.retryEvents());
      expect(result.current.continueKind).toBe('pause');
    },
  );

  it('reports the last event read failure without dropping a loaded snapshot', async () => {
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));
    mockedListEvents.mockRejectedValue(new Error('502 unavailable'));
    await act(async () => { jest.advanceTimersByTime(500); });
    expect(result.current.eventsStatus).toBe('error');
    expect(result.current.eventsError).toContain('暂时不可用');
    expect(result.current.events).toEqual([pause]);
    expect(result.current.continueKind).toBeNull();
    mockedListEvents.mockResolvedValue({ events: [pause] });
    await act(async () => result.current.retryEvents());
    expect(result.current.eventsError).toBeNull();
    expect(result.current.continueKind).toBe('pause');
  });

  it.each([true, false])('keeps a newer queued cancellation ahead of a pause (dates=%s)', async (dates) => {
    const paused = { ...run, created_at: dates ? '2026-12-14T09:59:00' : undefined };
    const stopped = {
      id: 'stopped', task_id: 'new', status: 'cancelled', started_at: null,
      created_at: dates ? '2026-12-14T10:30:00' : undefined,
    };
    const newer = { id: 'new', title: '排队时停止', latest_run: stopped };
    const older = { ...task, latest_run: paused };
    mockedListTasks.mockResolvedValue({ tasks: [newer, older] });
    mockedListRuns.mockImplementation(async (id) => ({ runs: [id === 'new' ? stopped : paused] }));
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));
    expect(result.current.run?.id).toBe(stopped.id);
    expect(result.current.continueKind).toBeNull();
    await expect(verifyLatestRunForContinue('conversation', paused)).resolves.toBe('stale');
  });

  it('rejects the previous pause after a queued retry of an older task was cancelled', async () => {
    const paused = { ...run, created_at: '2026-12-14T09:59:00' };
    const stopped = {
      id: 'stop', task_id: 'old', status: 'cancelled', started_at: null,
      created_at: '2026-12-14T10:30:00',
    };
    mockedListTasks.mockResolvedValue({ tasks: [
      { ...task, latest_run: paused }, { id: 'old', title: '旧任务', latest_run: stopped },
    ] });
    mockedListRuns.mockResolvedValue({ runs: [paused] });
    await expect(verifyLatestRunForContinue('conversation', paused)).resolves.toBe('stale');
  });

  it('selects by start order even if an older retry finishes later', async () => {
    const retry = { ...run, id: 'retry', task_id: 'old', ended_at: '2026-12-14T12:00:00' };
    const next = { ...run, started_at: '2026-12-14T11:00:00', ended_at: '2026-12-14T11:05:00' };
    const tasks = [
      { ...task, latest_run: next },
      { id: 'old', title: '旧任务', latest_run: retry },
    ];
    mockedListTasks.mockResolvedValue({ tasks });
    mockedListRuns.mockImplementation(async (id) => ({ runs: [id === task.id ? next : retry] }));
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));
    expect(result.current.run?.id).toBe(next.id);
    await expect(verifyLatestRunForContinue('conversation', next)).resolves.toBe('ok');
    await expect(verifyLatestRunForContinue('conversation', retry)).resolves.toBe('stale');
    retry.status = 'running';
    await expect(verifyLatestRunForContinue('conversation', next)).resolves.toBe('stale');
  });

  it('selects and verifies the latest completed retry even beyond the five newest tasks', async () => {
    const retry = { ...run, id: 'retry', task_id: 'old', started_at: '2026-12-14T11:00:00' };
    const tasks = [
      { ...task, latest_run: run },
      ...Array.from({ length: 5 }, (_, i) => ({
        id: 'upload' + i,
        title: '附件',
        latest_run: null,
      })),
      { id: 'old', title: '旧任务', latest_run: retry },
    ];
    mockedListTasks.mockResolvedValue({ tasks });
    mockedListRuns.mockImplementation(async (id) => ({
      runs: id === 'old' ? [retry] : id === task.id ? [run] : [],
    }));
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.eventsStatus).toBe('loaded'));
    expect(result.current.run?.id).toBe(retry.id);
    expect(result.current.task?.id).toBe('old');
    expect(recoveryTaskCandidates(tasks, task.id, false)).toContain(tasks.at(-1));
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('stale');
    await expect(verifyLatestRunForContinue('conversation', retry)).resolves.toBe('ok');
  });

  it('rejects a stale pause when the newer terminal run belongs to an older task', async () => {
    const retry = { ...run, id: 'retry', task_id: 'old', started_at: '2026-12-14T10:59:00', ended_at: '2026-12-14T11:00:00' };
    mockedListTasks.mockResolvedValue({
      tasks: [
        { ...task, latest_run: run },
        { id: 'old', title: '旧任务', latest_run: retry },
      ],
    });
    await expect(verifyLatestRunForContinue('conversation', run)).resolves.toBe('stale');
  });

  it('keeps the skew unless a fresh reading is off by 2s or more (#1967)', () => {
    expect(nextClockSkewMs(null, 500)).toBe(500);
    expect(nextClockSkewMs(500, 1900)).toBe(500);
    expect(nextClockSkewMs(500, 2600)).toBe(2600);
    expect(nextClockSkewMs(500, -1600)).toBe(-1600);
  });

  it('corrects the start instant by the clock skew, immune to a skewed local clock (#1967)', () => {
    const active = { ...run, status: 'running', started_at: '2026-12-14T10:00:00' };
    expect(elapsedStartAtMsFor(null, [], 0)).toBeNull();
    expect(elapsedStartAtMsFor(run, [], 0)).toBeNull(); // run has already succeeded
    expect(elapsedStartAtMsFor({ ...active, started_at: undefined }, [], 0)).toBeNull();
    expect(elapsedStartAtMsFor(active, [], null)).toBeNull();
    const startedMs = Date.parse('2026-12-14T10:00:00Z');
    // A clock 10 min fast reads server_now 10 min behind Date.now(); skew absorbs it.
    const teacherClockFastMs = -10 * 60_000;
    expect(elapsedStartAtMsFor(active, [], teacherClockFastMs)).toBe(
      startedMs - teacherClockFastMs,
    );
    // Waiting for a slot: already `running` with a started_at, but nothing has run yet.
    const queued = { id: 'q1', run_id: active.id, seq: 1, type: 'run.queued', payload: { ahead: 2 } };
    expect(elapsedStartAtMsFor(active, [queued], 0)).toBeNull();
    const begun = { ...queued, id: 'q2', seq: 2, payload: { started: true } };
    expect(elapsedStartAtMsFor(active, [queued, begun], 0)).toBe(startedMs);
  });

  it('counts steps done, and writes nothing at zero (#1967)', () => {
    expect(stepCountLabel([])).toBeNull();
    expect(
      stepCountLabel([
        { id: 'e1', run_id: 'r1', seq: 1, type: 'tool.call', payload: { tool: 'write' } },
        { id: 'e2', run_id: 'r1', seq: 2, type: 'tool.result', payload: { tool: 'write' } },
      ]),
    ).toBe('已做 1 步');
  });

  it('reads a retry’s pause code from its own events', async () => {
    const retry = { ...run, id: 'retry', started_at: '2026-12-14T11:00:00' };
    mockedListRuns.mockResolvedValue({ runs: [retry, run] });
    mockedListEvents.mockResolvedValue({
      events: [
        {
          id: 'retry-created',
          run_id: retry.id,
          seq: 1,
          type: 'run.retry_created',
          payload: { source_run_id: run.id },
        },
        { ...pause, run_id: retry.id },
      ],
    });
    const { result } = renderHook(() => usePicoTaskLedger('conversation', false));
    await waitFor(() => expect(result.current.continueKind).toBe('pause'));
    expect(result.current.events).toEqual(expect.arrayContaining([{ ...pause, run_id: retry.id }]));
    expect(result.current.run?.id).toBe(retry.id);
  });
});
