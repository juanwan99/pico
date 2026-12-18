import { act, renderHook } from '@testing-library/react';
import { Constants } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';
import type { PicoArtifact, PicoRun, PicoRunEvent } from '~/data-provider/pico/api';
import * as picoApi from '~/data-provider/pico/api';
import { markPendingRebind } from '~/utils/picoPendingConvo';
import { usePicoChatViewState } from '../usePicoChatViewState';

type LedgerMock = {
  task: { id?: string; title?: string } | null;
  run: PicoRun | null;
  events: PicoRunEvent[];
  artifacts: PicoArtifact[];
  statusLabel: string | null;
  processHint: string | null;
  loading: boolean;
  error: string | null;
  refresh: jest.Mock;
  cancelling: boolean;
  cancelRun: jest.Mock;
  rerunning: boolean;
  rerunFailedRun: jest.Mock;
};

const CONVO_ID = '8d2dfc97-a368-4b85-aa54-104f098600c2';
const mockUsePicoTaskLedger = jest.fn();
let mockLedger: LedgerMock;
let mockMatches = false;
let mockChangeListener: ((event: MediaQueryListEvent) => void) | null = null;

jest.mock('~/data-provider/pico/api', () => ({
  cancelPicoRun: jest.fn(),
  rebindConversation: jest.fn(),
  listPicoTasks: jest.fn(),
  listPicoTaskRuns: jest.fn(),
  getPicoTask: jest.fn(),
  listPicoConversationArtifacts: jest.fn(),
  listPicoRunEvents: jest.fn(),
}));

jest.mock('~/hooks/Pico/usePicoTaskLedger', () => ({
  processStepLines: (events: PicoRunEvent[]) => events.map((event) => event.type),
  usePicoTaskLedger: (conversationId: string | undefined, isSubmitting: boolean) =>
    mockUsePicoTaskLedger(conversationId, isSubmitting),
}));

function ledger(overrides: Partial<LedgerMock> = {}): LedgerMock {
  return {
    task: null,
    run: null,
    events: [],
    artifacts: [],
    statusLabel: null,
    processHint: null,
    loading: false,
    error: null,
    refresh: jest.fn(),
    cancelling: false,
    cancelRun: jest.fn(),
    rerunning: false,
    rerunFailedRun: jest.fn(),
    ...overrides,
  };
}

function userText(text: string): TMessage {
  return {
    messageId: 'u1',
    conversationId: CONVO_ID,
    isCreatedByUser: true,
    text,
  } as unknown as TMessage;
}

function baseArgs({
  conversationId = CONVO_ID,
  isSubmitting = false,
  messagesTree = [userText('看看这份周报')],
  conversation = { conversationId: CONVO_ID, title: '周报' },
}: {
  conversationId?: string | null;
  isSubmitting?: boolean;
  messagesTree?: TMessage[] | null;
  conversation?: { conversationId?: string | null; title?: string | null } | null;
} = {}) {
  return {
    conversationId,
    isSubmitting,
    messagesTree,
    chatHelpers: {
      conversation,
      getMessages: () => messagesTree,
    },
  };
}

beforeEach(() => {
  mockMatches = false;
  mockChangeListener = null;
  mockLedger = ledger();
  mockUsePicoTaskLedger.mockReset();
  mockUsePicoTaskLedger.mockImplementation(() => mockLedger);
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: jest.fn().mockImplementation((query: string) => ({
      matches: mockMatches,
      media: query,
      onchange: null,
      addEventListener: (_event: string, listener: (event: MediaQueryListEvent) => void) => {
        mockChangeListener = listener;
      },
      removeEventListener: jest.fn(),
      addListener: jest.fn(),
      removeListener: jest.fn(),
      dispatchEvent: jest.fn(),
    })),
  });
});

describe('usePicoChatViewState', () => {
  const otherId = '11111111-2222-4333-8444-555555555555';
  function otherArgs(text: string | null = '看看课表') {
    return baseArgs({
      conversationId: otherId,
      conversation: { conversationId: otherId, title: '课表' },
      messagesTree: text ? [{ ...userText(text), conversationId: otherId }] : null,
    });
  }

  it.each([false, true])('does not expand for existing artifacts in B (delayed: %s)', (delayed) => {
    mockLedger = ledger({
      artifacts: [{ id: 'art-1', kind: 'doc', title: '周报.docx' } as PicoArtifact],
    });
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    expect(result.current.showResultPanel).toBe(true);

    if (delayed) {
      // The route changes before the ledger effect clears A's artifacts.
      rerender(otherArgs(null));
      expect(result.current.showResultPanel).toBe(false);
      mockLedger = ledger({ loading: true });
      rerender(otherArgs());
      expect(result.current.resultOpen).toBe(false);
    }

    mockLedger = ledger({
      artifacts: [{ id: 'art-2', kind: 'doc', title: '课表.xlsx' } as PicoArtifact],
    });
    rerender(otherArgs());
    expect(result.current.resultOpen).toBe(false);
    expect(result.current.showResultPanel).toBe(false);
  });

  it.each(['打开浏览器', '打开文档'])('honors explicit intent in the next chat: %s', (text) => {
    mockMatches = true;
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    rerender(otherArgs(text));
    expect(result.current.showResultPanel).toBe(true);
  });

  it('keeps a manual expansion through message and ledger updates in the same chat', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    act(() => result.current.setResultOpen(true));
    mockLedger = ledger({ loading: true });
    rerender(baseArgs({ isSubmitting: true, messagesTree: [userText('接着说')] }));
    expect(result.current.showResultPanel).toBe(true);
    mockLedger = ledger();
    rerender(baseArgs());
    expect(result.current.showResultPanel).toBe(true);
  });

  it('keeps a manual expansion when the first turn gets its saved id before the URL', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, {
      initialProps: baseArgs({ conversationId: Constants.NEW_CONVO, conversation: null }),
    });
    act(() => result.current.setResultOpen(true));
    rerender(baseArgs({ conversationId: Constants.NEW_CONVO }));
    expect(result.current.showResultPanel).toBe(true);
    rerender(baseArgs());
    expect(result.current.showResultPanel).toBe(true);
  });

  it('still auto-opens on a new delivery after submitting in B', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    rerender(otherArgs());
    rerender({ ...otherArgs('做份课表'), isSubmitting: true });
    mockLedger = ledger({
      artifacts: [{ id: 'art-2', kind: 'doc', title: '课表.xlsx' } as PicoArtifact],
    });
    rerender(otherArgs('做份课表'));
    expect(result.current.showResultPanel).toBe(true);
  });

  const previousFile = { id: 'old', run_id: 'previous', kind: 'doc', title: '课表.xlsx' };
  const currentRun = { id: 'current', task_id: 'task-b', status: 'running' };
  const currentFile = { ...previousFile, id: 'new', run_id: currentRun.id };
  const session = {
    id: 'browser',
    run_id: currentRun.id,
    seq: 2,
    type: 'sandbox.session',
    payload: { session_id: 'sbox_8330ecd3745e9087fafc0ef9' },
  };

  describe('switching with the real task ledger', () => {
    const api = jest.mocked(picoApi);
    const task = { id: currentRun.task_id, title: '课表', conversation_id: otherId };
    const done = { ...currentRun, status: 'succeeded' };

    beforeEach(() => {
      jest.useFakeTimers();
      mockUsePicoTaskLedger.mockImplementation(
        jest.requireActual('../usePicoTaskLedger').usePicoTaskLedger,
      );
      api.listPicoTasks.mockResolvedValue({ tasks: [task] });
      api.listPicoTaskRuns.mockResolvedValue({ runs: [done] });
      api.getPicoTask.mockResolvedValue({ task, artifacts: [] });
      api.listPicoConversationArtifacts.mockResolvedValue({ artifacts: [] });
      api.listPicoRunEvents.mockResolvedValue({ events: [session] });
    });

    afterEach(() => {
      jest.useRealTimers();
    });

    async function switchToB() {
      const { result, rerender } = renderHook(usePicoChatViewState, {
        initialProps: baseArgs({
          conversationId: Constants.NEW_CONVO,
          conversation: null,
          messagesTree: [],
        }),
      });
      await act(async () => rerender(otherArgs()));
      return result;
    }

    it('waits for a successful ledger read before counting new files', async () => {
      api.listPicoTasks.mockRejectedValue(new Error('502'));
      api.listPicoTaskRuns.mockResolvedValue({ runs: [currentRun] });
      api.getPicoTask.mockResolvedValue({ task, artifacts: [currentFile] });
      api.listPicoRunEvents.mockResolvedValue({ events: [] });
      const result = await switchToB();
      expect(result.current.ledger.error).toBeTruthy();
      api.listPicoTasks.mockResolvedValue({ tasks: [task] });
      await act(async () => result.current.ledger.refresh());
      expect(result.current.ledger.artifacts).toEqual([currentFile]);
      expect(result.current.showResultPanel).toBe(false);

      api.getPicoTask.mockResolvedValue({ task, artifacts: [{ ...currentFile, id: 'revision' }] });
      await act(async () => result.current.ledger.refresh());
      expect(result.current.showResultPanel).toBe(true);
    });

    it.each([true, false])(
      'tracks deliveries after a failed attachment rebind (existing task: %s)',
      async (existing) => {
        markPendingRebind(otherId, 'pending_draft');
        api.rebindConversation.mockRejectedValue(new Error('502'));
        api.listPicoTasks.mockResolvedValue({ tasks: existing ? [task] : [] });
        api.listPicoTaskRuns.mockResolvedValue({ runs: [currentRun] });
        api.getPicoTask.mockResolvedValue({ task, artifacts: [currentFile] });
        api.listPicoRunEvents.mockResolvedValue({ events: [] });
        const result = await switchToB();
        sessionStorage.removeItem('pico:rebindFrom');
        sessionStorage.removeItem('pico:rebindTo');
        expect(api.rebindConversation).toHaveBeenCalledWith('pending_draft', otherId);
        expect(result.current.ledger.error).toContain('附的文件');
        expect(result.current.ledger.artifacts).toEqual(existing ? [currentFile] : []);
        expect(result.current.showResultPanel).toBe(false);

        api.listPicoTasks.mockResolvedValue({ tasks: [task] });
        api.getPicoTask.mockResolvedValue({ task, artifacts: [{ ...currentFile, id: 'revision' }] });
        await act(async () => result.current.ledger.refresh());
        expect(result.current.ledger.error).toContain('附的文件');
        expect(result.current.showResultPanel).toBe(true);
      },
    );

    it('baselines events when the first failed event request recovers', async () => {
      api.listPicoRunEvents.mockRejectedValue(new Error('502'));
      const result = await switchToB();
      expect(result.current.ledger.run).toEqual(done);
      expect(result.current.ledger.events).toEqual([]);
      expect(result.current.ledger.error).toBeNull();
      api.listPicoRunEvents.mockResolvedValue({ events: [session] });
      await act(async () => {
        jest.advanceTimersByTime(500);
      });
      expect(result.current.ledger.events).toEqual([session]);
      expect(result.current.showResultPanel).toBe(false);
    });

    it('counts a new browser session after a successful empty event response', async () => {
      api.listPicoTaskRuns.mockResolvedValue({ runs: [currentRun] });
      api.listPicoRunEvents.mockResolvedValue({ events: [] });
      const result = await switchToB();
      expect(result.current.showResultPanel).toBe(false);
      api.listPicoRunEvents.mockResolvedValue({ events: [session] });
      await act(async () => result.current.ledger.refresh());
      expect(result.current.showResultPanel).toBe(true);
    });

    it.each(['succeeded', 'cancelled'])(
      'ignores the completed task reselected when the older task is %s',
      async (status) => {
        const older = { ...task, id: 'older' };
        const active = { ...currentRun, id: 'older-run', task_id: older.id };
        api.listPicoTasks.mockResolvedValue({ tasks: [task, older] });
        api.listPicoTaskRuns.mockImplementation(async (id) => ({
          runs: [id === older.id ? active : done],
        }));
        api.listPicoRunEvents.mockImplementation(async (id) => ({
          events: id === done.id ? [session] : [],
        }));
        const result = await switchToB();
        expect(result.current.ledger.run).toEqual(active);
        const ended = { ...active, status };
        api.listPicoTaskRuns.mockImplementation(async (id) => ({
          runs: [id === older.id ? ended : done],
        }));
        if (status === 'cancelled') {
          api.cancelPicoRun.mockResolvedValue({ run: ended });
          await act(async () => result.current.ledger.cancelRun(active.id));
        } else {
          await act(async () => result.current.ledger.refresh());
        }
        expect(result.current.ledger.run).toEqual(done);
        expect(result.current.ledger.events).toEqual([session]);
        expect(result.current.showResultPanel).toBe(false);
      },
    );
  });

  it.each(['file', 'browser'])('opens a new %s delivered on compact B once wide', (kind) => {
    mockMatches = true;
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    mockLedger = ledger({
      run: { ...currentRun, id: 'previous', status: 'succeeded' },
      artifacts: [previousFile],
    });
    rerender(otherArgs());
    const submitted = { ...otherArgs('做份课表'), isSubmitting: true };
    rerender(submitted);
    mockLedger = ledger({
      run: currentRun,
      artifacts: kind === 'file' ? [currentFile] : [previousFile],
      events: kind === 'browser' ? [session] : [],
    });
    rerender(submitted);
    mockLedger = { ...mockLedger, run: { ...currentRun, status: 'succeeded' } };
    rerender(otherArgs('做份课表'));
    expect(result.current.showResultPanel).toBe(false);
    act(() => mockChangeListener?.({ matches: false } as MediaQueryListEvent));
    expect(result.current.showResultPanel).toBe(true);
    act(() => result.current.setResultOpen(false));
    mockLedger = { ...mockLedger, events: [...mockLedger.events] };
    rerender(otherArgs('做份课表'));
    expect(result.current.showResultPanel).toBe(false);
  });

  it.each(['browser', 'removed file', 'retained file'])(
    'checks the pending %s after another plain turn on compact B',
    (kind) => {
      mockMatches = true;
      const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
      const history = kind === 'removed file' ? [previousFile] : [];
      const start = { ...session, id: 'start', seq: 1, type: 'run.status', payload: {} };
      mockLedger = ledger({ run: currentRun, artifacts: history, events: [start] });
      rerender(otherArgs());
      mockLedger = ledger({
        run: { ...currentRun, status: 'succeeded' },
        events: kind === 'browser' ? [start, session] : [start],
        artifacts: kind === 'browser' ? [] : [currentFile],
      });
      rerender(otherArgs());
      expect(result.current.showResultPanel).toBe(false);

      mockLedger = ledger({
        run: { id: 'chat', task_id: 'plain', status: 'succeeded' },
        artifacts: kind === 'retained file' ? [currentFile] : history,
      });
      rerender(otherArgs('谢谢'));
      act(() => mockChangeListener?.({ matches: false } as MediaQueryListEvent));
      expect(result.current.showResultPanel).toBe(kind === 'retained file');
    },
  );

  it('does not reopen a compact delivery already viewed manually', () => {
    mockMatches = true;
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    mockLedger = ledger({ run: currentRun });
    rerender(otherArgs());
    mockLedger = ledger({ run: currentRun, artifacts: [currentFile] });
    rerender(otherArgs());
    act(() => result.current.setResultOpen(true));
    expect(result.current.showResultPanel).toBe(true);
    act(() => result.current.setResultOpen(false));
    act(() => mockChangeListener?.({ matches: false } as MediaQueryListEvent));
    expect(result.current.showResultPanel).toBe(false);
  });

  it('keeps an explicitly opened compact panel closed after manual dismissal', () => {
    mockMatches = true;
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    rerender(otherArgs('打开浏览器'));
    expect(result.current.showResultPanel).toBe(true);
    act(() => result.current.setResultOpen(false));
    expect(result.current.showResultPanel).toBe(false);
  });

  it('does not lose a delivery when the task bar still shows a failed retry', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    mockLedger = ledger({ run: { ...currentRun, id: 'previous', status: 'failed' } });
    rerender(otherArgs());
    mockLedger = { ...mockLedger, error: '重新运行失败，请稍后重试' };
    rerender(otherArgs());
    mockLedger = { ...mockLedger, run: currentRun, artifacts: [currentFile] };
    rerender({ ...otherArgs('做份课表'), isSubmitting: true });
    expect(result.current.showResultPanel).toBe(true);
  });

  it.each([false, true])('ignores old files when B resumes (stream first: %s)', (streamFirst) => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    // The route can render before the ledger starts its first request.
    rerender(otherArgs());
    mockLedger = ledger({ loading: true });
    rerender(otherArgs());
    const resumed = { ...otherArgs(), isSubmitting: true };
    if (streamFirst) {
      rerender(resumed);
    }
    mockLedger = ledger({ run: currentRun, artifacts: [previousFile] });
    rerender(streamFirst ? resumed : otherArgs());
    rerender(resumed);
    expect(result.current.canCancelTask).toBe(true);
    expect(result.current.showResultPanel).toBe(false);

    mockLedger = ledger({ run: currentRun, artifacts: [currentFile] });
    rerender(resumed);
    expect(result.current.showResultPanel).toBe(true);
    act(() => result.current.setResultOpen(false));
    mockLedger = ledger({ run: currentRun, artifacts: [{ ...currentFile }] });
    rerender(resumed);
    expect(result.current.showResultPanel).toBe(false);
  });

  it('does not reopen for a file already present in the resumed run or a repeat poll', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    mockLedger = ledger({ run: currentRun, artifacts: [currentFile] });
    rerender(otherArgs());
    rerender({ ...otherArgs(), isSubmitting: true });
    mockLedger = ledger({ run: currentRun, artifacts: [{ ...currentFile }] });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(false);
  });

  it('ignores historical sandbox events even when they arrive after the completed run', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    const done = { ...currentRun, status: 'succeeded' };
    mockLedger = ledger({ run: done, loading: true });
    rerender(otherArgs());
    mockLedger = ledger({ run: done, events: [session] });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(false);
    rerender(otherArgs('打开浏览器'));
    expect(result.current.showResultPanel).toBe(true);
  });

  it('opens only for a new sandbox event in an ongoing B run', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    mockLedger = ledger({ run: currentRun, events: [session] });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(false);
    const step = { ...session, id: 'step', seq: 3, type: 'run.status', payload: {} };
    mockLedger = ledger({ run: currentRun, events: [session, step] });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(false);
    mockLedger = ledger({
      run: currentRun,
      events: [session, step, { ...session, id: 'another-browser', seq: 4 }],
    });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(true);
  });

  it('opens for the retry delivery without a chat submission, not for previous files', () => {
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    mockLedger = ledger({
      run: { ...currentRun, id: 'previous', status: 'succeeded' },
      artifacts: [previousFile],
    });
    rerender(otherArgs());
    mockLedger = ledger({ run: currentRun, artifacts: [previousFile] });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(false);
    mockLedger = ledger({
      run: currentRun,
      artifacts: [{ ...previousFile, id: 'older', title: '周报.xlsx' }, previousFile],
    });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(false);
    mockLedger = ledger({
      run: { ...currentRun, status: 'succeeded' },
      artifacts: [currentFile, previousFile],
    });
    rerender(otherArgs());
    expect(result.current.showResultPanel).toBe(true);
  });

  it('tracks the compact breakpoint and closes the rail when shrinking without open-pane intent', () => {
    mockLedger = ledger({
      artifacts: [{ id: 'art-1', kind: 'doc', title: '周报.docx' } as PicoArtifact],
    });
    const { result } = renderHook(() => usePicoChatViewState(baseArgs()));

    expect(result.current.compactResult).toBe(false);
    expect(result.current.resultOpen).toBe(true);
    expect(result.current.showResultPanel).toBe(true);

    act(() => {
      mockChangeListener?.({ matches: true } as MediaQueryListEvent);
    });

    expect(result.current.compactResult).toBe(true);
    expect(result.current.resultOpen).toBe(false);
    expect(result.current.showResultPanel).toBe(false);
  });

  it('does not auto-open on a compact initial viewport without open-pane intent', () => {
    mockMatches = true;
    mockLedger = ledger({
      artifacts: [{ id: 'art-1', kind: 'doc', title: '周报.docx' } as PicoArtifact],
    });
    const { result } = renderHook(() => usePicoChatViewState(baseArgs()));

    expect(result.current.compactResult).toBe(true);
    expect(result.current.resultOpen).toBe(false);
  });

  it('keeps the rail on shrink and opens on compact when teacher asked to open a site/browser', () => {
    mockLedger = ledger({
      artifacts: [{ id: 'art-1', kind: 'doc', title: '周报.docx' } as PicoArtifact],
    });
    const { result } = renderHook(() =>
      usePicoChatViewState(baseArgs({ messagesTree: [userText('打开浏览器')] })),
    );

    expect(result.current.resultOpen).toBe(true);
    act(() => {
      mockChangeListener?.({ matches: true } as MediaQueryListEvent);
    });
    expect(result.current.compactResult).toBe(true);
    expect(result.current.resultOpen).toBe(true);

    mockMatches = true;
    mockLedger = ledger();
    const compactIntent = renderHook(() =>
      usePicoChatViewState(baseArgs({ messagesTree: [userText('打开浏览器')] })),
    );
    expect(compactIntent.result.current.compactResult).toBe(true);
    expect(compactIntent.result.current.resultOpen).toBe(true);
  });

  it('auto-expands on real artifacts and stays closed across ledger polls until a new file', () => {
    const report = { id: 'art-1', kind: 'doc', title: '报告.docx' } as PicoArtifact;
    const running = { id: 'run-1', task_id: 'task-a', status: 'running' } as PicoRun;
    mockLedger = ledger({ run: running, artifacts: [report] });
    const args = baseArgs();
    const { result, rerender } = renderHook(
      ({ value }) => usePicoChatViewState(value),
      { initialProps: { value: args } },
    );

    expect(result.current.resultOpen).toBe(true);
    expect(result.current.showResultPanel).toBe(true);

    act(() => {
      result.current.setResultOpen(false);
    });
    expect(result.current.showResultPanel).toBe(false);

    // Each 2 s poll hands back fresh arrays with the same files.
    mockLedger = ledger({ run: running, artifacts: [{ ...report }] });
    rerender({ value: args });
    expect(result.current.showResultPanel).toBe(false);

    // Run ends, then a plain follow-up starts a new run: old file only.
    mockLedger = ledger({ run: { ...running, status: 'succeeded' }, artifacts: [{ ...report }] });
    rerender({ value: args });
    mockLedger = ledger({
      run: { id: 'run-2', task_id: 'task-a', status: 'running' } as PicoRun,
      artifacts: [{ ...report }],
    });
    rerender({ value: { ...baseArgs({ isSubmitting: true }), clientRequestId: 'follow-up' } });
    expect(result.current.showResultPanel).toBe(false);

    mockLedger = ledger({
      run: { id: 'run-2', task_id: 'task-a', status: 'running' } as PicoRun,
      artifacts: [{ ...report }, { id: 'art-2', kind: 'doc', title: '附表.xlsx' } as PicoArtifact],
    });
    rerender({ value: args });
    expect(result.current.showResultPanel).toBe(true);
  });

  it('keeps a manual close after the first /c/new turn delivered a file', () => {
    mockLedger = ledger();
    const landing = baseArgs({
      conversationId: Constants.NEW_CONVO,
      messagesTree: [],
      conversation: { conversationId: Constants.NEW_CONVO, title: '' },
    });
    const { result, rerender } = renderHook(
      ({ value }) => usePicoChatViewState(value),
      { initialProps: { value: landing } },
    );
    const firstTurn = baseArgs({
      conversationId: Constants.NEW_CONVO,
      conversation: { conversationId: CONVO_ID, title: '' },
    });
    const file = { id: 'art-1', kind: 'doc', title: '教案.docx' } as PicoArtifact;
    mockLedger = ledger({ artifacts: [file] });
    rerender({ value: firstTurn });
    expect(result.current.showResultPanel).toBe(true);

    act(() => result.current.setResultOpen(false));
    mockLedger = ledger({ artifacts: [{ ...file }] });
    rerender({ value: firstTurn });
    expect(result.current.showResultPanel).toBe(false);
  });

  it('keeps files from an open-pane turn closed after a plain follow-up, reopens on a new one', () => {
    const page = { id: 'art-1', kind: 'doc', title: '网页截图.png' } as PicoArtifact;
    mockLedger = ledger({ artifacts: [page] });
    const ask = baseArgs({ messagesTree: [userText('打开浏览器')] });
    const { result, rerender } = renderHook(
      ({ value }) => usePicoChatViewState(value),
      { initialProps: { value: ask } },
    );
    expect(result.current.resultOpen).toBe(true);

    act(() => result.current.setResultOpen(false));
    const fresh = { id: 'art-2', kind: 'doc', title: '摘录.docx' } as PicoArtifact;
    mockLedger = ledger({ artifacts: [{ ...page }, fresh] });
    rerender({ value: ask });
    expect(result.current.resultOpen).toBe(true);

    act(() => result.current.setResultOpen(false));
    const reply = { messageId: 'a1', conversationId: CONVO_ID, isCreatedByUser: false, text: '好' };
    const thanks = { ...userText('谢谢'), messageId: 'u2' } as TMessage;
    mockLedger = ledger({ artifacts: [{ ...page }, { ...fresh }] });
    rerender({
      value: baseArgs({ messagesTree: [userText('打开浏览器'), reply as TMessage, thanks] }),
    });
    expect(result.current.resultOpen).toBe(false);
  });

  it('opens once per open-pane request and keeps a manual close on later polls', () => {
    mockLedger = ledger();
    const ask = baseArgs({ messagesTree: [userText('打开浏览器')] });
    const { result, rerender } = renderHook(
      ({ value }) => usePicoChatViewState(value),
      { initialProps: { value: ask } },
    );
    expect(result.current.resultOpen).toBe(true);

    act(() => result.current.setResultOpen(false));
    mockLedger = ledger({ events: [] });
    rerender({ value: ask });
    expect(result.current.resultOpen).toBe(false);

    const reply = { messageId: 'a1', conversationId: CONVO_ID, isCreatedByUser: false, text: '好' };
    const again = { ...userText('打开浏览器'), messageId: 'u2' } as TMessage;
    rerender({
      value: baseArgs({ messagesTree: [userText('打开浏览器'), reply as TMessage, again] }),
    });
    expect(result.current.resultOpen).toBe(true);
  });

  it('keeps the initial chat closed when only the submission changes', () => {
    mockLedger = ledger({ run: currentRun, artifacts: [currentFile] });
    const { result, rerender } = renderHook(usePicoChatViewState, { initialProps: baseArgs() });
    expect(result.current.showResultPanel).toBe(true);
    act(() => result.current.setResultOpen(false));
    const followUp = { ...baseArgs({ isSubmitting: true }), clientRequestId: 'follow-up' };
    rerender(followUp);
    expect(result.current.showResultPanel).toBe(false);
  });

  it('stays closed on empty /c/new and on bookkeeping-only 回复摘要 artifacts', () => {
    mockLedger = ledger();
    const landing = renderHook(() =>
      usePicoChatViewState(
        baseArgs({
          conversationId: Constants.NEW_CONVO as unknown as string,
          messagesTree: [],
        }),
      ),
    );
    expect(landing.result.current.isLandingPage).toBe(true);
    expect(landing.result.current.resultOpen).toBe(false);
    expect(landing.result.current.showResultPanel).toBe(false);
    landing.unmount();

    mockLedger = ledger({
      artifacts: [{ id: 'art-1', kind: 'doc', title: '回复摘要' } as PicoArtifact],
    });
    const summary = renderHook(() => usePicoChatViewState(baseArgs()));
    expect(summary.result.current.isLandingPage).toBe(false);
    expect(summary.result.current.resultOpen).toBe(false);
    expect(summary.result.current.showResultPanel).toBe(false);
  });

  it('auto-expands on a sandbox session event', () => {
    mockLedger = ledger({
      events: [
        {
          id: 'ev-1',
          run_id: 'run-1',
          seq: 1,
          type: 'sandbox.session',
          payload: {
            session_id: 'sbox_8330ecd3745e9087fafc0ef9',
            url: 'https://example.com/login',
            title: '登录页',
            view_path: '/v1/sandbox/sessions/sbox_8330ecd3745e9087fafc0ef9/view',
            human_copy: '这是你的隔离浏览器，可以直接在画面里操作',
          },
          created_at: '2026-11-27T02:49:12Z',
        } as PicoRunEvent,
      ],
    });
    const { result } = renderHook(() => usePicoChatViewState(baseArgs()));
    expect(result.current.resultOpen).toBe(true);
    expect(result.current.showResultPanel).toBe(true);
  });

  it('derives the task title from a named conversation and clears unnamed titles', () => {
    const { result, rerender } = renderHook(
      ({ conversation }) => usePicoChatViewState(baseArgs({ conversation })),
      { initialProps: { conversation: { conversationId: CONVO_ID, title: '周报' } } },
    );
    expect(result.current.taskTitle).toBe('周报');

    rerender({ conversation: { conversationId: CONVO_ID, title: '新对话' } });
    expect(result.current.taskTitle).toBeUndefined();

    rerender({ conversation: { conversationId: CONVO_ID, title: 'New Chat' } });
    expect(result.current.taskTitle).toBeUndefined();
  });

  it('sets canCancelTask for an active ledger run or a live stream only', () => {
    mockLedger = ledger({ run: { id: 'run-1', status: 'running' } as unknown as PicoRun });
    const active = renderHook(() => usePicoChatViewState(baseArgs({ isSubmitting: false })));
    expect(active.result.current.canCancelTask).toBe(true);
    expect(active.result.current.cancellableRunId).toBe('run-1');
    active.unmount();

    mockLedger = ledger();
    const streaming = renderHook(() => usePicoChatViewState(baseArgs({ isSubmitting: true })));
    expect(streaming.result.current.canCancelTask).toBe(true);
    expect(streaming.result.current.cancellableRunId).toBeUndefined();
    streaming.unmount();

    mockLedger = ledger({ run: { id: 'run-2', status: 'succeeded' } as unknown as PicoRun });
    const done = renderHook(() => usePicoChatViewState(baseArgs({ isSubmitting: false })));
    expect(done.result.current.canCancelTask).toBe(false);
    expect(done.result.current.cancellableRunId).toBeUndefined();
  });
});
