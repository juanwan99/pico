import React from 'react';
import { render, screen } from '@testing-library/react';
import TurnTokensFooter from '../TurnTokensFooter';

jest.mock('~/hooks/Pico/useTokensMeter', () => ({
  useTokensMeter: jest.fn(),
}));

const { useTokensMeter } = jest.requireMock('~/hooks/Pico/useTokensMeter') as {
  useTokensMeter: jest.Mock;
};

describe('TurnTokensFooter', () => {
  it('does not render on user turns', () => {
    useTokensMeter.mockReturnValue({
      turnForMessage: () => ({ messageId: 'u1', live: 12500, actual: null }),
    });
    const { container } = render(<TurnTokensFooter messageId="u1" isCreatedByUser />);
    expect(container).toBeEmptyDOMElement();
  });

  it('counts 已用 up on an assistant turn until 实际 arrives', () => {
    useTokensMeter.mockReturnValue({
      turnForMessage: (id: string) =>
        id === 'a1' ? { messageId: 'a1', live: 12500, actual: null } : null,
    });
    render(<TurnTokensFooter messageId="a1" isCreatedByUser={false} />);
    expect(screen.getByTestId('pico-turn-tokens')).toHaveTextContent('已用 1.3 万 token · 进行中');
    expect(screen.queryByText('未结算')).not.toBeInTheDocument();
  });

  it('keeps 实际 on that round after tokens land', () => {
    useTokensMeter.mockReturnValue({
      turnForMessage: (id: string) =>
        id === 'a1' ? { messageId: 'a1', live: null, actual: 21000 } : null,
    });
    render(<TurnTokensFooter messageId="a1" isCreatedByUser={false} />);
    expect(screen.getByTestId('pico-turn-tokens')).toHaveTextContent('用量 2.1 万 token');
  });

  it('does not wipe a previous round when looking up another message', () => {
    const turns = {
      a1: { messageId: 'a1', live: null, actual: 21000 },
      a2: { messageId: 'a2', live: 3100, actual: null },
    };
    useTokensMeter.mockReturnValue({
      turnForMessage: (id: string) => turns[id as keyof typeof turns] ?? null,
    });
    const { rerender } = render(<TurnTokensFooter messageId="a1" isCreatedByUser={false} />);
    expect(screen.getByTestId('pico-turn-tokens')).toHaveTextContent('用量 2.1 万 token');
    rerender(<TurnTokensFooter messageId="a2" isCreatedByUser={false} />);
    expect(screen.getByTestId('pico-turn-tokens')).toHaveTextContent('已用 3100 token · 进行中');
  });
});
