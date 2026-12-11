import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRecoilValue } from 'recoil';
import { useForm } from 'react-hook-form';
import { Spinner } from '@librechat/client';
import { PicoIcon } from '~/components/ui/pico-icons';
import { useParams } from 'react-router-dom';
import { Constants, buildTree } from 'librechat-data-provider';
import type { TChatProject, TMessage } from 'librechat-data-provider';
import type { ChatFormValues } from '~/common';
import {
  useAddedResponse,
  useResumeOnLoad,
  useAdaptiveSSE,
  useChatHelpers,
  useQueueDrain,
  useLocalize,
} from '~/hooks';
import { ChatContext, AddedChatContext, ChatFormProvider, useFileMapContext } from '~/Providers';
import ConversationStarters from './Input/ConversationStarters';
import { useGetMessagesByConvoId } from '~/data-provider';
import ProjectLandingChip from './ProjectLandingChip';
import MessagesView from './Messages/MessagesView';
import Presentation from './Presentation';
import ChatForm from './Input/ChatForm';
import { ComposerMaterialsPanel } from './ComposerMaterials';
import { useComposerMaterials } from '~/hooks/Pico/useComposerMaterials';
import Landing from './Landing';
import MainDeliveryStrip from './MainDeliveryStrip';
import PicoAskBar from './PicoAskBar';
import PaneChatDock from './PaneChatDock';
import PaneHandBack from './PaneHandBack';
import ResultPanel from './ResultPanel';
import TaskRunBar from './TaskRunBar';
import ChangeConfirmBanner from './ChangeConfirmBanner';
import Header from './Header';
import Footer from './Footer';
import { cn } from '~/utils';
import { isUnnamedConvoTitle } from '~/utils/picoConvoTitle';
import store from '~/store';
import {
  PicoTaskLedgerContext,
  processStepLines,
  usePicoTaskLedger,
} from '~/hooks/Pico/usePicoTaskLedger';
import { PicoRunStepsContext } from '~/hooks/Pico/PicoRunStepsContext';
import { PointsMeterProvider } from '~/hooks/Pico/usePointsMeter';
import { collectPicoSandboxSession } from '~/utils/picoSandboxSession';
import { isAskUserWaiting } from '~/utils/picoAskPrompt';
import { resolveLedgerConversationId } from '~/utils/picoLedgerConvo';
import {
  latestUserOpenOfficeIntent,
  latestUserOpenWebsiteIntent,
} from '~/utils/picoOpenInPane';

function LoadingSpinner() {
  return (
    <div className="relative flex-1 overflow-hidden overflow-y-auto">
      <div className="relative flex h-full items-center justify-center">
        <Spinner className="text-text-primary" />
      </div>
    </div>
  );
}

function ChatView({ index = 0, project }: { index?: number; project?: TChatProject }) {
  const { conversationId } = useParams();
  const localize = useLocalize();
  const rootSubmission = useRecoilValue(store.submissionByIndex(index));
  const isSubmitting = useRecoilValue(store.isSubmittingFamily(index));
  const centerFormOnLanding = useRecoilValue(store.centerFormOnLanding);

  const methods = useForm<ChatFormValues>({
    defaultValues: { text: '' },
  });

  const fileMap = useFileMapContext();

  const {
    data: messagesTree = null,
    isLoading,
    isFetching,
  } = useGetMessagesByConvoId(
    conversationId ?? '',
    {
      select: useCallback(
        (data: TMessage[]) => {
          const dataTree = buildTree({ messages: data, fileMap });
          return dataTree?.length === 0 ? null : (dataTree ?? null);
        },
        [fileMap],
      ),
      enabled: !!conversationId && conversationId !== Constants.SEARCH,
      /** Refetch stale caches on mount: navigation invalidates (not removes)
       * messages now, so a warm conversation renders instantly from cache and
       * reconciles in the background instead of unmounting into a spinner. */
      refetchOnMount: true,
    },
    { isStreaming: isSubmitting },
  );

  const chatHelpers = useChatHelpers(index, conversationId);
  const addedChatHelpers = useAddedResponse();

  useAdaptiveSSE(rootSubmission, chatHelpers, false, index);

  // Auto-resume if navigating back to conversation with active job.
  // Wait for messages to load AND the warm-cache background revalidation to
  // settle: a stale invalidated cache mounts with isLoading false while the
  // refetch is in flight, and resume must not build from (or race) it.
  useResumeOnLoad(conversationId, chatHelpers.getMessages, index, !isLoading && !isFetching);

  // Auto-send queued follow-up messages once a run finishes cleanly.
  useQueueDrain(index, conversationId, chatHelpers.ask);

  let content: JSX.Element | null | undefined;
  const isLandingPage =
    (!messagesTree || messagesTree.length === 0) &&
    (conversationId === Constants.NEW_CONVO || !conversationId);
  const isNavigating = (!messagesTree || messagesTree.length === 0) && conversationId != null;
  const isProjectLandingPage = isLandingPage && project != null;
  const [compactResult, setCompactResult] = useState(
    () => typeof window !== 'undefined' && window.matchMedia('(max-width: 1024px)').matches,
  );
  const [resultOpen, setResultOpen] = useState(false);
  const materials = useComposerMaterials();
  const flatMessages = useMemo(
    () => chatHelpers.getMessages?.() ?? null,
    [chatHelpers, messagesTree, isSubmitting],
  );
  const websiteIntent = useMemo(
    () => latestUserOpenWebsiteIntent(flatMessages),
    [flatMessages],
  );
  const officeIntent = useMemo(
    () => latestUserOpenOfficeIntent(flatMessages),
    [flatMessages],
  );
  const openPaneIntent = Boolean(websiteIntent || officeIntent);
  const openPaneIntentRef = useRef(openPaneIntent);
  openPaneIntentRef.current = openPaneIntent;
  const taskTitle = !isUnnamedConvoTitle(chatHelpers.conversation?.title)
    ? chatHelpers.conversation?.title
    : undefined;
  const assistantMessageIds = useMemo(() => {
    const ids: string[] = [];
    for (const msg of flatMessages ?? []) {
      if (msg && !msg.isCreatedByUser && msg.messageId) {
        ids.push(msg.messageId);
      }
    }
    return ids;
  }, [flatMessages]);
  const latestAssistantMessageId = assistantMessageIds.length
    ? assistantMessageIds[assistantMessageIds.length - 1]
    : null;
  const ledgerConversationId = resolveLedgerConversationId(
    conversationId,
    chatHelpers.conversation?.conversationId,
  );
  const ledger = usePicoTaskLedger(ledgerConversationId, isSubmitting);
  const replyLedger = useMemo(
    () => ({
      conversationId: ledgerConversationId,
      messageIds: assistantMessageIds,
      messages: flatMessages,
      replyRuns: ledger.replyRuns,
      run: ledger.run,
    }),
    [ledgerConversationId, assistantMessageIds, flatMessages, ledger.replyRuns, ledger.run],
  );
  const runActive = ['queued', 'running', 'preparing'].includes(ledger.run?.status || '');
  const cancellableRunId = runActive ? ledger.run?.id : undefined;
  const runSteps = useMemo(
    () => ({ active: runActive, lines: processStepLines(ledger.events) }),
    [runActive, ledger.events],
  );
  // Show task-bar「停止任务」whenever stream is live or ledger run is active.
  // Distinct from input-bar「停止生成」(screen-only).
  const canCancelTask = Boolean(cancellableRunId) || isSubmitting;
  const waitingAsk = isAskUserWaiting(ledger.run, ledger.events);
  const runStatusLabel = ledger.statusLabel ?? (isSubmitting ? '仍在处理…' : undefined);
  const showResultPanel = resultOpen && !isLandingPage && conversationId !== Constants.SEARCH;

  useEffect(() => {
    const media = window.matchMedia('(max-width: 1024px)');
    const syncResultLayout = (event: MediaQueryListEvent) => {
      setCompactResult(event.matches);
      // Keep the rail if the teacher just asked to open a site/browser.
      if (event.matches && !openPaneIntentRef.current) {
        setResultOpen(false);
      }
    };
    media.addEventListener('change', syncResultLayout);
    return () => media.removeEventListener('change', syncResultLayout);
  }, []);

  // Open the right rail when the teacher asked to open a site/browser, or
  // when the ledger already has something to show. Idle chat stays closed.
  useEffect(() => {
    if (openPaneIntent) {
      setResultOpen(true);
      return;
    }
    if (
      compactResult ||
      isLandingPage ||
      !ledgerConversationId ||
      ledgerConversationId === Constants.NEW_CONVO
    ) {
      return;
    }
    const realArtifacts = (ledger.artifacts ?? []).filter(
      (item) => !(item.kind === 'doc' && (item.title || '').trim() === '回复摘要'),
    );
    if (realArtifacts.length > 0 || collectPicoSandboxSession(ledger.events)) {
      setResultOpen(true);
    }
  }, [compactResult, isLandingPage, ledgerConversationId, ledger.artifacts, ledger.events, openPaneIntent]);

  if (isLoading && conversationId !== Constants.NEW_CONVO) {
    content = <LoadingSpinner />;
  } else if ((isLoading || isNavigating) && !isLandingPage) {
    content = <LoadingSpinner />;
  } else if (!isLandingPage) {
    content = <MessagesView messagesTree={messagesTree} />;
  } else {
    content = (
      <Landing centerFormOnLanding={centerFormOnLanding}>
        {isProjectLandingPage && project ? <ProjectLandingChip project={project} /> : null}
        <PicoAskBar run={ledger.run} events={ledger.events} />
      </Landing>
    );
  }

  const chatFormPlaceholder =
    isProjectLandingPage && project
      ? localize('com_ui_new_chat_in_project', { name: project.name })
      : localize('com_ui_task_input_placeholder');

  return (
    <ChatFormProvider {...methods}>
      <ChatContext.Provider value={chatHelpers}>
        <AddedChatContext.Provider value={addedChatHelpers}>
          <PointsMeterProvider
            runId={ledger.run?.id}
            runStatus={ledger.run?.status}
            latestAssistantMessageId={latestAssistantMessageId}
            assistantMessageIds={assistantMessageIds}
            conversationId={conversationId}
          >
          <PicoRunStepsContext.Provider value={runSteps}>
          <PicoTaskLedgerContext.Provider value={replyLedger}>
          <Presentation>
            <div className="relative flex h-full w-full flex-col">
              <div className="flex min-h-0 flex-1 flex-row">
                <div
                  className={cn(
                    'relative flex min-w-0 flex-1 flex-col',
                    isLandingPage
                      ? 'pico-wb-stage h-full min-h-0 items-stretch bg-[color:var(--pico-shell)]'
                      : 'h-full overflow-hidden bg-[color:var(--pico-shell)]',
                  )}
                >
                  {!isLandingPage && (
                    <>
                      <Header />
                      <TaskRunBar
                        isSubmitting={isSubmitting}
                        model={ledger.run?.model}
                        statusLabel={ledger.statusLabel}
                        completedLabel={
                          // Terminal ledger labels always surface (even if stream isSubmitting).
                          ledger.statusLabel &&
                          (ledger.statusLabel.startsWith('已完成') ||
                            ledger.statusLabel.startsWith('失败') ||
                            ledger.statusLabel.startsWith('已停止'))
                            ? ledger.statusLabel
                            : null
                        }
                        canCancel={canCancelTask}
                        cancelling={ledger.cancelling}
                        onCancel={() => void ledger.cancelRun(cancellableRunId)}
                        canRerun={['failed', 'succeeded', 'cancelled'].includes(
                          ledger.run?.status || '',
                        )}
                        rerunning={ledger.rerunning}
                        onRerun={() => void ledger.rerunFailedRun(ledger.run?.id)}
                        processHint={
                          waitingAsk
                            ? '在等你选'
                            : ledger.processHint ||
                              (isSubmitting ? '正在检索或作答' : null)
                        }
                        waitingAsk={waitingAsk}
                      />
                      {ledger.error ? (
                        <div className="border-b border-amber-200 bg-amber-50 px-4 py-1.5 text-[12px] text-amber-900 dark:border-amber-900/40 dark:bg-amber-950/40 dark:text-amber-100">
                          账本：{ledger.error}
                        </div>
                      ) : null}
                      <ChangeConfirmBanner taskId={ledger.task?.id} onChanged={ledger.refresh} />
                    </>
                  )}
                  <div
                    className={cn(
                      'flex min-h-0 w-full flex-1 flex-col',
                      isLandingPage ? 'pico-wb-landing-fill h-full min-h-0' : 'overflow-y-auto',
                    )}
                  >
                    {content}
                    {!isLandingPage &&
                    conversationId &&
                    conversationId !== Constants.SEARCH ? (
                      <MainDeliveryStrip
                        artifacts={ledger.artifacts}
                        runId={ledger.run?.id}
                        runEvents={ledger.events}
                        messages={flatMessages}
                        onOpenResultPanel={() => setResultOpen(true)}
                      />
                    ) : null}
                  </div>
                  {!isLandingPage ? (
                    <div className="w-full shrink-0 bg-transparent">
                      <div className="relative mx-auto w-full max-w-[797px] px-2 sm:px-0">
                        <ComposerMaterialsPanel
                          conversationId={conversationId}
                          open={materials.open}
                        />
                        <PicoAskBar run={ledger.run} events={ledger.events} />
                        <ChatForm index={index} placeholder={chatFormPlaceholder} />
                      </div>
                    </div>
                  ) : null}
                </div>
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
                    onClose={() => setResultOpen(false)}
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
                    onClick={() => setResultOpen(true)}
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
              </div>
            </div>
          </Presentation>
          </PicoTaskLedgerContext.Provider>
          </PicoRunStepsContext.Provider>
          </PointsMeterProvider>
        </AddedChatContext.Provider>
      </ChatContext.Provider>
    </ChatFormProvider>
  );
}

export default memo(ChatView);
