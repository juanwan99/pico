import { fireEvent, render, screen } from '@testing-library/react';
import type { PicoRun, PicoRunEvent } from '~/data-provider/pico/api';
import PicoAskBar from '../PicoAskBar';

const mockAnswerPicoAsk = jest.fn(() => Promise.resolve({ ok: true, run_id: 'run-1' }));

jest.mock('~/data-provider/pico/api', () => ({
  answerPicoAsk: (...args: unknown[]) => mockAnswerPicoAsk(...args),
}));

function event(payload: Record<string, unknown>): PicoRunEvent {
  return { id: 'wait', run_id: 'run-1', seq: 1, type: 'ui.prompt.begin', payload };
}

function run(status = 'running'): PicoRun {
  return { id: 'run-1', task_id: 'task-1', status };
}

describe('PicoAskBar main column', () => {
  beforeEach(() => {
    mockAnswerPicoAsk.mockClear();
  });

  it('renders plan options next to the composer without opening 结果区', () => {
    render(
      <PicoAskBar
        run={run()}
        events={[
          event({
            text: '计划好了，下一步？',
            options: ['确认执行', '先不执行', '再改计划'],
            source: 'true-pi',
          }),
        ]}
      />,
    );
    expect(screen.getByTestId('pico-ask-main')).toHaveTextContent('计划好了，下一步？');
    expect(screen.getByText('点一项继续，选好了才会接着做。')).toBeInTheDocument();
    expect(screen.getByText('需要你选一项')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '确认执行' }));
    expect(mockAnswerPicoAsk).toHaveBeenCalledWith('run-1', '确认执行', 'wait');
    expect(screen.getByTestId('pico-ask-busy')).toHaveTextContent('已选「确认执行」· 继续中…');
    expect(screen.getByRole('button', { name: '确认执行' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('unlocks and shows an error when the answer POST fails', async () => {
    mockAnswerPicoAsk.mockRejectedValueOnce(new Error('network'));
    render(
      <PicoAskBar
        run={run()}
        events={[
          event({
            text: '计划好了，下一步？',
            options: ['确认执行', '先不执行'],
            source: 'true-pi',
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: '确认执行' }));
    expect(await screen.findByTestId('pico-ask-error')).toHaveTextContent('没送出去，再点一次');
    expect(screen.getByRole('button', { name: '确认执行' })).not.toBeDisabled();
    expect(screen.queryByTestId('pico-ask-busy')).not.toBeInTheDocument();
  });

  it('keeps a rejected old choice off the next question in the same run', async () => {
    const old = event({ text: '纸张？', options: ['A4', 'A3'] });
    const next = { ...event({ text: '方向？', options: ['横', '竖'] }), id: 'next', seq: 3 };
    mockAnswerPicoAsk.mockRejectedValueOnce(new Error('409'));
    const { rerender } = render(<PicoAskBar run={run()} events={[old]} />);
    fireEvent.click(screen.getByRole('button', { name: 'A3' }));
    expect(await screen.findByTestId('pico-ask-error')).toBeInTheDocument();
    const end = { ...old, id: 'end', seq: 2, type: 'ui.prompt.end', payload: { answer: 'A4' } };
    rerender(<PicoAskBar run={run()} events={[old, end, next]} />);
    expect(screen.getByRole('button', { name: '横' })).toBeEnabled();
    expect(screen.queryByTestId('pico-ask-error')).not.toBeInTheDocument();
  });

  it('keeps the latest choices after timeout and removes them on late delivery', async () => {
    const question = event({ text: '用 A4 还是 A3 排版？', options: ['A4', 'A3'] });
    const events = [
      question,
      { ...question, id: 'timeout', seq: 2, type: 'ui.prompt.end', payload: { pending: true } },
      { ...question, id: 'resume', seq: 3, type: 'run.resume', payload: {} },
    ];
    mockAnswerPicoAsk.mockRejectedValueOnce(new Error('network'));
    const { rerender } = render(<PicoAskBar run={run()} events={events} />);
    expect(screen.getByText('之前问过你，现在也可以回答')).toBeInTheDocument();
    expect(screen.getByText('用 A4 还是 A3 排版？')).toBeInTheDocument();
    expect(
      screen.getByText('AI 没等到回答，先按自己的判断往下做了；现在选，会把你的答案送过去让它调整。'),
    ).toBeInTheDocument();
    const choice = screen.getByRole('button', { name: 'A3' });
    fireEvent.click(choice);
    expect(await screen.findByText('没送出去，再点一次')).toBeInTheDocument();
    fireEvent.click(choice);
    expect(mockAnswerPicoAsk).toHaveBeenLastCalledWith('run-1', 'A3', 'wait');
    expect(choice).toBeDisabled();
    const end = { ...events[1], id: 'sent', seq: 4, payload: { late: true, answer: 'A3' } };
    rerender(<PicoAskBar run={run()} events={[...events, end]} />);
    expect(screen.queryByTestId('pico-ask-main')).not.toBeInTheDocument();
  });

  it('hides on an empty ledger and on a finished run with an outstanding question', () => {
    const { rerender } = render(<PicoAskBar run={run()} events={[]} />);
    expect(screen.queryByTestId('pico-ask-main')).not.toBeInTheDocument();
    const question = event({ text: '排版？', options: ['A4', 'A3'] });
    const end = { ...question, id: 'end', seq: 2, type: 'ui.prompt.end', payload: { pending: true } };
    rerender(<PicoAskBar run={run('succeeded')} events={[question, end]} />);
    expect(screen.queryByTestId('pico-ask-main')).not.toBeInTheDocument();
  });

  it('hides when the prompt already ended', () => {
    render(
      <PicoAskBar
        run={run()}
        events={[
          event({ text: '计划好了，下一步？', options: ['确认执行', '先不执行'] }),
          { id: 'end', run_id: 'run-1', seq: 2, type: 'ui.prompt.end', payload: { text: '已选' } },
        ]}
      />,
    );
    expect(screen.queryByTestId('pico-ask-main')).not.toBeInTheDocument();
  });

  it('lets a later question be chosen after cancel on the same mounted bar', () => {
    const question = '确认把「验收-929.html」公开发布到 pico.aivia.asia 吗？取消则不会生成公开链接。';
    const options = ['确认发布 ccfd5d3d', '取消'];
    const { rerender } = render(
      <PicoAskBar
        run={run('running')}
        events={[
          { id: 'ask-1', run_id: 'run-1', seq: 1, type: 'ui.prompt.begin', payload: { text: question, options } },
        ]}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(mockAnswerPicoAsk).toHaveBeenCalledWith('run-1', '取消', 'ask-1');
    expect(screen.getByRole('button', { name: '确认发布 ccfd5d3d' })).toBeDisabled();

    rerender(
      <PicoAskBar
        run={{ id: 'run-2', task_id: 'task-1', status: 'running' }}
        events={[
          { id: 'ask-2', run_id: 'run-2', seq: 1, type: 'ui.prompt.begin', payload: { text: question, options } },
        ]}
      />,
    );
    const yes = screen.getByRole('button', { name: '确认发布 ccfd5d3d' });
    expect(yes).not.toBeDisabled();
    fireEvent.click(yes);
    expect(mockAnswerPicoAsk).toHaveBeenLastCalledWith('run-2', '确认发布 ccfd5d3d', 'ask-2');
    expect(screen.getByTestId('pico-ask-busy')).toHaveTextContent('已选「确认发布 ccfd5d3d」· 继续中…');
  });
});
