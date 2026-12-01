import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  confirmPicoChange,
  listPicoChanges,
  rejectPicoChange,
  type PicoChange,
} from '~/data-provider/pico/api';
import ChangeConfirmBanner from '../ChangeConfirmBanner';

jest.mock('~/data-provider/pico/api', () => ({
  listPicoChanges: jest.fn(),
  confirmPicoChange: jest.fn(),
  rejectPicoChange: jest.fn(),
}));
jest.mock('~/utils', () => ({
  cn: (...values: Array<string | false | null | undefined>) => values.filter(Boolean).join(' '),
}));

const mockList = listPicoChanges as jest.MockedFunction<typeof listPicoChanges>;
const mockConfirm = confirmPicoChange as jest.MockedFunction<typeof confirmPicoChange>;
const mockReject = rejectPicoChange as jest.MockedFunction<typeof rejectPicoChange>;

const sampleChanges: PicoChange[] = [
  {
    id: 'c-1',
    task_id: 'task-1',
    title: '丙项调整',
    summary: '修改排课表',
    status: 'confirmed',
    created_at: '2026-11-28T08:00:00Z',
  },
  {
    id: 'c-2',
    task_id: 'task-1',
    title: '甲项变更',
    summary: '导入年级名单',
    status: 'proposed',
    created_at: null,
  },
  {
    id: 'c-3',
    task_id: 'task-1',
    title: '乙项回退',
    summary: '撤销通知',
    status: 'rejected',
    created_at: '2026-11-29T08:00:00Z',
  },
];

describe('ChangeConfirmBanner sort/filter (#1497)', () => {
  beforeEach(() => {
    mockList.mockReset();
    mockConfirm.mockReset();
    mockReject.mockReset();
  });

  it('renders nothing when there are no changes', async () => {
    mockList.mockResolvedValue({ changes: [] });
    const { container } = render(<ChangeConfirmBanner taskId="task-1" />);
    await waitFor(() => expect(mockList).toHaveBeenCalledWith({ taskId: 'task-1' }));
    expect(container.firstChild).toBeNull();
  });

  it('supports 3-state sort with missing time last, status filter, filter-empty clear keeping sort, and keeps state after confirm', async () => {
    const user = userEvent.setup();
    mockList
      .mockResolvedValueOnce({ changes: sampleChanges })
      .mockResolvedValueOnce({
        changes: sampleChanges.map((item) =>
          item.id === 'c-2' ? { ...item, status: 'confirmed' as const } : item,
        ),
      });
    mockConfirm.mockResolvedValue({ change: { ...sampleChanges[1], status: 'confirmed' } });

    render(<ChangeConfirmBanner taskId="task-1" />);
    expect(await screen.findByText('丙项调整')).toBeInTheDocument();

    const titles = () => screen.getAllByTestId('s7-change-item').map((el) => el.textContent || '');
    expect(titles()[0]).toContain('丙项调整');

    // Time asc -> missing created_at ('甲项变更') goes last; desc -> missing still last.
    const timeSort = screen.getByRole('button', { name: /时间排序/ });
    await user.click(timeSort);
    expect(titles().map((t) => t.slice(0, 4))).toEqual(['丙项调整', '乙项回退', '甲项变更']);
    await user.click(timeSort);
    expect(titles().map((t) => t.slice(0, 4))).toEqual(['乙项回退', '丙项调整', '甲项变更']);

    // Filter by status 待确认, then search mismatch -> filter-empty -> clear preserves time desc sort.
    await user.click(screen.getByRole('button', { name: '筛选' }));
    await user.click(screen.getByLabelText('待确认'));
    expect(screen.getAllByTestId('s7-change-item')).toHaveLength(1);
    expect(titles()[0]).toContain('甲项变更');

    fireEvent.change(screen.getByLabelText('筛选搜索'), { target: { value: '不存在' } });
    expect(screen.getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    await user.click(screen.getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(titles().map((t) => t.slice(0, 4))).toEqual(['乙项回退', '丙项调整', '甲项变更']);

    // Confirm keeps current time desc sort after refresh.
    await user.click(screen.getByTestId('s7-confirm-button'));
    await waitFor(() => expect(mockConfirm).toHaveBeenCalledWith('c-2'));
    await waitFor(() => expect(mockList).toHaveBeenCalledTimes(2));
    expect(titles().map((t) => t.slice(0, 4))).toEqual(['乙项回退', '丙项调整', '甲项变更']);
  });
});
