import React from 'react';
import { render, screen } from '@testing-library/react';
import MessageContent from '../MessageContent';

jest.mock('~/hooks', () => ({
  useMessageProcess: () => ({ handleScroll: () => undefined, isSubmitting: false }),
  useMemoizedChatContext: () => ({
    chatContext: {},
    effectiveIsSubmitting: false,
  }),
}));

jest.mock('../ContentRender', () => ({
  __esModule: true,
  default: () => <div data-testid="content-render" />,
}));

jest.mock('~/hooks/Pico/useTokensMeter', () => ({
  useTokensMeter: jest.fn(),
}));

const { useTokensMeter } = jest.requireMock('~/hooks/Pico/useTokensMeter') as {
  useTokensMeter: jest.Mock;
};

describe('MessageContent token footer (live content[] path)', () => {
  it('pins 实际 at the end of an assistant reply', () => {
    useTokensMeter.mockReturnValue({
      turnForMessage: (id: string) =>
        id === 'a1' ? { messageId: 'a1', live: null, actual: 21000 } : null,
    });
    render(
      <MessageContent
        currentEditId={null}
        message={{ messageId: 'a1', isCreatedByUser: false, content: [{ type: 'text', text: '好' }] } as never}
      />,
    );
    expect(screen.getByTestId('pico-turn-tokens')).toHaveTextContent('用量 2.1 万 token');
    expect(screen.queryByText('未结算')).not.toBeInTheDocument();
  });

  it('counts 已用 up on that reply until 实际 lands', () => {
    useTokensMeter.mockReturnValue({
      turnForMessage: (id: string) =>
        id === 'a1' ? { messageId: 'a1', live: 12500, actual: null } : null,
    });
    render(
      <MessageContent
        currentEditId={null}
        message={{ messageId: 'a1', isCreatedByUser: false, content: [{ type: 'text', text: '好' }] } as never}
      />,
    );
    expect(screen.getByTestId('pico-turn-tokens')).toHaveTextContent('已用 1.3 万 token · 进行中');
  });
});
