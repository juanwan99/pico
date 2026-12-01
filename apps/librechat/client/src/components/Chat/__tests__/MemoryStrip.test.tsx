import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { deletePicoMemory, listPicoMemory } from '~/data-provider/pico/api';
import MemoryStrip from '../MemoryStrip';

jest.mock('~/data-provider/pico/api', () => ({
  listPicoMemory: jest.fn(),
  deletePicoMemory: jest.fn(),
}));

const mockList = listPicoMemory as jest.MockedFunction<typeof listPicoMemory>;
const mockDelete = deletePicoMemory as jest.MockedFunction<typeof deletePicoMemory>;

describe('MemoryStrip', () => {
  beforeEach(() => {
    mockList.mockReset();
    mockDelete.mockReset();
  });

  it('shows empty copy when there is no memory', async () => {
    mockList.mockResolvedValue({ files: [] });
    render(<MemoryStrip />);
    expect(await screen.findByText('暂无跨窗短记')).toBeInTheDocument();
  });

  it('lists a memory file and deletes it', async () => {
    mockList
      .mockResolvedValueOnce({ files: [{ name: 'MEMORY.md', text: '我要简体' }] })
      .mockResolvedValueOnce({ files: [] });
    mockDelete.mockResolvedValue({ ok: true, name: 'MEMORY.md' });
    render(<MemoryStrip />);
    expect(await screen.findByText('MEMORY.md')).toBeInTheDocument();
    expect(screen.getByText('我要简体')).toBeInTheDocument();
    await userEvent.click(screen.getByTestId('pico-memory-delete'));
    await waitFor(() => expect(mockDelete).toHaveBeenCalledWith('MEMORY.md'));
  });

  it('sorts, filters, clears keeping sort, preserves state after delete, and hides bar on empty state (#1497)', async () => {
    const user = userEvent.setup();
    mockList
      .mockResolvedValueOnce({
        files: [
          { name: 'notes.md', text: '短记' },
          { name: 'A_EMPTY.md', text: '   ' },
          { name: 'MEMORY.md', text: '一段更长的跨窗记忆内容' },
        ],
      })
      .mockResolvedValueOnce({
        files: [
          { name: 'notes.md', text: '短记' },
          { name: 'MEMORY.md', text: '一段更长的跨窗记忆内容' },
        ],
      });
    mockDelete.mockResolvedValue({ ok: true, name: 'A_EMPTY.md' });

    render(<MemoryStrip />);
    expect(await screen.findByText('MEMORY.md')).toBeInTheDocument();

    const names = () =>
      screen.getAllByTestId('pico-memory-item').map((el) => el.querySelector('p')?.textContent);

    // Length desc: MEMORY.md (11), notes.md (2), A_EMPTY.md (0)
    const lenSort = screen.getByRole('button', { name: /长度排序/ });
    await user.click(lenSort);
    await user.click(lenSort);
    expect(names()).toEqual(['MEMORY.md', 'notes.md', 'A_EMPTY.md']);

    // Filter status 空内容 -> only A_EMPTY.md
    await user.click(screen.getByRole('button', { name: '筛选' }));
    await user.click(screen.getByLabelText('空内容'));
    expect(names()).toEqual(['A_EMPTY.md']);

    // Delete keeps sort & filter (now filtered empty), clearing restores remaining items in desc order
    await user.click(screen.getByTestId('pico-memory-delete'));
    await waitFor(() => expect(mockDelete).toHaveBeenCalledWith('A_EMPTY.md'));
    expect(await screen.findByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    await user.click(screen.getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(names()).toEqual(['MEMORY.md', 'notes.md']);
  });
});
