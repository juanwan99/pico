import React from 'react';
import { render, screen } from '@testing-library/react';
import { APIError } from 'openai/core/error';
import Error from '../Error';

jest.mock('../CodeBlock', () => () => null);

jest.mock('~/hooks', () => ({
  useLocalize:
    () =>
    (key: string): string =>
      (jest.requireActual('~/locales/en/translation.json') as Record<string, string>)[key] ?? key,
}));

describe('Pico interrupted reply copy', () => {
  it.each([
    'terminated',
    'An error occurred while processing the request: terminated',
    'run owner was lost during API restart',
    'Something went wrong. Error message we encountered: terminated',
  ])('keeps an interruption visible without invented controls: %s', (raw) => {
    render(<Error text={raw} />);
    expect(screen.getByText(/中断/)).toBeInTheDocument();
    expect(screen.queryByText(/重新运行|应一致|侧栏失败说明/)).not.toBeInTheDocument();
  });
});

it.each([
  [403, 'tokens.exhausted', '今日 AI 用量已达上限，明天 0 点恢复；如需提高，请联系学校管理员'],
  [502, 'edu.unreachable', '学校现在连不上（连接超时）'],
] as const)('shows the original %i chat message from the OpenAI SDK', (status, code, message) => {
  const detail = { code, message };
  const error = APIError.generate(status, { detail, error: detail }, undefined, new Headers());
  const { rerender } = render(
    <Error text={`An error occurred while processing the request: ${error.message}`} />,
  );
  expect(screen.getByText(message)).toBeInTheDocument();
  rerender(<Error text={error.message} />);
  expect(screen.getByText(message)).toBeInTheDocument();
});
