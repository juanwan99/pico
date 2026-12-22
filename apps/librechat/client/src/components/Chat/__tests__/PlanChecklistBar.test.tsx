import { fireEvent, render, screen } from '@testing-library/react';
import type { PicoRunEvent } from '~/data-provider/pico/api';
import PlanChecklistBar from '../PlanChecklistBar';

const run = { id: 'r1', task_id: 't1', status: 'running' };
const event = (seq: number, payload: Record<string, unknown>): PicoRunEvent => ({
  id: `e${seq}`, run_id: 'r1', seq, type: 'plan.progress', payload,
});

describe('PlanChecklistBar (#1967)', () => {
  it('draws nothing for a run without a plan', () => {
    const { container } = render(<PlanChecklistBar run={run} events={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  const events = [
    event(1, { method: 'setStatus', text: '📋 1/3' }),
    event(2, { method: 'setWidget', text: '☑ 读材料\n☐ 写初稿\n☐ 排版' }),
  ];

  it('is folded to one line and opens to every step', () => {
    const { rerender } = render(<PlanChecklistBar run={run} events={events} />);
    const toggle = screen.getByRole('button', { name: /计划 · 第 2 步 \/ 共 3 步/ });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('list')).not.toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.getAllByRole('listitem').map((item) => item.textContent)).toEqual([
      '☑读材料', '▶写初稿', '☐排版',
    ]);
    rerender(<PlanChecklistBar run={{ ...run, status: 'failed' }} events={events} />);
    expect(toggle).toHaveTextContent('计划 · 停在第 2 步 / 共 3 步');
    expect(screen.queryByText('▶')).not.toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.queryByRole('list')).not.toBeInTheDocument();
  });
});
