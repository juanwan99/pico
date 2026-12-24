import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { getPicoConversationTokens, getPicoRunTokens } from '~/data-provider/pico/api';
import {
  formatTurnTokensLabel,
  zipRunsToAssistantMessages,
  type TokensTurnRecord,
} from '~/hooks/Pico/formatTokensLabel';

export { formatTurnTokensLabel, zipRunsToAssistantMessages };
export type { TokensTurnRecord };

export type TokensMeterValue = {
  turnForMessage: (messageId?: string | null) => TokensTurnRecord | null;
};

const TokensMeterContext = createContext<TokensMeterValue | null>(null);

const TERMINAL = new Set(['succeeded', 'failed', 'cancelled']);
const ACTIVE = new Set(['queued', 'running', 'preparing']);
/** How often 已用 refreshes while a run goes (#1171). */
export const LIVE_TOKENS_MS = 3000;

/** Refresh the live count and pin the final usage to this reply. */
export function TokensMeterProvider({
  children,
  runId,
  runStatus,
  latestAssistantMessageId,
  assistantMessageIds,
  conversationId,
}: {
  children: ReactNode;
  runId?: string | null;
  runStatus?: string | null;
  latestAssistantMessageId?: string | null;
  assistantMessageIds?: string[] | null;
  conversationId?: string | null;
}) {
  const [turns, setTurns] = useState<Record<string, TokensTurnRecord>>({});
  const [live, setLive] = useState<{ runId: string; tokens: number } | null>(null);
  const latestAssistantRef = useRef<string | null>(latestAssistantMessageId ?? null);
  latestAssistantRef.current = latestAssistantMessageId ?? null;
  const assistantIds = assistantMessageIds ?? [];
  const assistantKey = assistantIds.join('|');
  const assistantIdsRef = useRef(assistantIds);
  assistantIdsRef.current = assistantIds;

  useEffect(() => {
    const cid = (conversationId || '').trim();
    if (!cid || cid === 'new' || !assistantKey) {
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const view = await getPicoConversationTokens(cid);
        if (cancelled) {
          return;
        }
        const zipped = zipRunsToAssistantMessages(assistantIdsRef.current, view.turns || []);
        if (!zipped.length) {
          return;
        }
        setTurns((prev) => {
          const next = { ...prev };
          for (const row of zipped) {
            if (!next[row.messageId]) {
              next[row.messageId] = row;
            }
          }
          return next;
        });
      } catch {
        /* the footer stays empty until the ledger answers */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [conversationId, assistantKey]);

  useEffect(() => {
    if (!runId || !runStatus || !ACTIVE.has(runStatus)) {
      return;
    }
    let cancelled = false;
    const rid = runId;
    const tick = async () => {
      try {
        const view = await getPicoRunTokens(rid);
        if (!cancelled && view.phase === 'live' && view.total_tokens != null) {
          setLive({ runId: rid, tokens: view.total_tokens });
        }
      } catch {
        /* keep the last 已用 */
      }
    };
    void tick();
    const timer = window.setInterval(() => void tick(), LIVE_TOKENS_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [runId, runStatus]);

  useEffect(() => {
    if (!runId || !runStatus || !TERMINAL.has(runStatus)) {
      return;
    }
    let cancelled = false;
    const rid = runId;
    void (async () => {
      // The llm row lands just after the terminal status; wait for 实际.
      for (let i = 0; i < 30 && !cancelled; i += 1) {
        try {
          const view = await getPicoRunTokens(rid);
          const mid = latestAssistantRef.current;
          if (!cancelled && view.phase === 'settled' && mid) {
            const actual = view.total_tokens;
            setTurns((prev) => ({
              ...prev,
              [mid]: { messageId: mid, runId: rid, live: null, actual },
            }));
            return;
          }
        } catch {
          /* retry */
        }
        await new Promise((r) => setTimeout(r, 1000));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [runId, runStatus]);

  const turnForMessage = useCallback(
    (messageId?: string | null): TokensTurnRecord | null => {
      if (!messageId) {
        return null;
      }
      if (turns[messageId]) {
        return turns[messageId];
      }
      const running = Boolean(runStatus && ACTIVE.has(runStatus));
      if (messageId === latestAssistantMessageId && running && live && live.runId === runId) {
        return { messageId, runId, live: live.tokens, actual: null };
      }
      return null;
    },
    [turns, latestAssistantMessageId, live, runId, runStatus],
  );

  const value = useMemo<TokensMeterValue>(() => ({ turnForMessage }), [turnForMessage]);

  return <TokensMeterContext.Provider value={value}>{children}</TokensMeterContext.Provider>;
}

export function useTokensMeter(): TokensMeterValue {
  return useContext(TokensMeterContext) ?? { turnForMessage: () => null };
}
