import {
  composeProcessHint,
  computeRunStatusLabel,
  lastProcessStep,
  processStepLines,
} from '~/hooks/Pico/usePicoTaskLedger';
import { isAskUserWaiting, lateAskEvent, liveAskEvent } from '~/utils/picoAskPrompt';
import type { PicoRunEvent } from '~/data-provider/pico/api';

jest.mock(
  'librechat-data-provider',
  () => ({
    getTokenHeader: jest.fn(() => 'Bearer test-token'),
  }),
  { virtual: true },
);

const prompt: PicoRunEvent = {
  id: 'e1',
  run_id: 'r1',
  seq: 1,
  type: 'ui.prompt.begin',
  payload: { text: '在线数据提交到哪里?', options: ['HTTPS', '暂无'] },
};

describe('parked ask_user labels', () => {
  it('shows the actual end text while the run continues and after a late answer', () => {
    const run = { id: 'r1', task_id: 't1', status: 'running' };
    const text = '先按自己的判断往下做了，仍可回答';
    const end = { ...prompt, id: 'e2', seq: 2, type: 'ui.prompt.end', payload: { pending: true, text } };
    const events = [prompt, end];
    expect(liveAskEvent(events)).toBeNull();
    expect(isAskUserWaiting(run, events)).toBe(false);
    expect(computeRunStatusLabel(run, false, [], events)).toBe('云端运行中（关闭页面不中断）');
    expect(processStepLines(events)).toEqual(['在等你选', text]);
    expect(lateAskEvent(events)).toBe(prompt);
    const received = '已收到回答，正在按你的选择调整';
    const sent = { ...end, id: 'e3', seq: 3, payload: { late: true, text: received } };
    expect(processStepLines([...events, sent])).toEqual(['在等你选', text, received]);
    expect(lateAskEvent([...events, sent])).toBeNull();
    expect(lastProcessStep([{ ...end, payload: {} }])).toBe('已选');
  });

  it('only offers the latest question and never reopens a closed one', () => {
    const end = { ...prompt, id: 'e2', seq: 2, type: 'ui.prompt.end', payload: { pending: true } };
    const next = { ...prompt, id: 'e3', seq: 3 };
    const events = [prompt, end, next];
    expect(liveAskEvent(events)).toBe(next);
    expect(lateAskEvent(events)).toBeNull();
    const cancelled = { ...end, id: 'e4', seq: 4, payload: { text: '已取消' } };
    expect(lateAskEvent([...events, cancelled])).toBeNull();
  });

  it('keeps 在等你选 even if a later tool.call exists', () => {
    expect(
      lastProcessStep([
        prompt,
        {
          id: 'e2',
          run_id: 'r1',
          seq: 2,
          type: 'tool.call',
          payload: { tool: 'ask_user' },
        },
      ]),
    ).toBe('在等你选');
  });

  it('does not paint 云端继续中 / 等待回复 while waiting for a pick', () => {
    expect(composeProcessHint({ id: 'r1', task_id: 't1', status: 'running' }, [prompt])).toBe(
      '在等你选',
    );
    expect(
      computeRunStatusLabel({ id: 'r1', task_id: 't1', status: 'running' }, true, [], [prompt]),
    ).toBe('在等你选');
    expect(
      computeRunStatusLabel({ id: 'r1', task_id: 't1', status: 'succeeded' }, true, [], [prompt]),
    ).toBe('已完成');
  });
});
