import { humanizeChatErrorText, humanizeUnknownJsonError } from '../picoChatError';

describe('humanizeChatErrorText', () => {
  it.each([
    ['403 status code (no body)', '这次没完成。请再发一次。'],
    ['network error', '网络中断，任务可能未跑完。请刷新查看侧栏状态，需要的话再发一次。'],
    ['econnreset', '网络中断，任务可能未跑完。请刷新查看侧栏状态，需要的话再发一次。'],
    ['socket hang up', '网络中断，任务可能未跑完。请刷新查看侧栏状态，需要的话再发一次。'],
    ['老师可见的错误说明', '老师可见的错误说明'],
  ])('preserves unrelated copy: %s', (raw, expected) => {
    expect(humanizeChatErrorText(raw)).toBe(expected);
  });

  it.each(['', 'Traceback: failed', 'network error', 'econnreset', 'socket hang up'])(
    'does not advertise a missing retry button: %s',
    (raw) => {
      expect(humanizeChatErrorText(raw)).not.toContain('重新运行');
    },
  );
});

describe('humanizeUnknownJsonError', () => {
  it('humanizes unknown JSON error fields instead of showing raw JSON', () => {
    expect(humanizeUnknownJsonError({ message: 'terminated' }, '{"message":"terminated"}')).toBe(
      '本次回复中断，可能是服务维护、重启或连接断开。请刷新查看任务状态，需要的话再发一次。',
    );
  });

  it('shows the description once, without the raw JSON', () => {
    expect(humanizeUnknownJsonError({ message: 'quota exceeded' }, '{"message":"quota exceeded"}')).toBe(
      '未能完成：quota exceeded',
    );
  });

  it('reads the description out of an object-shaped error', () => {
    const raw = '{"error":{"message":"上游拒绝了这次请求"}}';
    expect(humanizeUnknownJsonError({ error: { message: '上游拒绝了这次请求' } }, raw)).toBe(
      '上游拒绝了这次请求',
    );
  });

  it('cuts a long description short instead of hiding it', () => {
    const text = humanizeUnknownJsonError({ message: 'x'.repeat(300) }, '{}');
    expect(text.startsWith('未能完成：xxx')).toBe(true);
    expect(text.endsWith('…')).toBe(true);
  });

  it('falls back to the raw text only when there is no description field', () => {
    expect(humanizeUnknownJsonError({}, '{"code":"x_unknown"}')).toBe(
      '未能完成：{"code":"x_unknown"}',
    );
  });
});
