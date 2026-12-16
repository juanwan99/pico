import { memo, useCallback, useLayoutEffect, useMemo, useRef } from 'react';
import { useRecoilValue } from 'recoil';
import { useForm } from 'react-hook-form';
import { Spinner } from '@librechat/client';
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
import { PicoChatResultRail, PicoChatTaskBar } from './PicoChatChrome';
import Header from './Header';
import { cn } from '~/utils';
import store from '~/store';
import { getMessagesConversationId } from '~/hooks/Chat/cache';
import { discardPendingConvo, markPendingRebind, peekPendingConvoId } from '~/utils/picoPendingConvo';
import { usePicoChatViewState } from '~/hooks/Pico/usePicoChatViewState';
import { PicoRunStepsContext } from '~/hooks/Pico/PicoRunStepsContext';
import { PointsMeterProvider } from '~/hooks/Pico/usePointsMeter';
import { PicoArtifactLinkProvider } from '~/Providers/PicoArtifactLinkContext';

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
    refetch: refetchMessages,
    isLoading,
    isFetched,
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
  const liveId = chatHelpers.conversation?.conversationId ?? Constants.NEW_CONVO;
  const saveDrafts = useRecoilValue(store.saveDrafts);
  const previousChat = useRef(liveId);
  const firstTurn = useRef<{ requestId: string; pending: string | null } | null>(null);

  // ChatForm can unmount while sidebar navigation clears the /c/new cache.
  // Only a created event in that cache links the old composer to a new id.
  useLayoutEffect(() => {
    const previous = previousChat.current;
    previousChat.current = liveId;
    const assigned = getMessagesConversationId(chatHelpers.getMessages(Constants.NEW_CONVO) ?? []);
    // Reserve the draft id for this accepted submission, even before its created event.
    const requestId = !rootSubmission?.conversation?.conversationId
      ? rootSubmission?.clientRequestId
      : undefined;
    if (requestId && firstTurn.current?.requestId !== requestId) {
      firstTurn.current = { requestId, pending: peekPendingConvoId() };
      discardPendingConvo();
    }
    if (requestId && firstTurn.current?.pending && assigned === liveId) {
      markPendingRebind(liveId, firstTurn.current.pending);
      firstTurn.current.pending = null;
    }
    if (saveDrafts || previous === liveId ||
        (previous === Constants.NEW_CONVO && assigned === liveId)) {
      return;
    }
    methods.setValue('text', '');
  }, [rootSubmission, liveId, saveDrafts, methods, chatHelpers.getMessages]);

  useAdaptiveSSE(rootSubmission, chatHelpers, false, index);

  // Auto-resume if navigating back to conversation with active job.
  // Wait for messages to load AND the warm-cache background revalidation to
  // settle: a stale invalidated cache mounts with isLoading false while the
  // refetch is in flight, and resume must not build from (or race) it.
  useResumeOnLoad(conversationId, chatHelpers.getMessages, index, !isLoading && !isFetching);

  // Auto-send queued follow-up messages once a run finishes cleanly.
  useQueueDrain(index, conversationId, chatHelpers.ask);

  const {
    isLandingPage,
    resultOpen,
    setResultOpen,
    showResultPanel,
    flatMessages,
    taskTitle,
    ledger,
    cancellableRunId,
    runSteps,
    canCancelTask,
    waitingAsk,
    runStatusLabel,
  } = usePicoChatViewState({
    conversationId,
    clientRequestId:
      rootSubmission?.conversation?.conversationId === conversationId
        ? rootSubmission?.clientRequestId
        : undefined,
    isSubmitting,
    messagesTree,
    chatHelpers,
  });
  const firstTurn = flatMessages?.find((message) => message.isCreatedByUser);
  const { confirmFirstTurn } = ledger;
  useEffect(() => {
    if (firstTurn?.conversationId) {
      confirmFirstTurn(firstTurn.conversationId, firstTurn.text);
    }
  }, [confirmFirstTurn, firstTurn?.conversationId, firstTurn?.text]);
  const openResultPanel = useCallback(() => setResultOpen(true), [setResultOpen]);

  let content: JSX.Element | null | undefined;
  const isNavigating = (!messagesTree || messagesTree.length === 0) && conversationId != null;
  const isProjectLandingPage = isLandingPage && project != null;
  const materials = useComposerMaterials();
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
                      <PicoChatTaskBar
                        isSubmitting={isSubmitting}
                        ledger={ledger}
                        waitingAsk={waitingAsk}
                        canCancelTask={canCancelTask}
                        cancellableRunId={cancellableRunId}
                        latestMessageId={chatHelpers.latestMessageId}
                        messages={flatMessages}
                        historyLoading={!isFetched}
                        refetchMessages={refetchMessages}
                      />
                    </>
                  )}
                  <div
                    className={cn(
                      'flex min-h-0 w-full flex-1 flex-col',
                      isLandingPage ? 'pico-wb-landing-fill h-full min-h-0' : 'overflow-y-auto',
                    )}
                  >
                    <PicoArtifactLinkProvider
                      byFilename={ledger.byFilename}
                      onOpenResultPanel={openResultPanel}
                    >
                      {content}
                    </PicoArtifactLinkProvider>
                    {!isLandingPage &&
                    conversationId &&
                    conversationId !== Constants.SEARCH ? (
                      <MainDeliveryStrip
                        artifacts={ledger.artifacts}
                        runId={ledger.run?.id}
                        runEvents={ledger.events}
                        messages={flatMessages}
                        onOpenResultPanel={openResultPanel}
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
                <PicoChatResultRail
                  showResultPanel={showResultPanel}
                  resultOpen={resultOpen}
                  isLandingPage={isLandingPage}
                  flatMessages={flatMessages}
                  conversationId={conversationId}
                  taskTitle={taskTitle}
                  runStatusLabel={runStatusLabel}
                  ledger={ledger}
                  isSubmitting={isSubmitting}
                  waitingAsk={waitingAsk}
                  canCancelTask={canCancelTask}
                  cancellableRunId={cancellableRunId}
                  onOpen={openResultPanel}
                  onClose={() => setResultOpen(false)}
                />
              </div>
            </div>
          </Presentation>
          </PicoRunStepsContext.Provider>
          </PointsMeterProvider>
        </AddedChatContext.Provider>
      </ChatContext.Provider>
    </ChatFormProvider>
  );
}

export default memo(ChatView);
