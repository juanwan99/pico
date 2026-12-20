import { getStreamStartFailureText, picoStreamStartFailureText, splitSseEvents } from '../picoSse';

describe('splitSseEvents (#1215 live pane)', () => {
  it('returns whole events and keeps the unfinished tail', () => {
    const { events, rest } = splitSseEvents<{ jpeg?: string; ping?: boolean }>(
      'data: {"jpeg":"AAA"}\n\ndata: {"ping":true}\n\ndata: {"jpe',
    );
    expect(events).toEqual([{ jpeg: 'AAA' }, { ping: true }]);
    expect(rest).toBe('data: {"jpe');
    const next = splitSseEvents<{ jpeg?: string }>(`${rest}g":"BBB"}\n\n`);
    expect(next.events).toEqual([{ jpeg: 'BBB' }]);
    expect(next.rest).toBe('');
  });

  it('skips torn JSON and non-data lines', () => {
    const { events } = splitSseEvents(': comment\n\ndata: {bad\n\ndata: {"poll":true}\n\n');
    expect(events).toEqual([{ poll: true }]);
  });
});

describe('LibreChat stream start failure protocol', () => {
  it.each([
    { data: { code: 503 }, text: '{"code":503}' },
    { data: 'event: error\ndata: {"code":503}\n\n', text: '{"code":503}' },
    { data: '请稍后再试', text: '请稍后再试' },
    { data: undefined, text: 'Error connecting to server, try refreshing the page.' },
  ])('preserves the upstream text for $data', ({ data, text }) => {
    expect(getStreamStartFailureText(data)).toBe(text);
  });
});

describe('picoStreamStartFailureText (#985)', () => {
  it.each([
    ['{"message":"无法启动"}', '无法启动'],
    ['{"text":"请求被拒绝"}', '请求被拒绝'],
    ['{"error":"任务已过期"}', '任务已过期'],
    ['{"code":503}', '这次回复没能开始。请再发一次；若持续，请刷新页面。'],
    ['[{"code":503}]', '这次回复没能开始。请再发一次；若持续，请刷新页面。'],
    [
      'Error connecting to server, try refreshing the page.',
      '这次回复没能开始。请再发一次；若持续，请刷新页面。',
    ],
    ['请稍后再试', '请稍后再试'],
  ])('converts upstream start failure text %s for display', (text, expected) => {
    expect(picoStreamStartFailureText(text)).toBe(expected);
  });

  it('surfaces the server error text for failed stream starts', () => {
    expect(picoStreamStartFailureText({ message: 'failed to start' })).toBe('failed to start');
    expect(
      picoStreamStartFailureText('event: error\ndata: {"text":"No model spec selected"}\n\n'),
    ).toBe('No model spec selected');
  });

  it('falls back to human copy instead of raw JSON when there is no error text', () => {
    const fallback = '这次回复没能开始。请再发一次；若持续，请刷新页面。';
    expect(picoStreamStartFailureText()).toBe(fallback);
    expect(picoStreamStartFailureText('')).toBe(fallback);
    expect(picoStreamStartFailureText({ foo: 'bar' })).toBe(fallback);
    expect(picoStreamStartFailureText('event: error\ndata: {}\n\n')).toBe(fallback);
  });
});
