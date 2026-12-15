import { fireEvent, render, screen } from '@testing-library/react';
import type { PicoLedgerState } from '~/hooks/Pico/usePicoTaskLedger';
import TaskRunBar from '../TaskRunBar';
import { PicoChatTaskBar } from '../PicoChatChrome';

const mockSubmitMessage = jest.fn();

jest.mock('~/utils', () => ({
  cn: (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(' '),
}));

jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: () => null,
}));

jest.mock('~/hooks', () => ({
  useSubmitMessage: () => ({ submitMessage: mockSubmitMessage }),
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
  const ledger = (overrides: Partial<PicoLedgerState> = {}): PicoLedgerState => ({
    task: null,
    run: { id: 'run-pause', task_id: 'task-1', status: 'succeeded' },
    events: [],
    artifacts: [],
    statusLabel: '先停在这里 · 到了单次时长上限',
    continueKind: 'pause',
    processHint: null,
    loading: false,
    error: null,
    refresh: jest.fn(),
    cancelling: false,
    cancelRun: jest.fn().mockResolvedValue(undefined),
    rerunning: false,
    rerunFailedRun: jest.fn().mockResolvedValue(undefined),
    ...overrides,
  });

  beforeEach(() => {
    mockSubmitMessage.mockReset();
  });

  it('submits 继续 and surfaces a retryable hint when the send fails', () => {
    mockSubmitMessage.mockReturnValueOnce(undefined);
    render(
      <PicoChatTaskBar
        isSubmitting={false}
        ledger={ledger()}
        waitingAsk={false}
        canCancelTask={false}
      />,
    );
    const button = screen.getByTestId('task-continue-button');
    fireEvent.click(button);
    expect(mockSubmitMessage).toHaveBeenCalledWith({ text: '继续' });
    expect(screen.queryByTestId('task-continue-error')).not.toBeInTheDocument();

    mockSubmitMessage.mockReturnValueOnce(false);
    fireEvent.click(button);
    expect(mockSubmitMessage).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('task-continue-error')).toHaveTextContent('没送出去，再点一次');
    expect(button).not.toBeDisabled();
  });

  it('does not render continue while a task or stream is active', () => {
    const { rerender } = render(
      <PicoChatTaskBar
        isSubmitting
        ledger={ledger()}
        waitingAsk={false}
        canCancelTask
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();

    rerender(
      <PicoChatTaskBar
        isSubmitting={false}
        ledger={ledger({ continueKind: null, statusLabel: '已完成' })}
        waitingAsk={false}
        canCancelTask={false}
      />,
    );
    expect(screen.queryByTestId('task-continue-button')).not.toBeInTheDocument();
  });
});
