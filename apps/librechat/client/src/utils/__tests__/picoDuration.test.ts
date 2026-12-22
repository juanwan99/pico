import { humanDuration, parseNaiveUtcMillis } from '~/utils/picoDuration';

describe('parseNaiveUtcMillis (#1967)', () => {
  it('reads a naive-UTC ledger timestamp as UTC, not the local zone', () => {
    expect(parseNaiveUtcMillis('2026-12-20T10:00:00')).toBe(Date.parse('2026-12-20T10:00:00Z'));
  });

  it('passes through an already-zoned timestamp', () => {
    expect(parseNaiveUtcMillis('2026-12-20T10:00:00Z')).toBe(Date.parse('2026-12-20T10:00:00Z'));
  });

  it('returns undefined for missing or unparsable values', () => {
    expect(parseNaiveUtcMillis(null)).toBeUndefined();
    expect(parseNaiveUtcMillis(undefined)).toBeUndefined();
    expect(parseNaiveUtcMillis('not-a-date')).toBeUndefined();
  });
});

describe('humanDuration (#1967)', () => {
  it('says seconds under a minute', () => {
    expect(humanDuration(41)).toBe('41 秒');
    expect(humanDuration(0)).toBe('0 秒');
  });

  it('says minutes and seconds under an hour', () => {
    expect(humanDuration(252)).toBe('4 分 12 秒');
    expect(humanDuration(723)).toBe('12 分 3 秒');
  });

  it('drops a zero seconds remainder under an hour', () => {
    expect(humanDuration(300)).toBe('5 分');
  });

  it('says hours and minutes, dropping an exact-hour remainder', () => {
    expect(humanDuration(5400)).toBe('1 小时 30 分');
    expect(humanDuration(7200)).toBe('2 小时');
    expect(humanDuration(3 * 3600 + 2 * 60)).toBe('3 小时 2 分');
  });

  it('clamps negative input to zero', () => {
    expect(humanDuration(-5)).toBe('0 秒');
  });
});
