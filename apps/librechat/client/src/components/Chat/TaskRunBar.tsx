/**
 * Center column run status strip: 等待回复 / 已完成 + 档位/duration.
 */
import { memo, useEffect, useState } from 'react';
import { PicoIcon } from '~/components/ui/pico-icons';
import { cn } from '~/utils';
import { leaksToTeacher } from '~/utils/picoTeacherText';
import RunLoadingIndicator from './RunLoadingIndicator';

function TaskRunBar({
  isSubmitting,
  completedLabel,
  model,
  statusLabel,
  canCancel,
  cancelling,
  onCancel,
  canRerun,
  rerunning,
  onRerun,
  canContinue,
  continuing,
  onContinue,
  confirming,
  confirmingLabel,
  processHint,
  waitingAsk,
}: {
  isSubmitting: boolean;
  completedLabel?: string | null;
  model?: string | null;
  statusLabel?: string | null;
  processHint?: string | null;
  waitingAsk?: boolean;
  canCancel?: boolean;
  cancelling?: boolean;
  onCancel?: () => void;
  canRerun?: boolean;
  rerunning?: boolean;
  onRerun?: () => void;
  canContinue?: boolean;
  continuing?: boolean;
  onContinue?: () =>
    | void
    | boolean
    | { ok: boolean; message?: string }
    | Promise<void | boolean | { ok: boolean; message?: string }>;
  confirming?: boolean;
  confirmingLabel?: string;
}) {
  const failed = Boolean(statusLabel?.startsWith('失败') || completedLabel?.startsWith('失败'));
  const cancelled = Boolean(
    statusLabel?.startsWith('已停止') ||
      completedLabel?.startsWith('已停止') ||
      statusLabel?.startsWith('已取消') ||
      completedLabel?.startsWith('已取消'),
  );
  const paused = Boolean(
    statusLabel?.startsWith('先停在这里') || completedLabel?.startsWith('先停在这里'),
  );
  const rerunLabel = rerunning ? '重新运行中' : '重新运行';
  // Terminal (失败/已停止) must win over local isSubmitting so we never keep
  // a permanent「正在准备」strip after ledger already failed (e.g. API restart).
  const showFailed = failed && !canCancel;
  const showCancelled = cancelled && !canCancel && !showFailed;
  const showPaused = paused && !canCancel && !showFailed;
  const showSubmitting =
    Boolean(isSubmitting) && !canCancel && !showFailed && !showCancelled && !showPaused;
  const [continueFailed, setContinueFailed] = useState<string | null>(null);

  useEffect(() => {
    setContinueFailed(null);
  }, [canContinue, completedLabel, statusLabel]);

  const handleContinueOutcome = (
    result: void | boolean | { ok: boolean; message?: string },
  ) => {
    if (result === false) {
      setContinueFailed('没送出去，再点一次');
    } else if (result && typeof result === 'object' && result.ok === false) {
      setContinueFailed(result.message || '没送出去，再点一次');
    }
  };

  const handleContinue = () => {
    if (!canContinue || continuing || rerunning || !onContinue) {
      return;
    }
    setContinueFailed(null);
    try {
      const result = onContinue();
      if (result && typeof (result as Promise<unknown>).then === 'function') {
        void (result as Promise<void | boolean | { ok: boolean; message?: string }>)
          .then(handleContinueOutcome)
          .catch(() => setContinueFailed('没送出去，再点一次'));
        return;
      }
      handleContinueOutcome(result as void | boolean | { ok: boolean; message?: string });
    } catch {
      setContinueFailed('没送出去，再点一次');
    }
  };

  const continueButton =
    canContinue ? (
      <button
        type="button"
        data-testid="task-continue-button"
        className="inline-flex shrink-0 items-center gap-1 rounded-full bg-[color:var(--pico-accent)] px-2.5 py-1 text-[12px] font-medium text-[color:var(--pico-cta-fg)] hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-60"
        onClick={handleContinue}
        disabled={continuing || rerunning}
        aria-busy={continuing || rerunning || undefined}
      >
        <PicoIcon name="arrow" size="sm" />
        继续生成
      </button>
    ) : null;
  const continueError = continueFailed ? (
    <span
      role="alert"
      data-testid="task-continue-error"
      className="shrink-0 text-[11px] font-medium text-[#9a3b3b]"
    >
      {continueFailed}
    </span>
  ) : null;
  const rerunSecondary =
    canRerun && canContinue ? (
      <button
        type="button"
        data-testid="task-rerun-button"
        className="inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-1 text-[12px] font-medium text-[#3b6fd9] hover:underline disabled:cursor-not-allowed disabled:opacity-60"
        onClick={onRerun}
        disabled={rerunning || continuing}
        aria-busy={rerunning || continuing || undefined}
      >
        <PicoIcon name="refresh" size="sm" />
        {rerunLabel}
      </button>
    ) : null;

  return (
    <div
      className="relative z-[210] mt-[52px] flex min-h-11 shrink-0 items-center justify-center overflow-hidden border-b border-black/[0.06] bg-[color:var(--pico-surface)] py-1 text-[color:var(--pico-ink)] dark:border-[color:var(--pico-line)]"
      data-testid="task-run-bar"
    >
      <div
        className="flex w-full max-w-[797px] items-center gap-2 px-2 sm:px-0"
        data-testid="task-run-column"
      >
      <div className="min-w-0 flex-1 overflow-hidden">
        {model && !leaksToTeacher(model) ? (
          <p className="truncate text-[11px] text-[#8c8c8c]">档位 {model}</p>
        ) : null}
        {processHint &&
        !waitingAsk &&
        !showFailed &&
        !showCancelled &&
        !paused &&
        !confirming &&
        !completedLabel?.startsWith('已完成') ? (
          <p className="truncate text-[11px] text-[#3b6fd9]" data-testid="task-process-hint">
            {processHint}
          </p>
        ) : null}
      </div>
      {canCancel && waitingAsk ? (
        <>
          <span
            role="status"
            data-testid="task-waiting-ask"
            className="inline-flex items-center rounded-full bg-[#e8f1ff] px-2.5 py-1 text-[12px] font-medium text-[#1a3a7a]"
          >
            在等你选
          </span>
          <button
            type="button"
            data-testid="task-stop-button"
            title="取消云端任务（真停止，与输入区「停止生成」不同）"
            aria-label="停止云端任务"
            className="relative z-[230] inline-flex shrink-0 items-center gap-1 rounded-full border border-black/[0.08] bg-white px-2.5 py-1.5 text-[12px] font-medium text-[#6b3f3f] hover:bg-[#fdeeee] disabled:cursor-not-allowed disabled:opacity-60 dark:bg-surface-secondary"
            onClick={onCancel}
            disabled={cancelling}
            aria-busy={cancelling || undefined}
          >
            <PicoIcon name="stop" size="sm" />
            {cancelling ? '停止中' : '停止任务'}
          </button>
        </>
      ) : canCancel ? (
        <>
          <RunLoadingIndicator className="rounded-full bg-[#edf1f4] px-2.5 py-1 text-[12px] font-medium text-[#3d3d3d]" />
          <button
            type="button"
            data-testid="task-stop-button"
            title="取消云端任务（真停止，与输入区「停止生成」不同）"
            aria-label="停止云端任务"
            className="relative z-[230] inline-flex shrink-0 items-center gap-1 rounded-full border border-black/[0.08] bg-white px-2.5 py-1.5 text-[12px] font-medium text-[#6b3f3f] hover:bg-[#fdeeee] disabled:cursor-not-allowed disabled:opacity-60 dark:bg-surface-secondary"
            onClick={onCancel}
            disabled={cancelling}
            aria-busy={cancelling || undefined}
          >
            <PicoIcon name="stop" size="sm" />
            {cancelling ? '停止中' : '停止任务'}
          </button>
        </>
      ) : showFailed ? (
        <div className="flex min-w-0 items-center gap-2">
          <span className="inline-flex min-w-0 max-w-[240px] items-center gap-1.5 rounded-full bg-[#fdeeee] px-2.5 py-1 text-[12px] font-medium text-[#9a3b3b]">
            <PicoIcon name="help" size="sm" className="shrink-0" />
            <span className="truncate">{completedLabel || statusLabel || '失败'}</span>
          </span>
          {continueButton}
          {rerunSecondary}
          {continueError}
          {canRerun && !canContinue && (
            <button
              type="button"
              data-testid="task-rerun-button"
              className="inline-flex shrink-0 items-center gap-1 rounded-full border border-black/[0.08] bg-white px-2.5 py-1 text-[12px] font-medium text-[#3d3d3d] hover:bg-[#f3f3f3] disabled:cursor-not-allowed disabled:opacity-60 dark:bg-surface-secondary"
              onClick={onRerun}
              disabled={rerunning}
              aria-busy={rerunning || undefined}
            >
              <PicoIcon name="refresh" size="sm" />
              {rerunLabel}
            </button>
          )}
        </div>
      ) : showCancelled ? (
        <span className="inline-flex max-w-[50%] items-center gap-1.5 rounded-full bg-[#f3f3f3] px-2.5 py-1 text-[12px] font-medium text-[#6b6b6b]">
          <PicoIcon name="help" size="sm" className="shrink-0" />
          <span className="truncate">{completedLabel || statusLabel || '已停止'}</span>
        </span>
      ) : showPaused ? (
        <div className="flex min-w-0 items-center gap-2">
          <span className="inline-flex min-w-0 max-w-[320px] items-center gap-1.5 rounded-full bg-[color:var(--pico-amber-wash)] px-2.5 py-1 text-[12px] font-medium text-[color:var(--pico-amber)]">
            <PicoIcon name="clock" size="sm" className="shrink-0" />
            <span className="truncate">{completedLabel || statusLabel || '先停在这里'}</span>
          </span>
          {continueButton}
          {rerunSecondary}
          {continueError}
          {canRerun && !canContinue && (
            <button
              type="button"
              data-testid="task-rerun-button"
              className="inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-1 text-[12px] font-medium text-[#3b6fd9] hover:underline disabled:cursor-not-allowed disabled:opacity-60"
              onClick={onRerun}
              disabled={rerunning}
              aria-busy={rerunning || undefined}
            >
              <PicoIcon name="refresh" size="sm" />
              {rerunLabel}
            </button>
          )}
        </div>
      ) : confirming && !canCancel ? (
        <RunLoadingIndicator
          label={confirmingLabel || '正在确认结果…'}
          className="rounded-full bg-[#edf1f4] px-2.5 py-1 text-[12px] font-medium text-[#3d3d3d]"
        />
      ) : showSubmitting ? (
        <RunLoadingIndicator className="rounded-full bg-[#edf1f4] px-2.5 py-1 text-[12px] font-medium text-[#3d3d3d]" />
      ) : completedLabel ? (
        <div className="flex min-w-0 items-center gap-2">
          <span className="inline-flex min-w-0 max-w-[240px] items-center gap-1.5 rounded-full bg-[#eef7ee] px-2.5 py-1 text-[12px] font-medium text-[#2d6a3e]">
            <PicoIcon name="check" size="sm" className="shrink-0" />
            <span className="truncate">{completedLabel}</span>
          </span>
          {canRerun ? (
            <button
              type="button"
              data-testid="task-rerun-button"
              className="inline-flex shrink-0 items-center gap-1 rounded-full border border-black/[0.08] bg-white px-2.5 py-1 text-[12px] font-medium text-[#3d3d3d] hover:bg-[#f3f3f3] disabled:cursor-not-allowed disabled:opacity-60 dark:bg-surface-secondary"
              onClick={onRerun}
              disabled={rerunning}
              aria-busy={rerunning || undefined}
            >
              <PicoIcon name="refresh" size="sm" />
              {rerunning ? '重新运行中' : '再跑一次'}
            </button>
          ) : null}
        </div>
      ) : (
        <span
          className={cn(
            'inline-flex items-center rounded-full bg-[#f3f3f3] px-2.5 py-1 text-[12px] text-[#6b6b6b]',
          )}
        >
          就绪
        </span>
      )}
      </div>
    </div>
  );
}

export default memo(TaskRunBar);
