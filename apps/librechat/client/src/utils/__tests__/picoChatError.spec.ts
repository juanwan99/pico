import { humanizeChatErrorText, humanizeUnknownJsonError } from '../picoChatError';

describe('humanizeChatErrorText', () => {
  it.each([
    ['403 status code (no body)', '这次没完成。请再发一次。'],
    ['network error', '网络中断，任务可能未跑完。请刷新查看侧栏状态，必要时点「重新运行」。'],
    ['econnreset', '网络中断，任务可能未跑完。请刷新查看侧栏状态，必要时点「重新运行」。'],
    ['老师可见的错误说明', '老师可见的错误说明'],
  ])('preserves unrelated copy: %s', (raw, expected) => {
    expect(humanizeChatErrorText(raw)).toBe(expected);
  });

  it.each(['', 'Traceback: failed'])('does not advertise a missing retry button: %s', (raw) => {
    expect(humanizeChatErrorText(raw)).not.toContain('重新运行');
  });
});

describe('humanizeUnknownJsonError', () => {
  it('humanizes unknown JSON error fields instead of showing raw JSON', () => {
    expect(humanizeUnknownJsonError({ message: 'terminated' }, '{"message":"terminated"}')).toBe(
      '本次回复中断，可能是服务维护、重启或连接断开。请刷新查看任务状态，需要的话再发一次。',
    );
  });
});
