import { fireEvent, render, screen } from '@testing-library/react';
import type { PicoArtifact, PicoRunEvent } from '~/data-provider/pico/api';
import MainDeliveryStrip from '../MainDeliveryStrip';

jest.mock('~/data-provider/pico/api', () => ({
  getPicoArtifactContent: jest.fn(),
}));
jest.mock('~/utils', () => ({
  cn: (...values: Array<string | false | null | undefined>) => values.filter(Boolean).join(' '),
}));

function searchEvent(): PicoRunEvent {
  return {
    id: 'search-1',
    run_id: 'run-1',
    seq: 1,
    type: 'search.sources',
    payload: {
      tool: 'web_search',
      honest_miss: false,
      sources: [{ title: 'Gov', url: 'https://www.gov.cn/a' }],
    },
  };
}

function artifact(): PicoArtifact {
  return {
    id: 'art-1',
    title: 'note.html',
    kind: 'html',
  };
}

describe('MainDeliveryStrip column', () => {
  it('keeps sources-only 来源 inside the same max-width column as files', () => {
    render(<MainDeliveryStrip runEvents={[searchEvent()]} artifacts={[]} />);
    const sources = screen.getByTestId('pico-search-sources');
    const strip = screen.getByTestId('main-delivery-strip');
    expect(strip).toContainElement(sources);
    expect(strip.className).toContain('max-w-[797px]');
  });

  it('keeps files and sources in one column', () => {
    render(<MainDeliveryStrip runEvents={[searchEvent()]} artifacts={[artifact()]} />);
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    const strip = screen.getByTestId('main-delivery-strip');
    expect(strip).toContainElement(screen.getByTestId('pico-search-sources'));
    expect(strip).toContainElement(screen.getByTestId('main-delivery-item'));
    expect(strip.className).toContain('max-w-[797px]');
  });

  it('shows one row when the same filename was written many times', () => {
    const dupes = Array.from({ length: 8 }, (_, index) => ({
      id: `art-${index}`,
      title: 'Live Observe.pptx',
      kind: 'pptx',
    }));
    render(<MainDeliveryStrip artifacts={dupes} />);
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    expect(screen.getAllByTestId('main-delivery-item')).toHaveLength(1);
    expect(screen.getByTestId('main-delivery-toggle')).toHaveTextContent('成品 · 1');
  });

  it('does not list sidecar cover images next to a pptx', () => {
    render(
      <MainDeliveryStrip
        artifacts={[
          { id: 'deck', title: '办公尺752.pptx', kind: 'pptx' },
          { id: 'cover', title: '决策会封面图.jpg', kind: 'jpg' },
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    expect(screen.getAllByTestId('main-delivery-item')).toHaveLength(1);
    expect(screen.getByText('办公尺752.pptx')).toBeInTheDocument();
    expect(screen.queryByText('决策会封面图.jpg')).not.toBeInTheDocument();
    expect(screen.getByTestId('main-delivery-toggle')).toHaveTextContent('成品 · 1');
  });

  it('opens PDF in the result pane instead of downloading', () => {
    const onOpenResultPanel = jest.fn();
    render(
      <MainDeliveryStrip
        artifacts={[{ id: 'pdf-1', title: '通知.pdf', kind: 'pdf' }]}
        onOpenResultPanel={onOpenResultPanel}
      />,
    );
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    fireEvent.click(screen.getByTestId('main-delivery-open'));
    expect(onOpenResultPanel).toHaveBeenCalledTimes(1);
  });

  it('stays collapsed until the teacher expands it', () => {
    render(<MainDeliveryStrip artifacts={[artifact()]} />);
    expect(screen.getByTestId('main-delivery-toggle')).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('main-delivery-item')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    expect(screen.getByTestId('main-delivery-item')).toBeInTheDocument();
  });

  it('lists only the latest run files', () => {
    render(
      <MainDeliveryStrip
        runId="run-new"
        artifacts={[
          { id: 'old', title: '旧教案.docx', kind: 'docx', run_id: 'run-old' },
          { id: 'now', title: '新教案.docx', kind: 'docx', run_id: 'run-new' },
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    expect(screen.getAllByTestId('main-delivery-item')).toHaveLength(1);
    expect(screen.getByText('新教案.docx')).toBeInTheDocument();
    expect(screen.queryByText('旧教案.docx')).not.toBeInTheDocument();
  });

  it('sorts by name/size with missing values last, filters by kind, and clears filter keeping sort (#1497)', () => {
    render(
      <MainDeliveryStrip
        artifacts={[
          { id: 'a1', title: '汇报.html', kind: 'html', byte_size: 300, created_at: '2026-11-28T01:00:00Z' },
          { id: 'a2', title: 'A清单.pdf', kind: 'pdf', created_at: '2026-11-29T01:00:00Z' },
          { id: 'a3', title: '教案.docx', kind: 'docx', byte_size: 120, created_at: '2026-11-27T01:00:00Z' },
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId('main-delivery-toggle'));
    const names = () =>
      screen.getAllByTestId('main-delivery-item').map((el) => el.querySelector('p')?.textContent);

    // Size asc -> 120, 300, missing last; desc -> 300, 120, missing last
    const sizeSort = screen.getByRole('button', { name: /大小排序/ });
    fireEvent.click(sizeSort);
    expect(names()).toEqual(['教案.docx', '汇报.html', 'A清单.pdf']);
    fireEvent.click(sizeSort);
    expect(names()).toEqual(['汇报.html', '教案.docx', 'A清单.pdf']);

    // Filter via search + filter empty -> clear preserves desc sort, header still shows total 3
    fireEvent.change(screen.getByLabelText('筛选搜索'), { target: { value: '不存在' } });
    expect(screen.getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    expect(screen.getByTestId('main-delivery-toggle')).toHaveTextContent('成品 · 3');
    fireEvent.click(screen.getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(names()).toEqual(['汇报.html', '教案.docx', 'A清单.pdf']);
  });
});
