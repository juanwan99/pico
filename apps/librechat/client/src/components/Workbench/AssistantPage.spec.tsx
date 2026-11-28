import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import AssistantPage from './AssistantPage';

jest.mock('~/components/ui/pico-icons', () => ({ PicoIcon: () => <span /> }));

jest.mock('./WorkbenchShell', () => ({
  __esModule: true,
  default: ({ children, actions }: { children: React.ReactNode; actions: React.ReactNode }) => (
    <main>{actions}{children}</main>
  ),
}));

function Location() {
  return <output>{useLocation().pathname}</output>;
}

it('sorts and filters all assistants while preserving detail selection and market links', async () => {
  const user = userEvent.setup();
  render(<MemoryRouter><AssistantPage /><Location /></MemoryRouter>);

  const table = within(screen.getByRole('table'));
  const order = () => table.getAllByRole('rowheader').map((cell) =>
    within(cell).getByRole('button').textContent,
  );
  const names = ['Pico 本地助理', '文档助理', '代码搭档'];
  expect(order()).toEqual(names);
  expect(table.getByText('长文整理与可交付稿')).toBeInTheDocument();
  expect(screen.getByText('已连接')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Agent 市场' })).toBeInTheDocument();
  expect(table.getByRole('button', { name: names[0] })).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getByText('档位：Pico')).toBeInTheDocument();

  const sort = table.getByRole('button', { name: /^助理名称 column/ });
  for (const expected of [[names[0], names[2], names[1]], [names[1], names[2], names[0]], names]) {
    await user.click(sort);
    expect(order()).toEqual(expected);
  }
  const modelSort = table.getByRole('button', { name: /^档位 column/ });
  for (const expected of [names, [names[1], names[2], names[0]], names]) {
    await user.click(modelSort);
    expect(order()).toEqual(expected);
  }
  await user.click(sort);
  await user.click(screen.getByRole('button', { name: '筛选' }));
  await user.click(screen.getByRole('checkbox', { name: 'Pico' }));
  await user.click(screen.getByRole('checkbox', { name: '专家预设' }));
  await user.keyboard('{Escape}');
  expect(order()).toEqual([names[0], names[2], names[1]]);
  await user.click(screen.getByRole('button', { name: '档位：Pico ×' }));
  expect(order()).toEqual([names[2], names[1]]);

  const next = table.getByRole('button', { name: names[2] });
  next.focus();
  await user.keyboard('{Enter}');
  expect(next).toHaveAttribute('aria-pressed', 'true');
  expect(next).toHaveFocus();
  expect(screen.getByText('档位：专家预设')).toBeInTheDocument();
  expect(screen.getAllByText(names[2])).toHaveLength(2);
  await user.click(screen.getByRole('button', { name: '清除筛选' }));
  expect(order()).toEqual([names[0], names[2], names[1]]);
  expect(next).toHaveAttribute('aria-pressed', 'true');
  expect(table.getByRole('button', { name: names[0] })).toHaveAttribute('aria-pressed', 'false');
  await user.click(table.getByRole('button', { name: names[1] }));
  expect(next).toHaveAttribute('aria-pressed', 'false');
  expect(table.getByRole('button', { name: names[1] })).toHaveAttribute('aria-pressed', 'true');
  expect(screen.getAllByText(names[1])).toHaveLength(2);

  await user.click(screen.getByRole('button', { name: '添加助理（市场）' }));
  expect(screen.getByText('/agents')).toBeInTheDocument();
});
