import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import SchoolFilesDirectory from './SchoolFilesDirectory';
import { PicoHttpError, listEduFields, searchEduSchoolMaterials } from '~/data-provider/pico/api';

jest.mock('~/utils', () => ({ cn: (...c: Array<string | false | null | undefined>) => c.filter(Boolean).join(' ') }));
jest.mock('~/components/ui/pico-icons', () => ({ PicoIcon: ({ name }: { name: string }) => <span data-testid={`pico-icon-${name}`} /> }));
jest.mock('~/data-provider/pico/api', () => ({ ...jest.requireActual('~/data-provider/pico/api'), listEduFields: jest.fn(), searchEduSchoolMaterials: jest.fn() }));
const mockFields = listEduFields as jest.MockedFunction<typeof listEduFields>;
const mockSearch = searchEduSchoolMaterials as jest.MockedFunction<typeof searchEduSchoolMaterials>;

describe('SchoolFilesDirectory', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    mockFields.mockResolvedValue({
      fields: [{ id: 'f-2', name: '教务处', type: 'semi_permanent', followed: false }, { id: 'f-1', name: '校长室', type: 'semi_permanent', followed: true }, { id: 'f-3', name: '个人备课', type: 'personal', followed: false }],
    });
    mockSearch.mockImplementation(async (q = '', fieldId = '') => {
      if (q === '课表') return { items: [{ id: 'm-9', fieldId: 'f-1', title: '秋季总课表', kind: 'table' }] };
      if (fieldId === 'f-2') return { items: [{ id: 'm-2', fieldId: 'f-2', title: '教学计划.docx', kind: 'material' }, { id: 'm-1', fieldId: 'f-2', title: '成绩汇总表', kind: 'table' }] };
      return { items: [] };
    });
  });

  it('avoids N+1 fan-out on mount and supports tri-state sort + filters', async () => {
    const user = userEvent.setup();
    render(<SchoolFilesDirectory />);
    expect(await screen.findByTestId('school-dir-folder-f-2')).toBeInTheDocument();
    expect(mockFields).toHaveBeenCalledTimes(1); expect(mockSearch).not.toHaveBeenCalled();

    const fieldOrder = () => [...screen.getByTestId('school-files-directory').querySelectorAll('section[data-testid^="school-dir-folder-"]')].map((e) => e.getAttribute('data-testid'));
    await user.click(screen.getByTestId('school-dir-folder-toggle-f-2'));
    expect(await screen.findByText('成绩汇总表')).toBeInTheDocument();

    const nameSort = screen.getByRole('button', { name: /^名称排序/ });
    await user.click(nameSort); expect(fieldOrder()).toEqual(['school-dir-folder-f-3', 'school-dir-folder-f-2', 'school-dir-folder-f-1']);
    await user.click(nameSort); expect(fieldOrder()).toEqual(['school-dir-folder-f-1', 'school-dir-folder-f-2', 'school-dir-folder-f-3']);

    await user.click(screen.getByRole('button', { name: '筛选' }));
    expect(screen.queryByText(/半永久/)).not.toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: '长期部门' })).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: '我的部门' }));
    await user.click(screen.getByRole('checkbox', { name: '数据表' }));
    await user.keyboard('{Escape}');
    expect(screen.getByText('成绩汇总表')).toBeInTheDocument();
    expect(screen.queryByText('教学计划.docx')).not.toBeInTheDocument();
    expect(screen.queryByTestId('school-dir-folder-f-1')).not.toBeInTheDocument();

    await user.type(screen.getByPlaceholderText('筛部门或文档…'), '不存在的文档');
    expect(await screen.findByText('暂无符合筛选的记录')).toBeInTheDocument();
    const clears = screen.getAllByRole('button', { name: '清除筛选' });
    await user.click(clears[clears.length - 1]);
    expect(screen.getByRole('button', { name: '名称排序（降序）' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('searches across unexpanded fields, keeps docs when matching field name, collapses on load error, and checks 403 status', async () => {
    const user = userEvent.setup();
    const { unmount } = render(<SchoolFilesDirectory />);
    expect(await screen.findByTestId('school-dir-folder-f-1')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('筛部门或文档…'), '课表');
    expect(await screen.findByText('秋季总课表')).toBeInTheDocument();
    await waitFor(() => expect(mockSearch).toHaveBeenCalledWith('课表', ''));
    expect(screen.getByTestId('school-dir-folder-toggle-f-1')).toHaveAttribute('aria-expanded', 'true');

    await user.clear(screen.getByPlaceholderText('筛部门或文档…'));
    await user.click(screen.getByTestId('school-dir-folder-toggle-f-2'));
    expect(await screen.findByText('教学计划.docx')).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText('筛部门或文档…'), '教务处');
    expect(screen.getByText('教学计划.docx')).toBeInTheDocument();

    await user.clear(screen.getByPlaceholderText('筛部门或文档…'));
    mockSearch.mockRejectedValueOnce(new Error('502'));
    await user.click(screen.getByTestId('school-dir-folder-toggle-f-3'));
    expect(await screen.findByText('学校文档现在列不出')).toBeInTheDocument();
    expect(screen.getByTestId('school-dir-folder-toggle-f-3')).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('正在列出文档…')).not.toBeInTheDocument();
    unmount();

    mockFields.mockResolvedValueOnce({ fields: [] });
    const r2 = render(<SchoolFilesDirectory />);
    expect(await screen.findByText('还没有有权的部门')).toBeInTheDocument();
    expect(screen.queryByText('暂无符合筛选的记录')).not.toBeInTheDocument();
    r2.unmount();

    mockFields.mockRejectedValueOnce(new PicoHttpError('没有权限访问', 0, 403));
    render(<SchoolFilesDirectory />);
    expect(await screen.findByText('无权看这份材料')).toBeInTheDocument();
  });
});
