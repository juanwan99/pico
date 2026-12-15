import { useEffect, useMemo, useRef, useState } from 'react';
import { Constants } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';
import type { PicoArtifact, PicoRunEvent } from '~/data-provider/pico/api';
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
  started: boolean;
  previous?: { runId?: string; active: boolean; artifacts: PicoArtifact[] };
  loadingEvents?: PicoRunEvent[];
  lastSeq: Map<string, number>;
  pending: boolean;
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
  const history = useRef<ResultHistory>({ started: false, lastSeq: new Map(), pending: false });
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
    history.current = { started: false, lastSeq: new Map(), pending: false };
  }, [resultScope]);

  const hasMessages = Boolean(messagesTree?.length);
  const loadingResults = resultScope.switched && ledger.loading;
  const failedRead = resultScope.switched && Boolean(ledger.error);
  const activeResultRun = resultScope.switched && runActive;
  const compactOpen = resultScope.switched && compactResult && !openPaneIntent && resultOpen;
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

    const seen = history.current;
    let { artifacts, events } = ledger;
    if (resultScope.switched) {
      if (compactOpen || openPaneIntent) {
        seen.pending = false;
      }
      if (loadingResults) {
        // The route renders once before the ledger starts its first request.
        if (!seen.started) {
          seen.previous = undefined;
          seen.started = true;
        }
        seen.loadingEvents = events;
        return;
      }
      const { previous } = seen;
      // After the first read, ledger.error may be a persistent action error
      // (stop/retry). A failed poll leaves the last successful data intact.
      if (!previous && failedRead) {
        return;
      }
      seen.started ||= Boolean(runId || artifacts.length || events.length);
      // The ledger replaces artifacts on a successful poll. A local stop
      // updates the run status alone, before the next task selection.
      if (previous?.artifacts !== artifacts) {
        seen.previous = { runId, active: activeResultRun, artifacts };
      }

      // pickPreferredTaskRuns follows active work first. Only a change from
      // an idle ledger proves that the next run wasn't already in progress.
      const newRun = previous && !previous.active && previous.runId !== runId;
      if (previous && (previous.runId === runId || newRun)) {
        const ids = new Set(previous.artifacts.map((item) => item.id));
        artifacts = artifactsForRun(artifacts, runId).filter((item) => !ids.has(item.id));
      } else {
        artifacts = [];
      }

      // A failed event request keeps the old array. Only a fresh response
      // can establish an empty event history for an existing run.
      const emptyResponse = !events.length && seen.loadingEvents && seen.loadingEvents !== events;
      const last = events[events.length - 1];
      const lastSeq = runId ? seen.lastSeq.get(runId) : undefined;
      if (runId && last?.run_id === runId) {
        seen.lastSeq.set(runId, last.seq);
      } else if (runId && (emptyResponse || newRun)) {
        seen.lastSeq.set(runId, 0);
      }
      events = events.filter(
        (event) => event.run_id === runId && (lastSeq != null ? event.seq > lastSeq : newRun),
      );
    }
    const hasFile = artifacts.some(
      (item) => !(item.kind === 'doc' && (item.title || '').trim() === '回复摘要'),
    );
    const delivered = hasFile || Boolean(collectPicoSandboxSession(events));
    if (openPaneIntent || compactOpen) {
      return;
    }
    if (compactResult) {
      seen.pending ||= resultScope.switched && delivered;
    } else if (delivered || seen.pending) {
      seen.pending = false;
      setResultOpen(true);
    }
  }, [
    compactResult,
    hasMessages,
    ledgerConversationId,
    ledger.task?.conversation_id,
    runId,
    activeResultRun,
    compactOpen,
    loadingResults,
    failedRead,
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
