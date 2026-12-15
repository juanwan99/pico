import { useEffect, useMemo, useRef, useState } from 'react';
import { Constants } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';
import { processStepLines, usePicoTaskLedger } from '~/hooks/Pico/usePicoTaskLedger';
import { artifactsForRun } from '~/utils/picoLatestArtifacts';
import { isUnnamedConvoTitle } from '~/utils/picoConvoTitle';
import { collectPicoSandboxSession } from '~/utils/picoSandboxSession';
import { isAskUserWaiting } from '~/utils/picoAskPrompt';
import { resolveLedgerConversationId } from '~/utils/picoLedgerConvo';
import {
  latestUserOpenOfficeIntent,
  latestUserOpenWebsiteIntent,
} from '~/utils/picoOpenInPane';

type ResultHistory = {
  runId?: string;
  artifactIds: Set<string>;
  lastSeq: number;
};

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
  // The empty landing page can still have the previous conversation in Recoil.
  const resultId = isLandingPage ? Constants.NEW_CONVO : ledgerConversationId;
  const [resultOpen, setResultOpen] = useState(false);
  const [resultScope, setResultScope] = useState({ id: resultId, switched: false });
  const history = useRef<{ started: boolean; previous?: ResultHistory }>({ started: false });
  if (resultScope.id !== resultId) {
    // Saving the first turn on /c/new keeps the same panel. On navigation,
    // reset before rendering children, even if the ledger still belongs to A.
    const savingDraft =
      resultScope.id === Constants.NEW_CONVO && conversationId === Constants.NEW_CONVO;
    setResultScope({ id: resultId, switched: !savingDraft });
    if (!savingDraft) {
      setResultOpen(false);
    }
  }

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

  useEffect(() => {
    history.current = { started: false };
  }, [resultScope]);

  const hasMessages = Boolean(messagesTree?.length);
  const loadingResults = resultScope.switched && ledger.loading;
  const runId = ledger.run?.id;
  useEffect(() => {
    if (!hasMessages) {
      return;
    }
    if (openPaneIntent) {
      setResultOpen(true);
    }
    if (
      !ledgerConversationId ||
      ledgerConversationId === Constants.NEW_CONVO ||
      (ledger.task?.conversation_id && ledger.task.conversation_id !== ledgerConversationId)
    ) {
      return;
    }

    let { artifacts, events } = ledger;
    if (resultScope.switched) {
      // Run and files arrive before events. Only compare completed ledger reads:
      // a resumed stream and a new submission both set isSubmitting.
      if (loadingResults) {
        // Discard the empty render before the first request, but keep a
        // confirmed empty ledger so the first delivery counts as new.
        if (!history.current.started) {
          history.current = { started: true };
        }
        return;
      }
      const { previous } = history.current;
      history.current.started ||= Boolean(runId || artifacts.length || events.length);
      history.current.previous = {
        runId,
        artifactIds: new Set(artifacts.map((item) => item.id)),
        lastSeq: events.length ? events[events.length - 1].seq : -1,
      };
      if (!previous) {
        return;
      }
      artifacts = artifactsForRun(artifacts, runId).filter(
        (item) => !previous.artifactIds.has(item.id),
      );
      events = events.filter(
        (event) =>
          event.run_id === runId && (runId !== previous.runId || event.seq > previous.lastSeq),
      );
    }
    if (compactResult || openPaneIntent) {
      return;
    }
    const hasFile = artifacts.some(
      (item) => !(item.kind === 'doc' && (item.title || '').trim() === '回复摘要'),
    );
    if (hasFile || collectPicoSandboxSession(events)) {
      setResultOpen(true);
    }
  }, [
    compactResult,
    hasMessages,
    ledgerConversationId,
    ledger.task?.conversation_id,
    runId,
    loadingResults,
    ledger.artifacts,
    ledger.events,
    openPaneIntent,
    resultScope,
  ]);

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
