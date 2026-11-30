/**
 * T-FILES-PLACE: sidebar tree — new-first under open folder, delete empty, transfer.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import FilesDirectoryPanel from '~/components/Workbench/FilesDirectoryPanel';
import {
  createMyFolder,
  deleteMyFolder,
  listEduFields,
  listMyFolders,
  listMyPicoArtifacts,
  renameMyFolder,
} from '~/data-provider/pico/api';

jest.mock('~/utils', () => ({
  cn: (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(' '),
}));

jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: ({ name }: { name: string }) => <span data-testid={`pico-icon-${name}`} />,
}));

jest.mock('~/data-provider/pico/api', () => ({
  createMyFolder: jest.fn(),
  deleteMyFolder: jest.fn(),
  getPicoArtifactContent: jest.fn(),
  listEduFields: jest.fn(),
  listMyFolders: jest.fn(),
  listMyPicoArtifacts: jest.fn(),
  renameMyFolder: jest.fn(),
  transferMyArtifact: jest.fn(),
}));

const mockCreate = createMyFolder as jest.MockedFunction<typeof createMyFolder>;
const mockDelete = deleteMyFolder as jest.MockedFunction<typeof deleteMyFolder>;
const mockRename = renameMyFolder as jest.MockedFunction<typeof renameMyFolder>;
const mockFields = listEduFields as jest.MockedFunction<typeof listEduFields>;
const mockFolders = listMyFolders as jest.MockedFunction<typeof listMyFolders>;
const mockMine = listMyPicoArtifacts as jest.MockedFunction<typeof listMyPicoArtifacts>;

describe('FilesDirectoryPanel', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    mockFields.mockResolvedValue({ fields: [{ id: 'field-1', name: '本学期排课' }] });
    mockMine.mockResolvedValue({
      artifacts: [{ id: 'art-1', title: '通知.html', kind: 'html', folder_id: '' }],
    });
    mockCreate.mockResolvedValue({ folder: { id: 'fold-1', name: '新建文件夹', parent_id: '' } });
    mockRename.mockResolvedValue({ folder: { id: 'fold-1', name: '备课', parent_id: '' } });
    mockDelete.mockResolvedValue({ ok: true, id: 'fold-1' });
    mockFolders.mockResolvedValue({ folders: [] });
  });

  it('creates under open root via first new icon, renames, keeps tree icons, can transfer', async () => {
    mockFolders
      .mockResolvedValueOnce({ folders: [] })
      .mockResolvedValue({ folders: [{ id: 'fold-1', name: '新建文件夹', parent_id: '' }] });
    render(<FilesDirectoryPanel />);
    expect(await screen.findByTestId('files-directory')).toBeInTheDocument();
    expect(await screen.findByTestId('my-files-tree')).toBeInTheDocument();
    expect(screen.queryByText('当前文件夹')).not.toBeInTheDocument();
    expect(await screen.findByTestId('my-files-transfer-art-1')).toBeInTheDocument();
    expect(screen.getAllByTestId('pico-icon-folder-open').length).toBeGreaterThan(0);
    // Edu fields are not fetched until 转到学校 opens.
    expect(mockFields).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('my-files-create-folder'));
    await waitFor(() => {
      expect(mockCreate).toHaveBeenCalledWith('', '');
    });
    const rename = await screen.findByTestId('my-files-folder-rename-fold-1');
    fireEvent.change(rename, { target: { value: '备课' } });
    fireEvent.blur(rename);
    await waitFor(() => {
      expect(mockRename).toHaveBeenCalledWith('fold-1', '备课');
    });
    fireEvent.click(screen.getByTestId('my-files-transfer-art-1'));
    expect(await screen.findByTestId('my-files-transfer-dialog')).toBeInTheDocument();
    await waitFor(() => {
      expect(mockFields).toHaveBeenCalled();
    });
  });

  it('creates nested folder as first icon under an opened folder', async () => {
    mockFolders.mockResolvedValue({
      folders: [{ id: 'fold-1', name: '备课', parent_id: '' }],
    });
    mockCreate.mockResolvedValue({
      folder: { id: 'fold-2', name: '新建文件夹', parent_id: 'fold-1' },
    });
    render(<FilesDirectoryPanel />);
    expect(await screen.findByTestId('my-files-folder-fold-1')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('my-files-tree-toggle-fold-1'));
    expect(await screen.findByTestId('my-files-create-folder-fold-1')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('my-files-create-folder-fold-1'));
    await waitFor(() => {
      expect(mockCreate).toHaveBeenCalledWith('', 'fold-1');
    });
  });

  it('deletes an empty folder and blocks non-empty', async () => {
    mockFolders.mockResolvedValue({
      folders: [
        { id: 'empty-1', name: '空夹', parent_id: '' },
        { id: 'full-1', name: '有文件', parent_id: '' },
      ],
    });
    mockMine.mockResolvedValue({
      artifacts: [{ id: 'art-2', title: '页.html', kind: 'html', folder_id: 'full-1' }],
    });
    render(<FilesDirectoryPanel />);
    expect(await screen.findByTestId('my-files-folder-delete-empty-1')).toBeEnabled();
    expect(screen.getByTestId('my-files-folder-delete-full-1')).toBeDisabled();
    fireEvent.click(screen.getByTestId('my-files-folder-delete-empty-1'));
    await waitFor(() => {
      expect(mockDelete).toHaveBeenCalledWith('empty-1');
    });
  });

  it('does not offer a second local-upload mouth on 我的文件', async () => {
    render(<FilesDirectoryPanel />);
    expect(await screen.findByTestId('files-directory')).toBeInTheDocument();
    expect(screen.queryByTestId('my-files-upload')).not.toBeInTheDocument();
    expect(screen.queryByTestId('my-files-upload-input')).not.toBeInTheDocument();
  });

  it('paginates full list, classifies edu_office by ext first, keeps rename visible when filtered, and guards empty delete', async () => {
    mockFolders
      .mockResolvedValueOnce({ folders: [{ id: 'f-b', name: '备课', parent_id: '' }, { id: 'f-a', name: '成绩夹', parent_id: '' }] })
      .mockResolvedValue({ folders: [{ id: 'f-b', name: '备课', parent_id: '' }, { id: 'f-a', name: '成绩夹', parent_id: '' }, { id: 'fold-1', name: '新建文件夹', parent_id: '' }] });
    mockMine
      .mockResolvedValueOnce({
        has_more: true, next_offset: 2,
        artifacts: [{ id: 'art-1', title: '通知.html', kind: 'html', folder_id: '', created_at: '2026-11-20T09:00:00' }, { id: 'art-2', title: '空时间.docx', kind: 'docx', folder_id: '' }],
      })
      .mockResolvedValue({
        has_more: false, next_offset: null,
        artifacts: [
          { id: 'art-3', title: '总表.xlsx', kind: 'xlsx', folder_id: 'f-a', created_at: '2026-11-10T09:00:00' },
          { id: 'art-4', title: '手册.pdf', kind: 'edu_office', folder_id: 'f-b', created_at: '2026-11-15T09:00:00' },
        ],
      });
    const user = userEvent.setup();
    render(<FilesDirectoryPanel />);
    expect(await screen.findByTestId('my-generated-art-1')).toBeInTheDocument();
    await waitFor(() => expect(mockMine).toHaveBeenCalledTimes(2));

    const timeSort = screen.getByRole('button', { name: /^时间排序/ });
    const rootOrder = () => [...screen.getByTestId('my-files-tree').querySelectorAll('[data-testid^="my-generated-"]')].map((e) => e.getAttribute('data-testid'));
    await user.click(timeSort);
    expect(rootOrder()).toEqual(['my-generated-art-1', 'my-generated-art-2']);
    await user.click(timeSort);
    expect(rootOrder()).toEqual(['my-generated-art-1', 'my-generated-art-2']);

    await user.click(screen.getByRole('button', { name: '筛选' }));
    await user.click(screen.getByRole('checkbox', { name: 'PDF' }));
    await user.keyboard('{Escape}');
    expect(await screen.findByTestId('my-generated-art-4')).toBeInTheDocument();
    expect(screen.getByTestId('my-files-folder-delete-f-b')).toBeDisabled();
    await user.click(screen.getByRole('button', { name: '类型：PDF ×' }));

    await user.type(screen.getByPlaceholderText('筛文件或文件夹…'), '完全不存在');
    expect(screen.getByText('暂无符合筛选的记录')).toBeInTheDocument();
    const clears = screen.getAllByRole('button', { name: '清除筛选' });
    await user.click(clears[clears.length - 1]);
    expect(screen.getByRole('button', { name: '时间排序（降序）' })).toHaveAttribute('aria-pressed', 'true');

    await user.click(screen.getByRole('button', { name: '筛选' }));
    await user.click(screen.getByRole('checkbox', { name: '网页' }));
    await user.keyboard('{Escape}');
    await user.click(screen.getByTestId('my-files-create-folder'));
    expect(await screen.findByTestId('my-files-folder-rename-fold-1')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '类型：网页 ×' })).toBeInTheDocument();
  });

  it('surfaces fetch failure and stalled pagination instead of swallowing them', async () => {
    mockMine.mockRejectedValueOnce(new Error('拉取失败500'));
    const { unmount } = render(<FilesDirectoryPanel />);
    expect(await screen.findByRole('alert')).toHaveTextContent('拉取失败500');
    unmount();

    mockMine.mockResolvedValueOnce({ has_more: true, next_offset: 0, artifacts: [{ id: 'art-1', title: '页.html', kind: 'html', folder_id: '' }] });
    render(<FilesDirectoryPanel />);
    expect(await screen.findByRole('alert')).toHaveTextContent('分页异常');
  });
});
