import React from 'react';
import { render, screen } from '@testing-library/react';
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
