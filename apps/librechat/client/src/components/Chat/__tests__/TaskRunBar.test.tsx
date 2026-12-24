import { TextDecoder, TextEncoder } from 'util';
import { useState } from 'react';
import { v5 as uuidv5 } from 'uuid';
import { QueryClient, QueryObserver } from '@tanstack/react-query';
import { Constants, QueryKeys } from 'librechat-data-provider';
import { PicoHttpError } from '~/data-provider/pico/api';
import { useAutoSave } from '~/hooks/Input/useAutoSave';
import { clearAllDrafts, getDraft } from '~/utils/drafts';
import type { ExtendedFile } from '~/common';
import { act, fireEvent, render, screen } from '@testing-library/react';
import type { PicoLedgerState } from '~/hooks/Pico/usePicoTaskLedger';
import TaskRunBar from '../TaskRunBar';
import { PicoChatTaskBar } from '../PicoChatChrome';

const mockSync = jest.fn();
const mockQueryClient = new QueryClient();
jest.mock('@tanstack/react-query', () => ({
  ...jest.requireActual('@tanstack/react-query'),
  useQueryClient: () => mockQueryClient,
}));
jest.mock('~/data-provider/pico/api', () => ({
  PicoHttpError: jest.requireActual('~/data-provider/pico/api').PicoHttpError,
  syncPicoTaskConversations: (model: string) => mockSync(model),
}));
jest.mock('~/utils/picoModelPref', () => ({ getPicoModelMode: () => 'pico' }));
const mockSubmitMessage = jest.fn();
const mockShowToast = jest.fn();
jest.mock('@librechat/client', () => ({
  useToastContext: () => ({ showToast: (options: unknown) => mockShowToast(options) }),
}));
const mockFormValues = { text: '' };
const mockGetValues = jest.fn((name: 'text') => mockFormValues[name]);
const mockSetValue = jest.fn((name: 'text', value: string) => {
  mockFormValues[name] = value;
});
let mockSaveDrafts = true;
let mockConversationId = 'convo-1';
let mockActiveReplyId = 'msg-tail';
let mockParentId = 'msg-user';
let mockHistory: unknown[];

let mockRunEnd: { conversationId: string } | null;
jest.mock('recoil', () => ({
  useRecoilValue: (key: string) =>
    key === 'saveDrafts' ? mockSaveDrafts : key === 'runEnd' ? mockRunEnd : null,
}));
jest.mock('~/store', () => ({
  saveDrafts: 'saveDrafts', runEndByIndex: () => 'runEnd', submissionByIndex: () => 'submission',
}));
jest.mock('~/data-provider', () => ({
  useGetFiles: () => ({ data: [] }),
  useStreamStatus: () => ({ isFetching: false }),
}));

jest.mock('~/utils', () => ({
  ...jest.requireActual('~/utils/drafts'),
  cn: (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(' '),
}));

jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: () => null,
}));

jest.mock('~/hooks', () => ({
  useSubmitMessage: () => ({ submitMessage: mockSubmitMessage }),
}));

jest.mock('~/Providers', () => ({
  useChatContext: () => ({
    latestMessageId: mockActiveReplyId,
    getMessages: () => [
      ...mockHistory,
      {
        parentMessageId: mockParentId,
        messageId: mockActiveReplyId,
        conversationId: mockConversationId,
        isCreatedByUser: false,
        createdAt: '2026-12-14T11:01:00Z',
      },
    ],
    conversation: { conversationId: mockConversationId },
  }),
  useChatFormContext: () => ({
    control: jest.requireActual('react-hook-form').useForm({ defaultValues: { text: '' } }).control,
    getValues: mockGetValues,
    setValue: mockSetValue,
  }),
}));

jest.mock('../ChangeConfirmBanner', () => ({ __esModule: true, default: () => null }));
jest.mock('../PaneChatDock', () => ({ __esModule: true, default: () => null }));
jest.mock('../PaneHandBack', () => ({ __esModule: true, default: () => null }));
jest.mock('../PicoAskBar', () => ({ __esModule: true, default: () => null }));
jest.mock('../ResultPanel', () => ({ __esModule: true, default: () => null }));

describe('TaskRunBar parked ask', () => {
  it('shows a static 在等你选 badge instead of the generating spinner', () => {
    render(
      <TaskRunBar
        isSubmitting
        canCancel
        waitingAsk
        processHint="在等你选"
      />,
    );
    expect(screen.getByTestId('task-waiting-ask')).toHaveTextContent('在等你选');
    expect(screen.queryByText('等待回复')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-stop-button')).toBeInTheDocument();
  });

  it('shows the cloud status when the continued run replaces the previous pause', () => {
    const pause = '先停在这里 · 到了单次时长上限';
    const running = '云端运行中（关闭页面不中断）';
    const onContinue = jest.fn();
    const view = render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel={pause}
        statusLabel={pause}
        canContinue
        onContinue={onContinue}
      />,
    );
    fireEvent.click(screen.getByTestId('task-continue-button'));
    expect(onContinue).toHaveBeenCalledTimes(1);
    view.rerender(<TaskRunBar isSubmitting canCancel completedLabel={pause} statusLabel={pause} />);
    expect(screen.getByRole('status')).toHaveTextContent('等待回复');
    view.rerender(<TaskRunBar isSubmitting canCancel continuing statusLabel={running} />);
    expect(screen.getByRole('status')).toHaveTextContent(running);
  });

  it('keeps waiting for an ordinary submission after the ledger reports running', () => {
    render(<TaskRunBar isSubmitting canCancel statusLabel="云端运行中（关闭页面不中断）" />);
    expect(screen.getByRole('status')).toHaveTextContent('等待回复');
  });

  it('still spins 等待回复 when the model is actually generating', () => {
    render(<TaskRunBar isSubmitting canCancel />);
    expect(screen.getByRole('status')).toHaveTextContent('等待回复');
    expect(screen.queryByTestId('task-waiting-ask')).not.toBeInTheDocument();
  });

  it('walks 已用 … every second but only ever announces 处理中 (#1967)', () => {
    jest.useFakeTimers();
    try {
      const startedAt = Date.now() - 41_000;
      render(<TaskRunBar isSubmitting canCancel elapsedStartAtMs={startedAt} />);
      const status = screen.getByRole('status');
      expect(status).toHaveTextContent('已用 41 秒');
      const hidden = [...status.querySelectorAll('[aria-hidden="true"]')].find((el) =>
        el.textContent?.includes('已用'),
      );
      expect(hidden).toBeTruthy();
      expect(status.querySelector('.sr-only')).toHaveTextContent('处理中');
      act(() => {
        jest.advanceTimersByTime(1000);
      });
      expect(status).toHaveTextContent('已用 42 秒');
      expect(status.querySelector('.sr-only')).toHaveTextContent('处理中');
    } finally {
      jest.useRealTimers();
    }
  });

  it('does not repeat the conversation title', () => {
    render(<TaskRunBar isSubmitting={false} completedLabel="已完成" />);
    expect(screen.queryByText('当前任务')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-run-column').className).toContain('max-w-[797px]');
  });
});

describe('TaskRunBar continue generation (#1607)', () => {
  it('shows an amber pause pill with continue as primary and rerun as secondary', () => {
    const onContinue = jest.fn();
    const onRerun = jest.fn();
    render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="先停在这里 · 到了单次时长上限 · 2 个可下载文件"
        processHint="终态 · 成功"
        canRerun
        onRerun={onRerun}
        canContinue
        onContinue={onContinue}
      />,
    );
    const pill = screen.getByText('先停在这里 · 到了单次时长上限 · 2 个可下载文件');
    expect(pill.parentElement?.className).toContain('--pico-amber-wash');
    expect(screen.queryByTestId('task-process-hint')).not.toBeInTheDocument();
    const continueButton = screen.getByTestId('task-continue-button');
    expect(continueButton).toHaveTextContent('继续生成');
    const rerunButton = screen.getByTestId('task-rerun-button');
    expect(rerunButton).toHaveTextContent('重新运行');
    expect(rerunButton.className).not.toContain('border');

    fireEvent.click(continueButton);
    expect(onContinue).toHaveBeenCalledTimes(1);
    fireEvent.click(rerunButton);
    expect(onRerun).toHaveBeenCalledTimes(1);
  });

  it('keeps the red failed pill and adds continue before rerun when retryable', () => {
    render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="失败：模型服务暂时出错，请稍后重试"
        canRerun
        onRerun={jest.fn()}
        canContinue
        onContinue={jest.fn()}
      />,
    );
    const pill = screen.getByText('失败：模型服务暂时出错，请稍后重试');
    expect(pill.parentElement?.className).toContain('#fdeeee');
    expect(screen.getByTestId('task-continue-button')).toHaveTextContent('继续生成');
    expect(screen.getByTestId('task-rerun-button').className).not.toContain('border');
  });

  it('shows only rerun for non-retryable failures, stopped or normal completion', () => {
    const { rerender } = render(
      <TaskRunBar isSubmitting={false} completedLabel="失败：输入过长" canRerun onRerun={jest.fn()} />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-rerun-button').className).toContain('border');

    rerender(
      <TaskRunBar isSubmitting={false} completedLabel="已停止" canRerun onRerun={jest.fn()} />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();

    rerender(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="已完成 · 2 个可下载文件"
        canRerun
        onRerun={jest.fn()}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-rerun-button')).toHaveTextContent('再跑一次');
  });

  it('shows an error hint and restores the button when continue fails to send', () => {
    const onContinue = jest.fn(() => false as const);
    render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="先停在这里 · 到了单次花费上限"
        canRerun
        onRerun={jest.fn()}
        canContinue
        onContinue={onContinue}
      />,
    );
    const button = screen.getByTestId('task-continue-button');
    fireEvent.click(button);
    expect(screen.getByTestId('task-continue-error')).toHaveTextContent('没送出去，再点一次');
    expect(button).not.toBeDisabled();
    fireEvent.click(button);
    expect(onContinue).toHaveBeenCalledTimes(2);
  });

  it('disables continue while continuing is true', () => {
    render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="先停在这里 · 回复写到一半"
        canRerun
        canContinue
        continuing
        onContinue={jest.fn()}
      />,
    );
    expect(screen.getByTestId('task-continue-button')).toBeDisabled();
  });

  it('disables continue while rerunning is true', () => {
    const onContinue = jest.fn();
    render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="先停在这里 · 到了单次时长上限"
        canRerun
        rerunning
        canContinue
        onContinue={onContinue}
      />,
    );
    const button = screen.getByTestId('task-continue-button');
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onContinue).not.toHaveBeenCalled();
  });

  it('shows a pending confirmation state instead of completed until terminal events load', () => {
    render(
      <TaskRunBar
        isSubmitting={false}
        confirming
        confirmingLabel="正在确认结果…"
      />,
    );
    expect(screen.getByRole('status')).toHaveTextContent('正在确认结果…');
    expect(screen.queryByText('已完成')).not.toBeInTheDocument();
  });

  it('does not show continue while a task is still running', () => {
    render(
      <TaskRunBar
        isSubmitting={false}
        completedLabel="先停在这里 · 到了单次时长上限"
        canCancel
        canContinue
        canRerun
        onContinue={jest.fn()}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-stop-button')).toBeInTheDocument();
  });
});

describe('PicoChatTaskBar continue wiring (#1607)', () => {
  const runStartedAt = '2026-12-14T10:00:00Z';
  const branchTail = {
    messageId: 'msg-tail',
    parentMessageId: 'msg-user',
    conversationId: 'convo-1',
    isCreatedByUser: false,
    text: '先停在这里',
    createdAt: '2026-12-14T10:01:00Z',
  };
  const messages = [
    {
      messageId: 'msg-user',
      parentMessageId: 'root',
      conversationId: 'convo-1',
      isCreatedByUser: true,
      text: '帮我写教案',
      createdAt: '2026-12-14T09:59:00Z',
    },
    branchTail,
  ];
  const mobileRun = {
    id: 'run-pause',
    task_id: 'task-1',
    status: 'succeeded',
    started_at: runStartedAt,
  };
  const pausedRun = { ...mobileRun, request_message_id: messages[0].messageId };
  const desktopTask = { id: pausedRun.task_id, title: '电脑任务' };

  const ledger = (overrides: Partial<PicoLedgerState> = {}): PicoLedgerState => ({
    task: desktopTask,
    run: pausedRun,
    events: [],
    artifacts: [],
    statusLabel: '先停在这里 · 到了单次时长上限',
    cloudStatusLabel: '先停在这里 · 到了单次时长上限',
    continueKind: 'pause',
    eventsStatus: 'loaded',
    eventsError: null,
    processHint: null,
    elapsedStartAtMs: null,
    loading: false,
    error: null,
    refresh: jest.fn(),
    retryEvents: jest.fn(),
    verifyContinueRun: jest.fn().mockResolvedValue('ok'),
    cancelling: false,
    cancelRun: jest.fn().mockResolvedValue(undefined),
    rerunning: false,
    rerunFailedRun: jest.fn().mockResolvedValue(undefined),
    ...overrides,
  });

  beforeEach(() => {
    mockSync.mockReset().mockResolvedValue({ created: 0 });
    mockSubmitMessage.mockReset();
    mockGetValues.mockClear();
    mockSetValue.mockClear();
    Object.assign(global, { TextEncoder, TextDecoder });
    localStorage.clear();
    mockConversationId = 'convo-1';
    mockActiveReplyId = 'msg-tail';
    mockParentId = 'msg-user';
    mockHistory = [messages[0]];
    mockSaveDrafts = true;
    mockRunEnd = null;
    mockFormValues.text = '';
  });

  it('submits 继续 and surfaces a retryable hint when the send fails', async () => {
    mockSubmitMessage.mockReturnValueOnce(undefined);
    render(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={ledger()}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    const button = screen.getByTestId('task-continue-button');
    fireEvent.click(button);
    await screen.findByTestId('task-continue-button');
    expect(mockSubmitMessage).toHaveBeenCalledWith({
      text: '继续',
      overrideFiles: [],
      overrideQuotes: [],
      overrideManualSkills: [],
    });
    expect(screen.queryByTestId('task-continue-error')).not.toBeInTheDocument();

    mockSubmitMessage.mockReturnValueOnce(false);
    fireEvent.click(button);
    expect(await screen.findByTestId('task-continue-error')).toHaveTextContent(
      '没送出去，再点一次',
    );
    expect(mockSubmitMessage).toHaveBeenCalledTimes(2);
    expect(button).not.toBeDisabled();
  });

  it('isolates staged files/quotes/skills and preserves the unsent text draft', async () => {
    mockFormValues.text = '还没发出去的草稿';
    mockSubmitMessage.mockReturnValueOnce(undefined);
    render(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={ledger()}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    fireEvent.click(screen.getByTestId('task-continue-button'));
    await screen.findByTestId('task-continue-button');
    expect(mockSubmitMessage).toHaveBeenCalledWith({
      text: '继续',
      overrideFiles: [],
      overrideQuotes: [],
      overrideManualSkills: [],
    });
    expect(mockSetValue).toHaveBeenCalledWith('text', '还没发出去的草稿', {
      shouldDirty: true,
    });
    expect(getDraft(String(Constants.PENDING_CONVO))).toBe('');
  });

  const base = {
    isSubmitting: false,
    waitingAsk: false,
    canCancelTask: false,
    messages,
    refetchMessages: jest.fn().mockResolvedValue({ isError: false }),
    latestMessageId: branchTail.messageId,
  };

  const mobileTask = {
    id: pausedRun.task_id,
    title: '手机任务',
    source: 'mobile',
    conversation_id: 'convo-1',
  };
  const mobileReply = {
    ...branchTail,
    messageId: uuidv5(`${pausedRun.id}:assistant`, uuidv5.URL),
    parentMessageId: uuidv5(`${pausedRun.id}:user`, uuidv5.URL),
  };

  it('displays the retry refusal verbatim', () => {
    const error = '今日 AI 用量已达上限，明天 0 点恢复；如需提高，请联系学校管理员';
    render(<PicoChatTaskBar {...base} ledger={ledger({ error })} />);
    expect(screen.getByText(error)).toBeInTheDocument();
  });

  it('shows cloud status only for the run submitted by the continue button', async () => {
    const view = render(<PicoChatTaskBar {...base} ledger={ledger()} />);
    await act(async () => { fireEvent.click(screen.getByTestId('task-continue-button')); });
    const followUp = {
      ...messages[0], messageId: 'continue', parentMessageId: branchTail.messageId, text: '继续',
    };
    const running = (id: string) => ledger({
      run: { ...pausedRun, status: 'running', id: 'run-' + id, request_message_id: id },
      continueKind: null,
      statusLabel: '等待回复',
      cloudStatusLabel: '云端运行中（关闭页面不中断）',
    });
    const sending = { ...base, isSubmitting: true, canCancelTask: true, messages: [...messages, followUp] };
    view.rerender(<PicoChatTaskBar {...sending} ledger={running('other')} />);
    expect(screen.getByRole('status')).toHaveTextContent('等待回复');
    view.rerender(<PicoChatTaskBar {...sending} ledger={running(followUp.messageId)} />);
    expect(screen.getByRole('status')).toHaveTextContent('云端运行中');
    view.rerender(<PicoChatTaskBar {...base} ledger={ledger()} />);
    const ordinary = { ...followUp, messageId: 'ordinary' };
    view.rerender(<PicoChatTaskBar {...sending} messages={[...messages, ordinary]}
      ledger={running(ordinary.messageId)} />);
    expect(screen.getByRole('status')).toHaveTextContent('等待回复');
  });

  it.each(['success', 'partial', 'unchanged'])(
    'refreshes the sidebar for conversations imported by the task bar (%s)',
    async (outcome) => {
      const key = [QueryKeys.allConversations, { isArchived: false }];
      mockQueryClient.setQueryData(key, { pages: [], pageParams: [] });
      const cancel = jest.spyOn(mockQueryClient, 'cancelQueries');
      const invalidate = jest.spyOn(mockQueryClient, 'invalidateQueries');
      if (outcome === 'partial') {
        jest.spyOn(console, 'error').mockImplementation(() => {});
        mockSync.mockRejectedValueOnce(new PicoHttpError('partial', 1));
      } else {
        mockSync.mockResolvedValueOnce({ created: outcome === 'success' ? 2 : 0 });
      }
      const props = { ...base, ledger: ledger({ task: mobileTask, run: mobileRun }) };
      const view = render(<PicoChatTaskBar {...props} historyLoading />);
      await act(async () => { view.rerender(<PicoChatTaskBar {...props} historyLoading={false} />); });
      expect(mockSync).toHaveBeenCalledTimes(1);
      if (outcome === 'partial') {
        expect(screen.getByRole('alert')).toHaveTextContent('手机任务同步失败');
      }
      if (outcome === 'unchanged') {
        expect(cancel).not.toHaveBeenCalled();
        expect(invalidate).not.toHaveBeenCalled();
      } else {
        expect(cancel).toHaveBeenCalledWith([QueryKeys.allConversations]);
        expect(invalidate).toHaveBeenCalledTimes(1);
        expect(mockQueryClient.getQueryState(key)?.isInvalidated).toBe(true);
      }
      mockQueryClient.clear();
    },
  );

  it('matches the latest mobile run even when both replies were imported after it ended', async () => {
    const current = ledger({ task: mobileTask, run: mobileRun });
    const first = { ...branchTail, messageId: uuidv5('older:assistant', uuidv5.URL) };
    const imported = [first, mobileReply];
    const props = { ...base, ledger: current, messages: imported };
    const { rerender } = render(<PicoChatTaskBar {...props} latestMessageId={first.messageId} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    mockActiveReplyId = mobileReply.messageId;
    rerender(<PicoChatTaskBar {...props} latestMessageId={mockActiveReplyId} />);
    await act(async () => { fireEvent.click(screen.getByTestId('task-continue-button')); });
    expect(mockSubmitMessage).toHaveBeenCalledTimes(1);
  });

  it('does not match a desktop run without a reply id to an unrelated history pair', () => {
    const run = { id: 'pause', task_id: desktopTask.id, status: 'succeeded' };
    render(<PicoChatTaskBar {...base} ledger={ledger({ run })} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-reply-retry')).not.toBeInTheDocument();
  });

  it('matches by request message id even if earlier history has no corresponding task', () => {
    const run = { ...pausedRun, request_message_id: 'second-user' };
    const current = ledger({ task: desktopTask, run });
    const user = { ...messages[0], messageId: 'second-user' };
    const second = { ...branchTail, messageId: 'second', parentMessageId: user.messageId };
    const history = [messages[0], user, branchTail, second];
    const props = { ...base, ledger: current, messages: history };
    const { rerender } = render(<PicoChatTaskBar {...props} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    rerender(<PicoChatTaskBar {...props} latestMessageId={second.messageId} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
    rerender(<PicoChatTaskBar {...props} messages={[messages[0], user, second, branchTail]}
      latestMessageId={second.messageId} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
  });

  it('never borrows the preceding mobile reply for a bodyless failure', () => {
    const error = { ...mobileRun, status: 'failed' };
    const current = ledger({
      task: mobileTask, run: error, continueKind: 'retryable', statusLabel: '失败',
    });
    const { rerender } = render(<PicoChatTaskBar {...base} ledger={current} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    const imported = { ...mobileReply, messageId: uuidv5('older:assistant', uuidv5.URL) };
    rerender(<PicoChatTaskBar {...base} ledger={current}
      messages={[...messages, imported]} latestMessageId={imported.messageId} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
  });

  it.each([true, false])('reads fresh history after import during a history fetch (cached=%s)', async (cached) => {
    const client = new QueryClient();
    const queryKey = ['history', 'convo-1'];
    if (cached) client.setQueryData(queryKey, messages);
    let finish!: () => void;
    const queryFn = jest.fn()
      .mockReturnValueOnce(new Promise((resolve) => { finish = () => resolve(messages); }))
      .mockResolvedValue([...messages, mobileReply]);
    const observer = new QueryObserver(client, { queryKey, queryFn });
    const old = observer.refetch();
    const props = {
      ...base, ledger: ledger({ task: mobileTask, run: mobileRun }),
      refetchMessages: observer.refetch, latestMessageId: mobileReply.messageId,
    };
    const view = render(<PicoChatTaskBar {...props} messages={client.getQueryData(queryKey)}
      historyLoading={!observer.getCurrentResult().isFetched} />);
    await act(async () => { await Promise.resolve(); });
    expect(mockSync).toHaveBeenCalledTimes(1);
    await act(async () => { finish(); await old; });
    await act(async () => {
      view.rerender(<PicoChatTaskBar {...props} messages={client.getQueryData(queryKey)}
        historyLoading={!observer.getCurrentResult().isFetched} />);
    });
    expect(mockSync).toHaveBeenCalledTimes(1);
    const history = client.getQueryData<typeof messages>(queryKey);
    view.rerender(<PicoChatTaskBar {...props} messages={history} />);
    client.clear();
    expect(queryFn).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('task-continue-button')).toBeInTheDocument();
  });

  it('reports a failed cold history refresh and reads the mobile reply on retry', async () => {
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    const error = new Error('offline');
    const refetchMessages = jest.fn()
      .mockResolvedValueOnce({ isError: true, error })
      .mockResolvedValueOnce({ isError: false });
    const props = {
      ...base, ledger: ledger({ task: mobileTask, run: mobileRun }), messages: null,
      latestMessageId: mobileReply.messageId, refetchMessages,
    };
    const view = render(<PicoChatTaskBar {...props} historyLoading />);
    await act(async () => { await Promise.resolve(); });
    expect(refetchMessages).not.toHaveBeenCalled();
    await act(async () => { view.rerender(<PicoChatTaskBar {...props} historyLoading={false} />); });
    expect(screen.getByRole('alert')).toHaveTextContent('手机任务同步失败');
    expect(report).toHaveBeenCalledWith('Pico task conversation sync failed', error);
    await act(async () => { fireEvent.click(screen.getByTestId('task-reply-retry')); });
    expect(refetchMessages).toHaveBeenCalledTimes(2);
    view.rerender(<PicoChatTaskBar {...props} messages={[mobileReply]} historyLoading={false} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('shows desktop history errors on automatic refresh and manual retry', async () => {
    const error = new Error('history offline');
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    const refetchMessages = jest.fn()
      .mockResolvedValueOnce({ isError: true, error })
      .mockRejectedValueOnce(error)
      .mockResolvedValue({ isError: false });
    const props = { ...base, ledger: ledger(), messages: [], refetchMessages };
    try {
      await act(async () => { render(<PicoChatTaskBar {...props} />); });
      expect(screen.getByRole('alert')).toHaveTextContent('同步失败');
      expect(screen.queryByText('还没同步到这次回复')).not.toBeInTheDocument();
      await act(async () => { fireEvent.click(screen.getByTestId('task-reply-retry')); });
      expect(screen.getByRole('alert')).toHaveTextContent('同步失败');
      expect(report).toHaveBeenCalledTimes(2);
      await act(async () => { fireEvent.click(screen.getByTestId('task-reply-retry')); });
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      expect(screen.getByText('还没同步到这次回复')).toBeInTheDocument();
    } finally {
      report.mockRestore();
    }
  });

  it('does not prompt another sync when the bridge skipped a previously imported task', async () => {
    const retry = { ...mobileRun, id: 'second-retry' };
    const current = ledger({ task: mobileTask, run: retry });
    const refetchMessages = jest.fn().mockResolvedValue({ isError: false });
    const props = { ...base, ledger: current, messages: [mobileReply],
      latestMessageId: mobileReply.messageId, refetchMessages };
    await act(async () => { render(<PicoChatTaskBar {...props} />); });
    expect(refetchMessages).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-reply-retry')).not.toBeInTheDocument();
    expect(screen.queryByText('还没同步到这次回复')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-rerun-button')).toBeEnabled();
  });

  it.each(['result', 'rejection'])('reports history refresh failure after a successful bridge (%s)', async (mode) => {
    const error = new Error('refresh failed');
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    let finish!: () => void;
    mockSync.mockReturnValueOnce(new Promise((resolve) => { finish = () => resolve({ created: 0 }); }));
    const refetchMessages = jest.fn().mockResolvedValue({ isError: false });
    if (mode === 'result') {
      refetchMessages.mockResolvedValueOnce({ isError: true, error });
    } else {
      refetchMessages.mockRejectedValueOnce(error);
    }
    const current = ledger({ task: mobileTask, run: mobileRun });
    const props = { ...base, ledger: current, refetchMessages };
    const { rerender } = render(<PicoChatTaskBar {...props} />);
    expect(mockSync).toHaveBeenCalledWith('pico');
    expect(refetchMessages).not.toHaveBeenCalled();
    await act(async () => finish());
    expect(screen.getByRole('alert')).toHaveTextContent('手机任务同步失败');
    expect(report).toHaveBeenCalledWith('Pico task conversation sync failed', error);
    expect(screen.queryByText('还没同步到这次回复')).not.toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByTestId('task-reply-retry')); });
    expect(mockSync).toHaveBeenCalledTimes(2);
    expect(refetchMessages).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    rerender(<PicoChatTaskBar {...props} messages={[mobileReply]} latestMessageId={mobileReply.messageId} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
  });

  it('shows a mobile sync failure, then clears it on successful retry', async () => {
    const failure = new Error('502');
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    mockSync.mockRejectedValueOnce(failure);
    const props = { ...base, ledger: ledger({ task: mobileTask, run: mobileRun }), refetchMessages: jest.fn().mockResolvedValue({ isError: false }) };
    const { rerender } = render(<PicoChatTaskBar {...props} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('同步失败');
    expect(screen.queryByText('还没同步到这次回复')).not.toBeInTheDocument();
    expect(report).toHaveBeenCalledWith('Pico task conversation sync failed', failure);
    expect(props.refetchMessages).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(screen.getByTestId('task-reply-retry')); });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(props.refetchMessages).toHaveBeenCalledTimes(1);
    rerender(<PicoChatTaskBar {...props} messages={[mobileReply]} latestMessageId={mobileReply.messageId} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
  });

  it('keeps a desktop history retry after the terminal polls end', () => {
    const refetchMessages = jest.fn().mockResolvedValue({ isError: false });
    render(<PicoChatTaskBar {...base} ledger={ledger()} messages={[]} refetchMessages={refetchMessages} />);
    fireEvent.click(screen.getByTestId('task-reply-retry'));
    expect(refetchMessages).toHaveBeenCalledTimes(2);
    expect(mockSync).not.toHaveBeenCalled();
  });

  const truncatedMobile = (payload: Record<string, unknown>) =>
    ledger({
      task: mobileTask,
      run: { ...mobileRun, status: 'failed' },
      statusLabel: '先停在这里 · 回复写到一半',
      events: [
        { id: 'cut', run_id: pausedRun.id, seq: 1, type: 'run.status',
          payload: { status: 'failed', code: 'output.truncated', retryable: false } },
        { id: 'final', run_id: pausedRun.id, seq: 2, type: 'message.final', payload },
      ],
    });

  it('waits for the imported mobile truncated body instead of continuing the previous turn', () => {
    const current = truncatedMobile({ text: '半截正文' });
    const { rerender } = render(<PicoChatTaskBar {...base} ledger={current} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    rerender(
      <PicoChatTaskBar
        {...base}
        ledger={current}
        messages={[...messages, mobileReply]}
        latestMessageId={mobileReply.messageId}
      />,
    );
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
  });

  it.each([{ text: '  ' }, { text: '错误提示', kind: 'error' }, {}])(
    'ignores the existing mobile tail when no body will be imported (%j)',
    (payload) => {
      const current = truncatedMobile(payload);
      render(<PicoChatTaskBar {...base} ledger={current} />);
      expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
      expect(mockSync).not.toHaveBeenCalled();
    },
  );

  it('rechecks a missing reply once per terminal event fetch and stops when persisted', () => {
    const refetchMessages = jest.fn().mockResolvedValue({ isError: false });
    const current = ledger();
    const missing = { ...base, messages: messages.slice(0, 1), refetchMessages };
    const { rerender } = render(<PicoChatTaskBar {...missing} ledger={current} />);
    expect(refetchMessages).toHaveBeenCalledTimes(1);
    rerender(<PicoChatTaskBar {...missing} ledger={{ ...current, loading: true }} />);
    expect(refetchMessages).toHaveBeenCalledTimes(1);
    rerender(<PicoChatTaskBar {...missing} ledger={{ ...current, events: [] }} />);
    expect(refetchMessages).toHaveBeenCalledTimes(2);
    rerender(<PicoChatTaskBar {...base} refetchMessages={refetchMessages} ledger={ledger()} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
    expect(refetchMessages).toHaveBeenCalledTimes(2);
  });

  it('restores continue after submitMessage throws', async () => {
    const failure = new Error('send refused');
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    mockSubmitMessage.mockImplementationOnce(() => { throw failure; });
    render(<PicoChatTaskBar {...base} ledger={ledger()} />);
    await act(async () => { fireEvent.click(screen.getByTestId('task-continue-button')); });
    expect(screen.getByRole('alert')).toHaveTextContent('没送出去，再点一次');
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
    expect(report).toHaveBeenCalledWith(failure);
  });

  it('does not offer a first mobile failure without an importable reply', () => {
    const current = ledger({
      task: mobileTask,
      run: { id: 'failed', task_id: mobileTask.id, status: 'failed' },
      statusLabel: '失败',
      continueKind: 'retryable',
    });
    const { rerender } = render(<PicoChatTaskBar {...base} ledger={current} messages={[]} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-reply-retry')).not.toBeInTheDocument();
    rerender(<PicoChatTaskBar {...base} ledger={current} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(mockSync).not.toHaveBeenCalled();
  });

  it('refreshes an undated SSE tail when another tab pauses a new run', async () => {
    const refetchMessages = jest.fn().mockResolvedValue({ isError: false });
    const stale = [messages[0], { ...branchTail, createdAt: undefined }];
    const props = { ...base, messages: stale, refetchMessages };
    const { rerender } = render(<PicoChatTaskBar {...props} ledger={ledger()} />);
    const run = { ...pausedRun, id: 'other', request_message_id: 'new-user', started_at: '2026-12-14T11:00:00Z' };
    const other = ledger({ run });
    refetchMessages.mockClear();
    rerender(<PicoChatTaskBar {...props} ledger={other} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(refetchMessages).toHaveBeenCalledTimes(1);
    const newer = { ...branchTail, messageId: 'new', parentMessageId: 'new-user', createdAt: '2026-12-14T11:01:00Z' };
    const refreshed = { ...props, messages: [...messages, newer], ledger: other };
    rerender(<PicoChatTaskBar {...refreshed} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    mockHistory = messages;
    mockActiveReplyId = newer.messageId;
    mockParentId = newer.parentMessageId;
    rerender(<PicoChatTaskBar {...refreshed} latestMessageId={newer.messageId} />);
    await act(async () => {
      fireEvent.click(screen.getByTestId('task-continue-button'));
    });
    expect(mockSubmitMessage).toHaveBeenCalledTimes(1);
  });

  function Composer() {
    const [sending, setSending] = useState(false);
    const [files, setFiles] = useState(new Map<string, ExtendedFile>());
    useAutoSave({ files, setFiles, isSubmitting: sending, conversationId: mockConversationId });
    mockSubmitMessage.mockImplementation(() => {
      mockFormValues.text = '';
      setSending(true);
    });
    return (
      <>
        <PicoChatTaskBar
          {...base}
          ledger={ledger()}
          isSubmitting={sending}
          canCancelTask={sending}
        />
        <button
          onClick={() => {
            mockRunEnd = { conversationId: mockConversationId };
            clearAllDrafts(mockConversationId);
            setSending(false);
          }}
        >
          结束
        </button>
      </>
    );
  }

  it('never asks to resend an accepted continue when draft storage is full', async () => {
    const { rerender } = render(<Composer />);
    mockFormValues.text = '待发文字';
    const error = new DOMException('quota', 'QuotaExceededError');
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    const save = jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw error;
    });
    try {
      await act(async () => {
        fireEvent.click(screen.getByTestId('task-continue-button'));
      });
      expect(mockSubmitMessage).toHaveBeenCalledTimes(1);
      expect(screen.queryByText('没送出去，再点一次')).not.toBeInTheDocument();
      expect(mockFormValues.text).toBe('待发文字');
      expect(report).toHaveBeenCalledWith(error);
      expect(screen.getByTestId('task-stop-button')).toBeInTheDocument();
      expect(mockShowToast).toHaveBeenCalledWith(
        expect.objectContaining({ message: '已发送，草稿保存失败' }),
      );
      // The app toast provider rerenders when the toast opens.
      rerender(<Composer />);
      expect(mockShowToast).toHaveBeenCalledTimes(1);
    } finally {
      save.mockRestore();
      report.mockRestore();
    }
  });

  it.each(['pause', 'retryable'] as const)(
    'hides continue for ambiguous replies even when one is the active branch (%s)',
    (kind) => {
      const current = ledger(kind === 'pause' ? {} : {
        run: { ...pausedRun, status: 'failed' }, statusLabel: '失败', continueKind: kind,
      });
      const props = { ...base, ledger: current };
      const { rerender } = render(<PicoChatTaskBar {...props} />);
      expect(screen.getByTestId('task-continue-button')).toBeEnabled();
      const sibling = { ...branchTail, messageId: 'regenerated' };
      rerender(<PicoChatTaskBar {...props} messages={[...messages, sibling]} />);
      expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
      rerender(<PicoChatTaskBar {...props} messages={[...messages, sibling]}
        latestMessageId={sibling.messageId} />);
      expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    },
  );

  it('does not reuse the original parent for a rerun with no request message', () => {
    const retry = { ...pausedRun, id: 'retry', request_message_id: null };
    const current = ledger({
      run: retry,
      events: [{
        id: 'created', seq: 1, type: 'run.retry_created', run_id: retry.id,
        payload: { source_run_id: pausedRun.id },
      }],
    });
    render(<PicoChatTaskBar {...base} ledger={current} />);
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-rerun-button')).toBeEnabled();
  });

  it('checks parent uniqueness again after verifying the latest run', async () => {
    render(<PicoChatTaskBar {...base} ledger={ledger()} />);
    mockHistory = [messages[0], { ...branchTail, messageId: 'sibling' }];
    await act(async () => { fireEvent.click(screen.getByTestId('task-continue-button')); });
    expect(mockSubmitMessage).not.toHaveBeenCalled();
  });

  it.each(['conversation', 'branch', 'cache', 'run', 'unmount'])(
    'abandons a pending verification on %s change',
    async (change) => {
      let finish!: (value: 'ok') => void;
      const checking = new Promise<'ok'>((resolve) => {
        finish = resolve;
      });
      const current = ledger({ verifyContinueRun: () => checking });
      const { rerender, unmount } = render(<PicoChatTaskBar {...base} ledger={current} />);
      fireEvent.click(screen.getByTestId('task-continue-button'));
      if (change === 'unmount') {
        unmount();
      } else if (change === 'cache') {
        mockActiveReplyId = 'changed-before-render';
      } else {
        if (change === 'conversation') mockConversationId = 'convo-2';
        const tail = change === 'branch' ? { ...branchTail, messageId: 'other' } : branchTail;
        const next = change === 'run' ? ledger({ run: { ...current.run!, id: 'other' } }) : current;
        rerender(
          <PicoChatTaskBar
            {...base}
            ledger={next}
            latestMessageId={tail.messageId}
            messages={[messages[0], tail]}
          />,
        );
      }
      await act(async () => finish('ok'));
      expect(mockSubmitMessage).not.toHaveBeenCalled();
    },
  );

  it.each([
    [true, '下一条问题'],
    [true, '问'],
    [false, '下一条问题'],
  ] as const)(
    'preserves staged text through useAutoSave (enabled=%s, text=%s)',
    async (enabled, text) => {
      mockSaveDrafts = enabled;
      render(<Composer />);
      mockFormValues.text = text;
      await act(async () => {
        fireEvent.click(screen.getByTestId('task-continue-button'));
      });
      expect(screen.getByTestId('task-stop-button')).toBeInTheDocument();
      expect(mockFormValues.text).toBe(text);
      if (!enabled) expect(localStorage.length).toBe(0);
      fireEvent.click(screen.getByText('结束'));
      expect(mockFormValues.text).toBe(text);
      expect(getDraft(String(Constants.PENDING_CONVO))).toBe('');
      if (enabled) {
        expect(getDraft(mockConversationId)).toBe(text);
      } else {
        expect(localStorage.length).toBe(0);
      }
    },
  );

  it('re-verifies the latest run and does not send when the pause is stale', async () => {
    const verifyContinueRun = jest.fn().mockResolvedValue('stale');
    render(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={ledger({ verifyContinueRun })}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    fireEvent.click(screen.getByTestId('task-continue-button'));
    expect(await screen.findByTestId('task-continue-error')).toHaveTextContent(
      '任务状态有变化，已刷新，请核对后再继续',
    );
    expect(verifyContinueRun).toHaveBeenCalledWith('run-pause');
    expect(mockSubmitMessage).not.toHaveBeenCalled();
  });

  it('does not send when latest-run verification cannot reach the ledger', async () => {
    const verifyContinueRun = jest.fn().mockResolvedValue('error');
    render(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={ledger({ verifyContinueRun })}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    fireEvent.click(screen.getByTestId('task-continue-button'));
    expect(await screen.findByTestId('task-continue-error')).toHaveTextContent(
      '暂时无法确认任务最新状态，请稍后重试',
    );
    expect(mockSubmitMessage).not.toHaveBeenCalled();
  });

  it('hides continue when the current branch tail belongs to an older branch', () => {
    const oldBranchMessages = [
      messages[0],
      {
        ...branchTail,
        messageId: 'msg-old-tail',
        parentMessageId: 'old-user',
        text: '旧分支回复',
        createdAt: '2026-12-14T09:30:00Z',
      },
    ];
    render(
      <PicoChatTaskBar
        refetchMessages={base.refetchMessages}
        isSubmitting={false}
        ledger={ledger()}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-old-tail"
        messages={oldBranchMessages}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
  });

  it('keeps rerun while terminal events are loading or failed without announcing success', () => {
    const loadingLedger = ledger({ statusLabel: null, continueKind: null, eventsStatus: 'loading' });
    const { rerender } = render(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={loadingLedger}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    expect(screen.getByTestId('task-run-bar')).toHaveTextContent('正在确认结果…');
    expect(screen.queryByText('已完成')).not.toBeInTheDocument();
    expect(screen.getByTestId('task-rerun-button')).toHaveTextContent('再跑一次');

    const rerunFailedRun = jest.fn();
    const retryEvents = jest.fn();
    rerender(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={ledger({
          statusLabel: null,
          continueKind: null,
          eventsStatus: 'error',
          eventsError: '任务结果读取失败，请重试',
          retryEvents,
          rerunFailedRun,
        })}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    expect(screen.getByTestId('task-events-error')).toHaveTextContent(
      '任务结果读取失败，请重试',
    );
    expect(screen.queryByText('已完成')).not.toBeInTheDocument();
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '再跑一次' }));
    expect(rerunFailedRun).toHaveBeenCalledWith(pausedRun.id);
    fireEvent.click(screen.getByTestId('task-events-retry'));
    expect(retryEvents).toHaveBeenCalledTimes(1);
  });

  it('does not render continue while a task or stream is active', () => {
    const { rerender } = render(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting
        ledger={ledger()}
        waitingAsk={false}
        canCancelTask
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();

    rerender(
      <PicoChatTaskBar
        refetchMessages={jest.fn()}
        isSubmitting={false}
        ledger={ledger({ continueKind: null, statusLabel: '已完成' })}
        waitingAsk={false}
        canCancelTask={false}
        latestMessageId="msg-tail"
        messages={messages}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
  });

  it('requires a persisted assistant reply for a desktop run with a UTC start', () => {
    const current = ledger({ run: { ...pausedRun, started_at: '2026-12-14T10:00:00' } });
    const { rerender } = render(<PicoChatTaskBar {...base} ledger={current} />);
    expect(screen.getByTestId('task-continue-button')).toBeEnabled();
    rerender(
      <PicoChatTaskBar
        {...base}
        ledger={current}
        messages={[{ ...branchTail, isCreatedByUser: true }]}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
  });
});
