import { useLayoutEffect, useRef, useState, type ComponentProps } from 'react';
import { useRecoilValue } from 'recoil';
import { Constants, LocalStorageKeys, type TMessage } from 'librechat-data-provider';
import { PicoIcon } from '~/components/ui/pico-icons';
import type { PicoLedgerState } from '~/hooks/Pico/usePicoTaskLedger';
import type { PicoRun } from '~/data-provider/pico/api';
import { useSubmitMessage } from '~/hooks';
import { useChatContext, useChatFormContext } from '~/Providers';
import store from '~/store';
import { encodeBase64 } from '~/utils/drafts';
import ChangeConfirmBanner from './ChangeConfirmBanner';
import PaneChatDock from './PaneChatDock';
import PaneHandBack from './PaneHandBack';
import PicoAskBar from './PicoAskBar';
import ResultPanel from './ResultPanel';
import TaskRunBar from './TaskRunBar';

type TaskRunBarProps = ComponentProps<typeof TaskRunBar>;

const ACTIVE_RUN_STATUSES = new Set(['queued', 'running', 'preparing']);

function parseRunTimestamp(raw?: string | null): number | null {
  const value = String(raw ?? '').trim();
  if (!value) {
    return null;
  }
  const hasZone = /[zZ]|[+-]\d{2}:?\d{2}$/.test(value);
  const parsed = Date.parse(hasZone ? value : `${value}Z`);
  return Number.isNaN(parsed) ? null : parsed;
}

/**
 * SSE appends the reply without createdAt. Compare the selected branch's
 * tail ID with the reply in the flat history, including regenerated siblings.
 * A persisted timestamp can also rule out an out-of-date message cache.
 */
export function runMatchesBranchTail(
  run: PicoRun | null | undefined,
  tail:
    | { messageId?: string | null; isCreatedByUser?: boolean; createdAt?: string | null }
    | null
    | undefined,
  replyId: string | undefined,
): boolean {
  if (
    !run ||
    !tail?.messageId ||
    tail.messageId !== replyId ||
    ACTIVE_RUN_STATUSES.has(run.status) ||
    tail.isCreatedByUser !== false
  ) {
    return false;
  }
  const runStarted = parseRunTimestamp(run.started_at);
  const tailCreated = parseRunTimestamp(tail.createdAt);
  return tailCreated == null || runStarted == null || tailCreated >= runStarted;
}

// Flat history is in reply order. A rerun doesn't append a message.
function replyForTask(messages: TMessage[] | null | undefined, newerReplies: number) {
  const replies = messages?.filter((message) => !message.isCreatedByUser);
  return replies?.[replies.length - 1 - newerReplies];
}

function TaskRunBarWithContinue({
  ledger,
  ...props
}: TaskRunBarProps & { ledger: PicoLedgerState }) {
  const { submitMessage } = useSubmitMessage();
  const form = useChatFormContext();
  const { conversation, files, getMessages, latestMessageId } = useChatContext();
  const saveDrafts = useRecoilValue(store.saveDrafts);
  const [continuing, setContinuing] = useState(false);
  const continuingRef = useRef(false);
  const composer = useRef({ files, saveDrafts });
  composer.current = { files, saveDrafts };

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
      return false;
    }
    const runId = ledger.run?.id;
    if (!runId) {
      return false;
    }
    continuingRef.current = true;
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
      const reply = replyForTask(getMessages(), ledger.newerReplies);
      if (
        !reply ||
        reply.messageId !== latestMessageId ||
        reply.conversationId !== conversation?.conversationId
      ) {
        return;
      }
      const draft = form.getValues('text');
      const submitted = submitMessage({
        text: '继续',
        overrideFiles: [],
        overrideQuotes: [],
        overrideManualSkills: [],
      });
      if (submitted === false) {
        return false;
      }
      if (draft) {
        form.setValue('text', draft, { shouldDirty: true });
      }
      // useAutoSave switches both drafts to PENDING_CONVO during the
      // stream and migrates them back after SSE clears the old keys.
      if (composer.current.saveDrafts) {
        // Transfer even one character: setDraft treats it as an empty edit.
        const pending = Constants.PENDING_CONVO;
        localStorage.setItem(LocalStorageKeys.TEXT_DRAFT + pending, encodeBase64(draft));
        const fileIds = Array.from(composer.current.files.keys());
        localStorage.setItem(LocalStorageKeys.FILES_DRAFT + pending, JSON.stringify(fileIds));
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
}: {
  isSubmitting: boolean;
  ledger: PicoLedgerState;
  waitingAsk: boolean;
  canCancelTask: boolean;
  cancellableRunId?: string;
  latestMessageId?: string | null;
  messages?: TMessage[] | null;
}) {
  const branchTail = latestMessageId
    ? (messages ?? []).find((message) => message.messageId === latestMessageId) ?? null
    : null;
  const reply = ledger.continueKind ? replyForTask(messages, ledger.newerReplies) : null;
  const branchMatches = runMatchesBranchTail(ledger.replyRun, branchTail, reply?.messageId);
  const runStatus = ledger.run?.status || '';
  const confirming = runStatus === 'succeeded' && ledger.eventsStatus !== 'loaded';
  const showEventsError =
    (runStatus === 'succeeded' || runStatus === 'failed') &&
    ledger.eventsStatus === 'error';
  const canContinue =
    !canCancelTask &&
    !confirming &&
    ledger.eventsStatus !== 'error' &&
    Boolean(ledger.continueKind) &&
    branchMatches;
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
    canRerun:
      ['failed', 'cancelled'].includes(runStatus) ||
      (runStatus === 'succeeded' && ledger.eventsStatus === 'loaded'),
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
          key={`${branchTail?.conversationId}:${latestMessageId}:${ledger.run?.id}`}
          {...taskRunBarProps}
          ledger={ledger}
        />
      ) : (
        <TaskRunBar {...taskRunBarProps} />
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
