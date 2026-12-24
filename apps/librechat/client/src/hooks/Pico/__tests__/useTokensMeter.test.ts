import { formatTurnTokensLabel, zipRunsToAssistantMessages } from '../formatTokensLabel';

describe('formatTurnTokensLabel (#1171)', () => {
  it.each([[9999, '9999'], [10000, '1 万'], [46000, '4.6 万'], [120000000, '1.2 亿']] as const)(
    'formats %i', (actual, text) => {
      expect(formatTurnTokensLabel({ live: null, actual })).toBe(`用量 ${text} token`);
    },
  );

  it('shows a settled call with missing usage after refresh', () => {
    const [turn] = zipRunsToAssistantMessages(['a'], [{ run_id: 'r', phase: 'settled', total_tokens: null }]);
    expect(formatTurnTokensLabel(turn)).toBe('1 次');
    expect(formatTurnTokensLabel(null)).toBeNull();
  });
});

describe('zipRunsToAssistantMessages', () => {
  it('right-aligns every run, so an unsettled one does not shift later 实际', () => {
    const zipped = zipRunsToAssistantMessages(
      ['old', 'mid', 'new'],
      [
        { run_id: 'r-old', phase: 'settled', total_tokens: 10 },
        { run_id: 'r-mid', phase: 'pending', total_tokens: null },
        { run_id: 'r-new', phase: 'settled', total_tokens: 42 },
      ],
    );
    expect(zipped).toEqual([
      { messageId: 'old', runId: 'r-old', live: null, actual: 10 },
      { messageId: 'new', runId: 'r-new', live: null, actual: 42 },
    ]);
  });

  it('pins a single settled run on the latest reply after refresh', () => {
    const zipped = zipRunsToAssistantMessages(
      ['a1', 'a2', 'a3'],
      [{ run_id: 'only', phase: 'settled', total_tokens: 30 }],
    );
    expect(zipped).toEqual([{ messageId: 'a3', runId: 'only', live: null, actual: 30 }]);
  });
});
