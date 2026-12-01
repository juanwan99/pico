import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  getPicoSandboxScreenshot,
  getPicoSandboxSession,
  openPicoSandboxDocument,
  streamPicoSandbox,
} from '~/data-provider/pico/api';
import SandboxWebPane from '../SandboxWebPane';

jest.mock('~/data-provider/pico/api', () => ({
  destroyPicoSandboxSession: jest.fn(),
  focusPicoSandboxWindow: jest.fn(),
  getPicoSandboxScreenshot: jest.fn(),
  getPicoSandboxSession: jest.fn(),
  holdPicoSandboxSession: jest.fn(),
  openPicoSandboxDocument: jest.fn(),
  postPicoSandboxInput: jest.fn(),
  streamPicoSandbox: jest.fn(() => () => undefined),
}));
jest.mock('~/utils', () => ({
  cn: (...values: Array<string | false | null | undefined>) => values.filter(Boolean).join(' '),
}));

describe('SandboxWebPane download files sort/filter (#1497)', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    (getPicoSandboxScreenshot as jest.Mock).mockResolvedValue(
      new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }),
    );
    (getPicoSandboxSession as jest.Mock).mockResolvedValue({
      session_id: 'sbox_files_1',
      kind: 'files',
      title: '下载文件',
      files: [{ name: '成绩表.xlsx' }, { name: 'A通知.pdf' }, { name: '教案.docx' }],
      windows: [{ id: 'w-files', kind: 'files', title: '文件' }],
      focused_window_id: 'w-files',
    });
    (openPicoSandboxDocument as jest.Mock).mockResolvedValue({});
    (streamPicoSandbox as jest.Mock).mockReturnValue(() => undefined);
    global.URL.createObjectURL = jest.fn(() => 'blob:mock');
    global.URL.revokeObjectURL = jest.fn();
  });

  it('sorts, filters by format, clears filter keeping sort, and opens clicked file', async () => {
    const user = userEvent.setup();
    const onOpenOfficeFile = jest.fn();
    render(
      <SandboxWebPane
        sessionId="sbox_files_1"
        initialTitle="下载文件"
        onOpenOfficeFile={onOpenOfficeFile}
      />,
    );

    const list = await screen.findByTestId('sandbox-file-list');
    const fileButtons = () =>
      Array.from(list.querySelectorAll<HTMLButtonElement>('[data-testid^="sandbox-file-"]')).map(
        (b) => b.textContent?.trim(),
      );
    expect(fileButtons()).toEqual(['成绩表.xlsx', 'A通知.pdf', '教案.docx']);

    // Sort by 名称 asc -> desc (zh-CN localeCompare: 成绩表 c < 教案 j < A通知 latin)
    const nameSort = screen.getByRole('button', { name: /名称排序/ });
    await user.click(nameSort);
    expect(fileButtons()).toEqual(['成绩表.xlsx', '教案.docx', 'A通知.pdf']);
    await user.click(nameSort);
    expect(fileButtons()).toEqual(['A通知.pdf', '教案.docx', '成绩表.xlsx']);

    // Filter format 表格
    await user.click(screen.getByRole('button', { name: '筛选' }));
    await user.click(screen.getByLabelText('表格'));
    expect(fileButtons()).toEqual(['成绩表.xlsx']);

    // Search miss -> empty state -> clear filter preserves desc sort
    fireEvent.change(screen.getByLabelText('筛选搜索'), { target: { value: '无此文件' } });
    expect(screen.getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    await user.click(screen.getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(fileButtons()).toEqual(['A通知.pdf', '教案.docx', '成绩表.xlsx']);

    // Click office vs non-office file
    await user.click(screen.getByTestId('sandbox-file-成绩表.xlsx'));
    expect(onOpenOfficeFile).toHaveBeenCalledWith('成绩表.xlsx');
    await user.click(screen.getByTestId('sandbox-file-A通知.pdf'));
    await waitFor(() =>
      expect(openPicoSandboxDocument).toHaveBeenCalledWith({ filename: 'A通知.pdf' }),
    );
  });
});
