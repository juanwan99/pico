import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import PicoListBar, { PicoFilterEmpty, usePicoListControls, type PicoListFilter, type PicoListSort } from './PicoListBar';

type Row = { id: string; name: string; score?: number; kind: string; group: string };
const ROWS: Row[] = [
  { id: 'b', name: '通知B', score: 20, kind: '文档', group: '教务处' },
  { id: 'm', name: '空分M', kind: '表格', group: '年级组' },
  { id: 'a', name: '安排A', score: 5, kind: '文档', group: '年级组' },
  { id: 'c', name: '计划C', score: 12, kind: '图片', group: '教务处' },
];
const SORTS: PicoListSort<Row>[] = [
  { id: 'name', label: '名称', value: (r) => r.name, type: 'text' },
  { id: 'score', label: '时间', value: (r) => r.score, type: 'number' },
];
const FILTERS: PicoListFilter<Row>[] = [
  { label: '类型', value: (r) => r.kind },
  { label: '位置', value: (r) => r.group },
];

function Harness({ data = ROWS }: { data?: Row[] }) {
  const ctrl = usePicoListControls(data, { sorts: SORTS, filters: FILTERS, queryText: (r) => `${r.name} ${r.group}` });
  return (
    <div>
      <PicoListBar sorts={SORTS} sort={ctrl.sort} onToggleSort={ctrl.toggleSort} choices={ctrl.choices} selected={ctrl.selected} onToggleFilter={ctrl.toggleFilter} onClearFilters={ctrl.clearFilters} query={ctrl.query} onQueryChange={ctrl.setQuery} searchPlaceholder="筛条目…" />
      {data.length === 0 ? <p>原始空态</p> : ctrl.visibleRows.length === 0 && ctrl.hasActiveFilter ? <PicoFilterEmpty onClear={ctrl.clearFilters} /> : <ul>{ctrl.visibleRows.map((row) => <li key={row.id}>{row.name}</li>)}</ul>}
    </div>
  );
}

const names = () => screen.getAllByRole('listitem').map((el) => el.textContent);

describe('PicoListBar', () => {
  it('cycles tri-state sort by keyboard with missing values always last and restores source order', async () => {
    render(<Harness />);
    const user = userEvent.setup();
    const btn = screen.getByRole('button', { name: /^时间排序/ });
    btn.focus();
    await user.keyboard('{Enter}');
    expect(names()).toEqual(['安排A', '计划C', '通知B', '空分M']);
    await user.keyboard(' ');
    expect(names()).toEqual(['通知B', '计划C', '安排A', '空分M']);
    await user.keyboard('{Enter}');
    expect(names()).toEqual(['通知B', '空分M', '安排A', '计划C']);
  });

  it('supports OR within column, AND across columns, chip removal and clear preserving sort', async () => {
    render(<Harness />);
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: /^时间排序/ }));
    await user.click(screen.getByRole('button', { name: '筛选' }));
    for (const v of ['文档', '表格', '年级组']) await user.click(screen.getByRole('checkbox', { name: v }));
    await user.keyboard('{Escape}');
    expect(names()).toEqual(['安排A', '空分M']);
    await user.click(screen.getByRole('button', { name: '类型：表格 ×' }));
    expect(names()).toEqual(['安排A']);
    await user.type(screen.getByPlaceholderText('筛条目…'), '不存在');
    expect(screen.getByText('暂无符合筛选的记录')).toBeInTheDocument();
    const clears = screen.getAllByRole('button', { name: '清除筛选' });
    await user.click(clears[clears.length - 1]);
    expect(names()).toEqual(['安排A', '计划C', '通知B', '空分M']);
  });

  it('keeps original empty state distinct from filtered empty state', () => {
    render(<Harness data={[]} />);
    expect(screen.getByText('原始空态')).toBeInTheDocument();
    expect(screen.queryByText('暂无符合筛选的记录')).not.toBeInTheDocument();
  });
});
