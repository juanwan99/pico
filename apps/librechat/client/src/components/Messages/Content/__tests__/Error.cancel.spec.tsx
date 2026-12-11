import React from 'react';
import { render, screen } from '@testing-library/react';
import { ErrorMessage } from '~/components/Chat/Messages/Content/MessageContent';
import type { PicoRun } from '~/data-provider/pico/api';

let mockRun: PicoRun | null = null;
let mockPending = false;
jest.mock('~/hooks/Pico/usePicoTaskLedger', () => ({
  usePicoChatErrorRun: () => ({ run: mockRun, pending: mockPending }),
}));
jest.mock('~/Providers', () => ({
  useMessageContext: () => ({ messageId: 'reply', conversationId: 'conversation' }),
}));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));
jest.mock('~/utils', () => ({
  cn: (...classes: string[]) => classes.filter(Boolean).join(' '),
}));
jest.mock('~/store', () => ({ enableUserMsgMarkdown: 'unused' }));
jest.mock('../CodeBlock', () => () => null);
jest.mock('~/components/Chat/Messages/Content/Markdown', () => () => null);
jest.mock('~/components/Chat/Messages/Content/MarkdownLite', () => () => null);
jest.mock('~/components/Chat/Messages/Content/EditMessage', () => () => null);
jest.mock('~/components/Chat/Messages/Content/Parts/Thinking', () => () => null);
jest.mock(
  '~/components/Chat/Messages/Content/Container',
  () =>
    ({ children }: React.PropsWithChildren) => <div>{children}</div>,
);

const terminated = 'An error occurred while processing the request: terminated';

describe('cancelled reply error bubble (#1627)', () => {
  beforeEach(() => {
    mockRun = null;
    mockPending = false;
  });

  it('removes the entire alert when the reply run becomes cancelled', () => {
    mockRun = { id: 'run', task_id: 'task', status: 'running' };
    const view = render(<ErrorMessage text={terminated} />);
    expect(screen.getByRole('alert')).toHaveTextContent('本次任务已中断');
    mockRun = { ...mockRun, status: 'cancelled' };
    view.rerender(<ErrorMessage text={terminated} />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(view.container).toBeEmptyDOMElement();
  });

  it('does not flash an error while restoring the persisted cancelled reply', () => {
    mockPending = true;
    const view = render(<ErrorMessage text={JSON.stringify({ message: terminated })} />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    mockPending = false;
    mockRun = { id: 'run', task_id: 'task', status: 'cancelled' };
    view.rerender(<ErrorMessage text={JSON.stringify({ message: terminated })} />);
    expect(view.container).toBeEmptyDOMElement();
  });

  it('uses the same stopped terminal as the task bar when cancellation races success', () => {
    mockRun = { id: 'run', task_id: 'task', status: 'succeeded', cancel_requested: true };
    const view = render(<ErrorMessage text={terminated} />);
    expect(view.container).toBeEmptyDOMElement();
  });

  it.each(['failed', 'running', 'succeeded'])('keeps a real interruption for %s', (status) => {
    mockRun = { id: 'run', task_id: 'task', status };
    render(<ErrorMessage text={terminated} />);
    expect(screen.getByRole('alert')).toHaveTextContent('本次任务已中断');
  });

  it.each(['network error', '403 status code (no body)'])(
    'keeps unrelated errors after cancellation: %s',
    (text) => {
      mockRun = { id: 'run', task_id: 'task', status: 'cancelled' };
      render(<ErrorMessage text={text} />);
      expect(screen.getByRole('alert')).toHaveTextContent(
        text.startsWith('network') ? '网络中断' : '这次没完成',
      );
    },
  );

  it('keeps an interruption visible when the ledger has no matching run', () => {
    render(<ErrorMessage text={terminated} />);
    expect(screen.getByRole('alert')).toHaveTextContent('本次任务已中断');
  });
});
