export type TokensTurnRecord = {
  messageId: string;
  runId?: string | null;
  /** 已用 so far while the run goes (#1171). */
  live: number | null;
  actual: number | null;
};

function formatTokens(tokens: number): string {
  if (tokens < 10_000) {
    return String(tokens);
  }
  const [unit, label]: [number, string] = tokens >= 100_000_000 ? [100_000_000, '亿'] : [10_000, '万'];
  return `${Math.round(tokens / (unit / 10)) / 10} ${label}`;
}

export function formatTurnTokensLabel(
  turn: Pick<TokensTurnRecord, 'live' | 'actual'> | null | undefined,
): string | null {
  if (!turn) {
    return null;
  }
  if (turn.live != null) {
    return `已用 ${formatTokens(turn.live)} token · 进行中`;
  }
  return turn.actual == null ? '1 次' : `用了 ${formatTokens(turn.actual)} token`;
}

/**
 * Right-align the conversation's runs onto its assistant replies. Every run
 * takes a slot, settled or not, so one unsettled run does not shift the 实际
 * of every later reply onto the one before it (#1171).
 */
export function zipRunsToAssistantMessages(
  messageIds: string[],
  runs: Array<{ run_id?: string | null; total_tokens?: number | null; phase?: string | null }>,
): TokensTurnRecord[] {
  const withId = runs.filter((row) => row.run_id);
  const n = Math.min(messageIds.length, withId.length);
  if (n <= 0) {
    return [];
  }
  const ids = messageIds.slice(messageIds.length - n);
  const slice = withId.slice(withId.length - n);
  return ids
    .map((id, i) => ({
      messageId: id,
      runId: slice[i].run_id ?? null,
      live: null,
      actual: slice[i].total_tokens ?? null,
    }))
    .filter((_, i) => slice[i].phase === 'settled');
}
