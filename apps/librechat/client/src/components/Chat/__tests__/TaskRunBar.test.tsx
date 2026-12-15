import { fireEvent, render, screen } from '@testing-library/react';
import type { PicoLedgerState } from '~/hooks/Pico/usePicoTaskLedger';
import TaskRunBar from '../TaskRunBar';
import { PicoChatTaskBar, runMatchesBranchTail } from '../PicoChatChrome';

const mockSubmitMessage = jest.fn();
const mockFormValues = { text: '' };
const mockGetValues = jest.fn((name: 'text') => mockFormValues[name]);
const mockSetValue = jest.fn((name: 'text', value: string) => {
  mockFormValues[name] = value;
});
const mockSetDraft = jest.fn();

jest.mock('~/utils', () => ({
  cn: (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(' '),
}));

jest.mock('~/utils/drafts', () => ({
  setDraft: (...args: unknown[]) => mockSetDraft(...args),
}));

jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: () => null,
}));

jest.mock('~/hooks', () => ({
  useSubmitMessage: () => ({ submitMessage: mockSubmitMessage }),
}));

jest.mock('~/Providers', () => ({
  useOptionalChatFormContext: () => ({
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

  it('still spins 等待回复 when the model is actually generating', () => {
    render(<TaskRunBar isSubmitting canCancel />);
    expect(screen.getByRole('status')).toHaveTextContent('等待回复');
    expect(screen.queryByTestId('task-waiting-ask')).not.toBeInTheDocument();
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
  const ledger = (overrides: Partial<PicoLedgerState> = {}): PicoLedgerState => ({
    task: null,
    run: {
      id: 'run-pause',
      task_id: 'task-1',
      status: 'succeeded',
      started_at: runStartedAt,
    },
    events: [],
    artifacts: [],
    statusLabel: '先停在这里 · 到了单次时长上限',
    continueKind: 'pause',
    eventsStatus: 'loaded',
    eventsError: null,
    processHint: null,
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
    mockSubmitMessage.mockReset();
    mockGetValues.mockClear();
    mockSetValue.mockClear();
    mockSetDraft.mockClear();
    mockFormValues.text = '';
  });

  it('submits 继续 and surfaces a retryable hint when the send fails', async () => {
    mockSubmitMessage.mockReturnValueOnce(undefined);
    render(
      <PicoChatTaskBar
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
    expect(mockSetDraft).toHaveBeenCalledWith({
      id: expect.any(String),
      value: '还没发出去的草稿',
    });
  });

  it('re-verifies the latest run and does not send when the pause is stale', async () => {
    const verifyContinueRun = jest.fn().mockResolvedValue('stale');
    render(
      <PicoChatTaskBar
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
        text: '旧分支回复',
        createdAt: '2026-12-14T09:30:00Z',
      },
    ];
    render(
      <PicoChatTaskBar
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

  it('hides completed and rerun while terminal events are still loading or failed', () => {
    const loadingLedger = ledger({ statusLabel: null, continueKind: null, eventsStatus: 'loading' });
    const { rerender } = render(
      <PicoChatTaskBar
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
    expect(screen.queryByTestId('task-rerun-button')).not.toBeInTheDocument();

    const retryEvents = jest.fn();
    rerender(
      <PicoChatTaskBar
        isSubmitting={false}
        ledger={ledger({
          statusLabel: null,
          continueKind: null,
          eventsStatus: 'error',
          eventsError: '任务结果读取失败，请重试',
          retryEvents,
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
    fireEvent.click(screen.getByTestId('task-events-retry'));
    expect(retryEvents).toHaveBeenCalledTimes(1);
  });

  it('does not render continue while a task or stream is active', () => {
    const { rerender } = render(
      <PicoChatTaskBar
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
});

describe('runMatchesBranchTail (#1607)', () => {
  const run = {
    id: 'run-pause',
    task_id: 'task-1',
    status: 'succeeded',
    started_at: '2026-12-14T10:00:00',
    ended_at: '2026-12-14T10:05:00',
  };

  it('accepts only an assistant branch tail created at or after the run started', () => {
    expect(
      runMatchesBranchTail(run, {
        messageId: 'a1',
        isCreatedByUser: false,
        createdAt: '2026-12-14T10:06:00Z',
      }),
    ).toBe(true);
    expect(
      runMatchesBranchTail(run, {
        messageId: 'a-old',
        isCreatedByUser: false,
        createdAt: '2026-12-14T09:30:00Z',
      }),
    ).toBe(false);
    expect(
      runMatchesBranchTail(run, {
        messageId: 'u1',
        isCreatedByUser: true,
        createdAt: '2026-12-14T10:06:00Z',
      }),
    ).toBe(false);
    expect(runMatchesBranchTail(run, { messageId: 'no-time' })).toBe(false);
  });
});
