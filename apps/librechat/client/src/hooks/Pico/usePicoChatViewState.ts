import { useEffect, useMemo, useRef, useState } from 'react';
import { Constants } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';
import { processStepLines, usePicoTaskLedger } from '~/hooks/Pico/usePicoTaskLedger';
import { isUnnamedConvoTitle } from '~/utils/picoConvoTitle';
import { collectPicoSandboxSession } from '~/utils/picoSandboxSession';
import { isAskUserWaiting } from '~/utils/picoAskPrompt';
import { resolveLedgerConversationId } from '~/utils/picoLedgerConvo';
import {
  latestUserOpenOfficeIntent,
  latestUserOpenWebsiteIntent,
} from '~/utils/picoOpenInPane';

type PicoChatViewConversation = {
  conversationId?: string | null;
  title?: string | null;
};

type PicoChatViewHelpers = {
  conversation?: PicoChatViewConversation | null;
  getMessages?: () => TMessage[] | null | undefined;
};

export type PicoChatViewStateArgs = {
  conversationId?: string | null;
  isSubmitting: boolean;
  messagesTree?: TMessage[] | null;
  chatHelpers: PicoChatViewHelpers;
};

export function usePicoChatViewState({
  conversationId,
  isSubmitting,
  messagesTree,
  chatHelpers,
}: PicoChatViewStateArgs) {
  const isLandingPage =
    (!messagesTree || messagesTree.length === 0) &&
    (conversationId === Constants.NEW_CONVO || !conversationId);
  const [compactResult, setCompactResult] = useState(
    () => typeof window !== 'undefined' && window.matchMedia('(max-width: 1024px)').matches,
  );
  const [resultOpen, setResultOpen] = useState(false);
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
  const ledgerConversationId = resolveLedgerConversationId(
    conversationId,
    chatHelpers.conversation?.conversationId,
  );
  const ledger = usePicoTaskLedger(ledgerConversationId, isSubmitting);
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

  return {
    isLandingPage,
    compactResult,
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
  };
}
