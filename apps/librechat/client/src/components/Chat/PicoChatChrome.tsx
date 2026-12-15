import { useEffect, useLayoutEffect, useRef, useState, type ComponentProps } from 'react';
import { v5 as uuidv5 } from 'uuid';
import type { TMessage } from 'librechat-data-provider';
import { PicoIcon } from '~/components/ui/pico-icons';
import { pauseCodeForRun, type PicoLedgerState } from '~/hooks/Pico/usePicoTaskLedger';
import { useSubmitMessage } from '~/hooks';
import { useChatContext, useChatFormContext } from '~/Providers';
import ChangeConfirmBanner from './ChangeConfirmBanner';
import PaneChatDock from './PaneChatDock';
import PaneHandBack from './PaneHandBack';
import PicoAskBar from './PicoAskBar';
import ResultPanel from './ResultPanel';
import TaskRunBar from './TaskRunBar';

type TaskRunBarProps = ComponentProps<typeof TaskRunBar>;

function parseRunTimestamp(raw?: string | null): number | null {
  const value = String(raw ?? '').trim();
  if (!value) {
    return null;
  }
  const hasZone = /[zZ]|[+-]\d{2}:?\d{2}$/.test(value);
  const parsed = Date.parse(hasZone ? value : `${value}Z`);
  return Number.isNaN(parsed) ? null : parsed;
}

function replyForTask(messages: TMessage[] | null | undefined, ledger: PicoLedgerState) {
  const { task, run, replyRun } = ledger;
  if (task && 'source' in task && task.source === 'mobile' && run) {
    // picoTaskConversation imports one pair per task. A retry may be the
    // first import, or the original pair may already be linked.
    const imported = (id: string) => {
      const messageId = uuidv5(`${id}:assistant`, uuidv5.URL);
      return messages?.find((message) => message.messageId === messageId);
    };
    const reply = imported(run.id) ?? (replyRun && replyRun.id !== run.id && imported(replyRun.id));
    if (reply) {
      return reply;
    }
    const hasBody =
      pauseCodeForRun(run, ledger.events) === 'output.truncated' &&
      ledger.events.some(({ type, run_id, payload }) =>
        run_id === run.id && type === 'message.final' && payload.kind !== 'error' &&
        typeof payload.text === 'string' && payload.text.trim(),
      );
    // Only failures the bridge skips can continue from the preceding turn.
    return run.status === 'failed' && !hasBody ? messages?.at(-1) : undefined;
  }
  // History is ordered by creation. Ledger-only retries have no new reply,
  // so match the first persisted assistant message after the original start.
  const started = parseRunTimestamp(replyRun?.started_at);
  if (started == null) {
    return;
  }
  return messages?.find((message) => {
    if (message.isCreatedByUser !== false) {
      return false;
    }
    const created = parseRunTimestamp(message.createdAt);
    return created != null && created >= started;
  });
}

function TaskRunBarWithContinue({
  ledger,
  setSendFailed,
  ...props
}: TaskRunBarProps & { ledger: PicoLedgerState; setSendFailed: (failed: boolean) => void }) {
  const { submitMessage } = useSubmitMessage();
  const form = useChatFormContext();
  const { conversation, getMessages, latestMessageId } = useChatContext();
  const [continuing, setContinuing] = useState(false);
  const continuingRef = useRef(false);

  // The component is keyed by reply and run. Navigation, changing the
  // sending conversation or starting a rerun invalidates the pending click.
  useLayoutEffect(
    () => () => {
      continuingRef.current = false;
    },
    [conversation?.conversationId, latestMessageId, props.rerunning],
  );

  const handleContinue = async () => {
    if (continuingRef.current || continuing || props.rerunning) {
      return;
    }
    const runId = ledger.run?.id;
    if (!runId) {
      return;
    }
    continuingRef.current = true;
    setSendFailed(false);
    setContinuing(true);
    try {
      const verdict = await ledger.verifyContinueRun(runId);
      if (!continuingRef.current) {
        return;
      }
      if (verdict === 'stale') {
        return { ok: false, message: '任务状态有变化，已刷新，请核对后再继续' };
      }
      if (verdict === 'error') {
        return { ok: false, message: '暂时无法确认任务最新状态，请稍后重试' };
      }
      const reply = replyForTask(getMessages(), ledger);
      if (
        !reply ||
        reply.messageId !== latestMessageId ||
        reply.conversationId !== conversation?.conversationId
      ) {
        return;
      }
      const draft = form.getValues('text');
      try {
        const submitted = submitMessage({
          text: '继续',
          overrideFiles: [],
          overrideQuotes: [],
          overrideManualSkills: [],
        });
        if (submitted === false) {
          setSendFailed(true);
          return;
        }
      } catch (error) {
        console.error(error);
        setSendFailed(true);
        return;
      }
      if (draft) {
        form.setValue('text', draft, { shouldDirty: true });
      }
    } finally {
      continuingRef.current = false;
      setContinuing(false);
    }
  };
  return <TaskRunBar {...props} canContinue continuing={continuing} onContinue={handleContinue} />;
}

export function PicoChatTaskBar({
  isSubmitting,
  ledger,
  waitingAsk,
  canCancelTask,
  cancellableRunId,
  latestMessageId,
  messages,
  refetchMessages,
}: {
  isSubmitting: boolean;
  ledger: PicoLedgerState;
  waitingAsk: boolean;
  canCancelTask: boolean;
  cancellableRunId?: string;
  latestMessageId?: string | null;
  messages?: TMessage[] | null;
  refetchMessages: (options: { cancelRefetch: boolean }) => void;
}) {
  const continueRunId = !canCancelTask && ledger.continueKind ? ledger.run?.id : null;
  const reply = continueRunId ? replyForTask(messages, ledger) : null;
  const needsReply = Boolean(continueRunId && !reply);
  // LibreChat can persist the reply after Pico commits its terminal event.
  // Each successful tail poll or explicit retry publishes a fresh events array.
  useEffect(() => {
    if (needsReply) {
      void refetchMessages({ cancelRefetch: false });
    }
  }, [needsReply, continueRunId, ledger.events, refetchMessages]);

  const [sendFailed, setSendFailed] = useState(false);
  useEffect(() => {
    setSendFailed(false);
  }, [ledger.run?.id, latestMessageId]);
  const runStatus = ledger.run?.status || '';
  const confirming = runStatus === 'succeeded' && ledger.eventsStatus !== 'loaded';
  const showEventsError =
    (runStatus === 'succeeded' || runStatus === 'failed') &&
    ledger.eventsStatus === 'error';
  const canContinue = Boolean(reply?.messageId && reply.messageId === latestMessageId);
  const completedLabel =
    // Terminal ledger labels always surface (even if stream isSubmitting).
    ledger.statusLabel &&
    (ledger.statusLabel.startsWith('已完成') ||
      ledger.statusLabel.startsWith('先停在这里') ||
      ledger.statusLabel.startsWith('失败') ||
      ledger.statusLabel.startsWith('已停止'))
      ? ledger.statusLabel
      : null;
  const taskRunBarProps: TaskRunBarProps = {
    isSubmitting,
    model: ledger.run?.model,
    statusLabel: ledger.statusLabel,
    completedLabel,
    canCancel: canCancelTask,
    cancelling: ledger.cancelling,
    onCancel: () => void ledger.cancelRun(cancellableRunId),
    canRerun: ['failed', 'succeeded', 'cancelled'].includes(runStatus),
    rerunning: ledger.rerunning,
    onRerun: () => void ledger.rerunFailedRun(ledger.run?.id),
    confirming,
    confirmingLabel:
      ledger.eventsStatus === 'error' ? '结果还没读出来，请重试' : '正在确认结果…',
    processHint: waitingAsk
      ? '在等你选'
      : ledger.processHint || (isSubmitting ? '正在检索或作答' : null),
    waitingAsk,
  };
  return (
    <>
      {canContinue ? (
        <TaskRunBarWithContinue
          key={`${reply?.conversationId}:${latestMessageId}:${ledger.run?.id}`}
          {...taskRunBarProps}
          ledger={ledger}
          setSendFailed={setSendFailed}
        />
      ) : (
        <TaskRunBar {...taskRunBarProps} />
      )}
      {sendFailed && (
        <div role="alert" data-testid="task-continue-error" className="text-center text-xs text-red-700">
          没送出去，再点一次
        </div>
      )}
      {showEventsError ? (
        <div
          data-testid="task-events-error"
          className="flex items-center justify-between gap-2 border-b border-amber-200 bg-amber-50 px-4 py-1.5 text-[12px] text-amber-900 dark:border-amber-900/40 dark:bg-amber-950/40 dark:text-amber-100"
        >
          <span>任务结果没读出来：{ledger.eventsError || '请稍后重试'}</span>
          <button
            type="button"
            data-testid="task-events-retry"
            className="shrink-0 rounded-full border border-current px-2 py-0.5 text-[11px] font-medium"
            onClick={() => ledger.retryEvents()}
          >
            重试
          </button>
        </div>
      ) : null}
      {ledger.error ? (
        <div className="border-b border-amber-200 bg-amber-50 px-4 py-1.5 text-[12px] text-amber-900 dark:border-amber-900/40 dark:bg-amber-950/40 dark:text-amber-100">
          账本：{ledger.error}
        </div>
      ) : null}
      <ChangeConfirmBanner taskId={ledger.task?.id} onChanged={ledger.refresh} />
    </>
  );
}

export function PicoChatResultRail({
  showResultPanel,
  resultOpen,
  isLandingPage,
  flatMessages,
  conversationId,
  taskTitle,
  runStatusLabel,
  ledger,
  isSubmitting,
  waitingAsk,
  canCancelTask,
  cancellableRunId,
  onOpen,
  onClose,
}: {
  showResultPanel: boolean;
  resultOpen: boolean;
  isLandingPage: boolean;
  flatMessages: TMessage[] | null;
  conversationId?: string | null;
  taskTitle?: string | null;
  runStatusLabel?: string;
  ledger: PicoLedgerState;
  isSubmitting: boolean;
  waitingAsk: boolean;
  canCancelTask: boolean;
  cancellableRunId?: string;
  onOpen: () => void;
  onClose: () => void;
}) {
  return (
    <>
      {showResultPanel ? (
        <ResultPanel
          messages={flatMessages}
          conversationId={conversationId}
          taskTitle={taskTitle || ledger.task?.title}
          runStatusLabel={runStatusLabel}
          processHint={
            waitingAsk
              ? '在等你选'
              : ledger.processHint ||
                (isSubmitting ? '正在检索或作答' : null)
          }
          picoArtifacts={ledger.artifacts}
          runEvents={ledger.events}
          run={ledger.run}
          canRerun={['failed', 'succeeded', 'cancelled'].includes(
            ledger.run?.status || '',
          )}
          rerunning={ledger.rerunning}
          onRerun={() => void ledger.rerunFailedRun(ledger.run?.id)}
          onClose={onClose}
          aiBusy={canCancelTask}
          onTakeOver={() => void ledger.cancelRun(cancellableRunId)}
          handBack={<PaneHandBack key={ledger.run?.id} />}
          expandedDock={
            <PaneChatDock
              messages={flatMessages}
              processHint={
                waitingAsk
                  ? '在等你选'
                  : ledger.processHint || (isSubmitting ? '正在检索或作答' : null)
              }
              canStop={canCancelTask}
              stopping={ledger.cancelling}
              onStop={() => void ledger.cancelRun(cancellableRunId)}
              askBar={<PicoAskBar run={ledger.run} events={ledger.events} />}
            />
          }
        />
      ) : null}
      {!resultOpen && !isLandingPage ? (
        <button
          type="button"
          // Sit below Header (52px) + TaskRunBar (~44px). top-14 covered「停止任务」.
          className="pico-type-aux pico-type-medium absolute right-3 top-[6.75rem] z-[200] inline-flex h-9 items-center gap-1.5 rounded-lg border border-black/[0.08] bg-white px-3 shadow-sm dark:bg-surface-secondary"
          onClick={onOpen}
          data-testid="result-panel-toggle"
        >
          <PicoIcon name="panel" size="sm" />
          结果区
          {(ledger.artifacts ?? []).filter(
            (a) => !(a.kind === 'doc' && (a.title || '').trim() === '回复摘要'),
          ).length > 0 ? (
            <span
              className="ml-0.5 inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-[#3b6fd9] px-1.5 text-[10px] font-semibold text-white"
              data-testid="result-artifact-count"
              title="可下载文件"
            >
              {
                ledger.artifacts.filter(
                  (a) => !(a.kind === 'doc' && (a.title || '').trim() === '回复摘要'),
                ).length
              }
            </span>
          ) : ledger.processHint ? (
            <span className="ml-0.5 h-2 w-2 rounded-full bg-[#3b6fd9]" aria-hidden />
          ) : null}
        </button>
      ) : null}
    </>
  );
}
