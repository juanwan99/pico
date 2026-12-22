import { useEffect, useLayoutEffect, useRef, useState, type ComponentProps } from 'react';
import { useQueryClient, type QueryClient } from '@tanstack/react-query';
import { QueryKeys } from 'librechat-data-provider';
import { mobileReplyId } from '../../../../api/server/services/picoTaskConversationId';
import type { TMessage } from 'librechat-data-provider';
import { PicoIcon } from '~/components/ui/pico-icons';
import { pauseCodeForRun, type PicoLedgerState } from '~/hooks/Pico/usePicoTaskLedger';
import { PicoHttpError, syncPicoTaskConversations } from '~/data-provider/pico/api';
import { getPicoModelMode } from '~/utils/picoModelPref';
import { useSubmitMessage } from '~/hooks';
import { useChatContext, useChatFormContext } from '~/Providers';
import ChangeConfirmBanner from './ChangeConfirmBanner';
import PaneChatDock from './PaneChatDock';
import PaneHandBack from './PaneHandBack';
import PicoAskBar from './PicoAskBar';
import ResultPanel from './ResultPanel';
import TaskRunBar from './TaskRunBar';

type TaskRunBarProps = ComponentProps<typeof TaskRunBar>;

function isMobile(task: PicoLedgerState['task']) {
  return task && 'source' in task && task.source === 'mobile';
}

// The bridge imports all mobile conversations, including on a partially failed sync.
async function syncMobileConversations(queryClient: QueryClient) {
  let created = 0;
  try {
    ({ created } = await syncPicoTaskConversations(getPicoModelMode()));
  } catch (error) {
    if (error instanceof PicoHttpError) {
      created = error.created;
    }
    throw error;
  } finally {
    if (created > 0) {
      await queryClient.cancelQueries([QueryKeys.allConversations]);
      await queryClient.invalidateQueries([QueryKeys.allConversations]);
    }
  }
}

// undefined means there is no unique target. null means the reply may still be saving.
function persistedReply(
  { task, run, events }: PicoLedgerState,
  messages: TMessage[] | null | undefined,
): TMessage | null | undefined {
  if (!run) {
    return;
  }
  if (!isMobile(task)) {
    if (!run.request_message_id) {
      return;
    }
    const replies = messages?.filter((message) =>
      message.isCreatedByUser === false && message.parentMessageId === run.request_message_id,
    );
    if (replies && replies.length > 1) {
      return;
    }
    return replies?.[0]?.createdAt ? replies[0] : null;
  }
  // The bridge only imports failed runs with a non-error truncated body.
  if (
    run.status === 'failed' &&
    (pauseCodeForRun(run, events) !== 'output.truncated' ||
      !events.some(({ type, run_id, payload }) =>
        run_id === run.id && type === 'message.final' && payload.kind !== 'error' &&
        typeof payload.text === 'string' && payload.text.trim(),
      ))
  ) {
    return;
  }
  const id = mobileReplyId(run.id);
  return messages?.find((message) =>
    message.messageId === id && message.isCreatedByUser === false && message.createdAt,
  ) ?? null;
}

function TaskRunBarWithContinue({
  ledger,
  setSendFailed,
  onSubmitted,
  ...props
}: TaskRunBarProps & {
  ledger: PicoLedgerState;
  setSendFailed: (failed: boolean) => void;
  onSubmitted: (replyId: string) => void;
}) {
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
      const reply = persistedReply(ledger, getMessages());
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
      onSubmitted(reply.messageId);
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
  historyLoading,
  refetchMessages,
}: {
  isSubmitting: boolean;
  ledger: PicoLedgerState;
  waitingAsk: boolean;
  canCancelTask: boolean;
  cancellableRunId?: string;
  latestMessageId?: string | null;
  messages?: TMessage[] | null;
  historyLoading?: boolean;
  refetchMessages: (options: { cancelRefetch: boolean }) => Promise<{
    isError: boolean;
    error: unknown;
  }>;
}) {
  const queryClient = useQueryClient();
  const continueRunId = !canCancelTask && ledger.continueKind ? ledger.run?.id : null;
  const reply = continueRunId ? persistedReply(ledger, messages) : undefined;
  const needsReply = reply === null;
  const [syncFailedRun, setSyncFailedRun] = useState<string | null>(null);
  const [replyRetry, setReplyRetry] = useState(0);
  const mobile = Boolean(isMobile(ledger.task));
  const waitingForHistory = mobile && historyLoading;
  const sync = useRef<{ id: string; retry: number; pending: Promise<unknown> }>();
  // Desktop saves can lag terminal events. The bridge skips already imported tasks,
  // so a successful refresh with no matching mobile reply needs no further prompts.
  const desktopEvents = mobile ? null : ledger.events;
  useEffect(() => {
    if (!needsReply || !continueRunId) {
      return;
    }
    let cancelled = false;
    const refresh = async () => {
      if (mobile) {
        if (sync.current?.id !== continueRunId || sync.current.retry !== replyRetry) {
          sync.current = {
            id: continueRunId,
            retry: replyRetry,
            pending: syncMobileConversations(queryClient),
          };
        }
        await sync.current.pending;
        // React Query can cancel a cached refetch but shares an initial fetch.
        // Once that fetch settles, reuse the import and request fresh history.
        if (cancelled || waitingForHistory) {
          return;
        }
      }
      // A cached chat may still be fetching history from before the import.
      const result = await refetchMessages({ cancelRefetch: mobile });
      if (result.isError) {
        throw result.error;
      }
      if (!cancelled) {
        setSyncFailedRun(null);
      }
    };
    void refresh().catch((error) => {
      if (!cancelled) {
        console.error('Pico task conversation sync failed', error);
        setSyncFailedRun(continueRunId);
      }
    });
    return () => { cancelled = true; };
  }, [needsReply, continueRunId, mobile, desktopEvents, replyRetry, refetchMessages, waitingForHistory, queryClient]);

  const [continuedReplyId, setContinuedReplyId] = useState<string | null>(null);
  useEffect(() => {
    if (!isSubmitting) {
      setContinuedReplyId(null);
    }
  }, [isSubmitting]);
  const [sendFailed, setSendFailed] = useState(false);
  useEffect(() => {
    setSendFailed(false);
  }, [ledger.run?.id, latestMessageId]);
  const runStatus = ledger.run?.status || '';
  const confirming = runStatus === 'succeeded' && ledger.eventsStatus !== 'loaded';
  const showEventsError = ledger.eventsStatus === 'error';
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
  const continuing = Boolean(
    continuedReplyId && messages?.some((message) =>
      message.isCreatedByUser && message.parentMessageId === continuedReplyId &&
      message.messageId === ledger.run?.request_message_id,
    ),
  );
  const taskRunBarProps: TaskRunBarProps = {
    isSubmitting,
    continuing,
    model: ledger.run?.model,
    statusLabel: continuing ? ledger.cloudStatusLabel : ledger.statusLabel,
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
    elapsedStartAtMs: ledger.elapsedStartAtMs,
  };
  return (
    <>
      {canContinue ? (
        <TaskRunBarWithContinue
          key={`${reply?.conversationId}:${latestMessageId}:${ledger.run?.id}`}
          {...taskRunBarProps}
          ledger={ledger}
          setSendFailed={setSendFailed}
          onSubmitted={setContinuedReplyId}
        />
      ) : (
        <TaskRunBar {...taskRunBarProps} />
      )}
      {sendFailed && (
        <div role="alert" data-testid="task-continue-error" className="text-center text-xs text-red-700">
          没送出去，再点一次
        </div>
      )}
      {needsReply && (!mobile || syncFailedRun === continueRunId) && (
        <div className="flex items-center justify-between gap-2 px-4 py-1.5 text-xs">
          {syncFailedRun === continueRunId ? (
            <span role="alert" className="text-red-700">
              {mobile ? '手机任务' : '回复'}同步失败，请重试
            </span>
          ) : (
            <span>还没同步到这次回复</span>
          )}
          <button
            type="button"
            data-testid="task-reply-retry"
            className="rounded-full border border-current px-2 py-0.5"
            onClick={() => setReplyRetry((value) => value + 1)}
          >
            重试同步
          </button>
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
