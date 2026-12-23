import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { dataService, Permissions, PermissionTypes, type TSkillSummary } from 'librechat-data-provider';
import { MemoryRouter, useLocation } from 'react-router-dom';
import CapabilityHubPage from './CapabilityHubPage';

const mockUseAccess = jest.fn();
let mockUserId = 'user-1';
let mockRole = 'ADMIN';

jest.mock('~/utils', () => ({
  cn: (...classes: unknown[]) =>
    classes
      .flatMap((value) => (typeof value === 'string' ? [value] : []))
      .filter(Boolean)
      .join(' '),
}));

jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: () => <span />,
}));

jest.mock('./WorkbenchShell', () => ({
  __esModule: true,
  default: ({ children, title }: { children: React.ReactNode; title: string }) => (
    <main>
      <h1>{title}</h1>
      {children}
    </main>
  ),
}));

jest.mock('librechat-data-provider', () => {
  const actual = jest.requireActual('librechat-data-provider');
  return { ...actual, dataService: {
    ...actual.dataService, listSkills: jest.fn(), getSkillStates: jest.fn(),
    updateSkillStates: jest.fn(),
  } };
});

jest.mock('@librechat/client', () => ({
  ...jest.requireActual('@librechat/client'), useToastContext: () => ({ showToast: jest.fn() }),
}));

jest.mock('~/data-provider', () => ({
  ...jest.requireActual('~/data-provider/Skills/queries'), useGetStartupConfig: () => ({}),
}));

jest.mock('~/hooks', () => ({
  useAuthContext: () => ({ user: { id: mockUserId, role: mockRole }, roles: { [mockRole]: {} } }),
  useHasAccess: (...args: unknown[]) => mockUseAccess(...args),
  useLocalize: () => (key: string) => key,
  get useSkillActiveState() {
    return jest.requireActual('~/hooks/Skills/useSkillActiveState').default;
  },
}));

const skills = [
  {
    _id: 'skill-chat', name: 'skill.chat', displayTitle: '闲聊', description: '纯对话',
    author: 'user-1', source: 'inline',
  },
  {
    _id: 'skill-bravo', name: 'Bravo', description: '共同摘要', author: 'user-2', source: 'inline',
  },
  {
    _id: 'skill-alpha', name: 'Alpha', description: '共同摘要', author: 'user-1', source: 'inline',
  },
] satisfies Array<Partial<TSkillSummary>>;

const listSkills = jest.mocked(dataService.listSkills);
const getStates = jest.mocked(dataService.getSkillStates);
const updateStates = jest.mocked(dataService.updateSkillStates);

function skillPage(rows: Array<Partial<TSkillSummary>>, after: string | null = null) {
  return { skills: rows as TSkillSummary[], has_more: after !== null, after };
}

function Location() {
  const { pathname, hash } = useLocation();
  return <output>{pathname}{hash}</output>;
}

function renderPage(entry = '/capability') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (showPage = true) => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        {showPage && <CapabilityHubPage />}
        <Location />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const page = render(tree());
  return { ...page, refresh: (showPage?: boolean) => page.rerender(tree(showPage)) };
}

const rowTitles = () =>
  screen.getAllByRole('rowheader').map((cell) => cell.textContent);

async function selectFilters(user: ReturnType<typeof userEvent.setup>, ...values: string[]) {
  await user.click(screen.getByRole('button', { name: '筛选' }));
  for (const value of values) {
    await user.click(screen.getByRole('checkbox', { name: value }));
  }
  await user.keyboard('{Escape}');
}

async function expectSort(user: ReturnType<typeof userEvent.setup>, column: string, ...orders: string[][]) {
  const header = screen.getByRole('button', { name: new RegExp(`^${column} column`) });
  for (const order of orders) {
    await user.click(header);
    expect(rowTitles()).toEqual(order);
  }
}

describe('CapabilityHubPage', () => {
  beforeEach(() => {
    mockUserId = 'user-1';
    mockRole = 'ADMIN';
    mockUseAccess.mockReturnValue(true);
    listSkills.mockReset().mockResolvedValue(skillPage(skills));
    getStates.mockReset().mockResolvedValue({});
    updateStates.mockImplementation(async (skillStates) => skillStates);
  });

  it('blocks a cached catalog for a denied role and rechecks before showing it again', async () => {
    const page = renderPage();
    await screen.findByRole('switch', { name: 'Bravo 已关闭' });
    page.refresh(false);
    mockRole = 'USER';
    mockUseAccess.mockReturnValue(false);
    page.refresh();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    expect(listSkills).toHaveBeenCalledTimes(1);
    expect(mockUseAccess).toHaveBeenCalledWith({
      permissionType: PermissionTypes.SKILLS, permission: Permissions.USE,
    });
    listSkills.mockResolvedValue(skillPage([skills[1]]));
    mockUserId = 'user-2';
    mockUseAccess.mockReturnValue(true);
    page.refresh();
    expect(screen.queryByText('闲聊')).not.toBeInTheDocument();
    await screen.findByRole('switch', { name: 'Bravo 已开启' });
    expect(listSkills).toHaveBeenCalledTimes(2);
  });

  it('retries the saved active states before showing a status or toggle', async () => {
    getStates.mockRejectedValueOnce(new Error('503')).mockResolvedValue({ 'skill-chat': false });
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByRole('alert')).toHaveTextContent('技能启用状态暂时不可用');
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '重试' }));
    expect(await screen.findByRole('switch', { name: '闲聊 已关闭' })).toBeInTheDocument();
    expect(getStates).toHaveBeenCalledTimes(2);
    expect(listSkills).toHaveBeenCalledTimes(1);
  });

  it('fetches every permitted page before making the table available', async () => {
    const first = Array.from({ length: 100 }, (_, index) => ({
      ...skills[0], _id: `skill-${index}`,
    }));
    let finishLastPage!: (page: ReturnType<typeof skillPage>) => void;
    const lastPage = new Promise<ReturnType<typeof skillPage>>((resolve) => {
      finishLastPage = resolve;
    });
    listSkills
      .mockResolvedValueOnce(skillPage(first, 'cursor-2'))
      .mockResolvedValueOnce(skillPage([skills[1]], 'cursor-3'))
      .mockReturnValueOnce(lastPage);
    const user = userEvent.setup();
    renderPage();

    await waitFor(() => expect(listSkills).toHaveBeenCalledTimes(3));
    expect(screen.getByText('正在读取技能…')).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
    finishLastPage(skillPage([skills[2]]));
    expect(await screen.findByRole('table')).toHaveAttribute('aria-rowcount', '102');
    expect(listSkills.mock.calls.map(([request]) => request?.cursor)).toEqual([
      undefined, 'cursor-2', 'cursor-3',
    ]);
    await user.type(screen.getByPlaceholderText('搜索技能'), 'Alpha');
    expect(rowTitles()).toEqual(['Alpha共同摘要']);
  });

  it('sorts skills in three states and combines status filters with search and later toggles', async () => {
    const user = userEvent.setup();
    renderPage();
    const title = await screen.findByRole('button', { name: /^技能名 column/ });
    const initial = ['闲聊纯对话', 'Bravo共同摘要', 'Alpha共同摘要'];
    expect(rowTitles()).toEqual(initial);
    expect(screen.queryByRole('button', { name: /^操作 column/ })).not.toBeInTheDocument();
    await expectSort(user, '技能名', [...initial].reverse(), initial, initial);
    await expectSort(user, '启用状态', [
      initial[1], initial[0], initial[2],
    ], [initial[0], initial[2], initial[1]], initial);

    await user.click(title);
    await selectFilters(user, '已开启', '已关闭');
    expect(rowTitles()).toEqual([initial[2], initial[1], initial[0]]);
    await user.click(screen.getByRole('button', { name: '启用状态：已关闭 ×' }));
    expect(rowTitles()).toEqual([initial[2], initial[0]]);
    const search = screen.getByPlaceholderText('搜索技能');
    await user.type(search, '共同摘要');
    expect(rowTitles()).toEqual([initial[2]]);
    await user.click(screen.getByRole('switch', { name: 'Alpha 已开启' }));
    await waitFor(() => expect(updateStates).toHaveBeenCalledWith({ 'skill-alpha': false }));
    expect(screen.getByText('暂无符合筛选的记录')).toBeInTheDocument();
    await user.clear(search);
    expect(rowTitles()).toEqual([initial[0]]);
    expect(screen.getByRole('button', { name: '启用状态：已开启 ×' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '清除筛选' }));
    expect(rowTitles()).toEqual([initial[2], initial[1], initial[0]]);
    expect(screen.getByRole('switch', { name: 'Alpha 已关闭' })).toBeInTheDocument();
  });

  it.each(['empty', 'denied', 'later page failure'])('keeps the %s skills message distinct from a filtered list', async (state) => {
    if (state === 'empty') {
      listSkills.mockResolvedValue(skillPage([]));
    } else if (state === 'later page failure') {
      listSkills.mockResolvedValueOnce(skillPage(skills.slice(0, 2), 'next')).mockRejectedValueOnce(new Error('503'));
    } else {
      listSkills.mockRejectedValueOnce(new Error('403'));
    }
    renderPage();
    expect(await screen.findByText(
      state === 'empty' ? '还没有技能。' : '技能目录暂时不可用，请稍后重试。',
    )).toBeInTheDocument();
    expect(screen.queryByRole('switch')).not.toBeInTheDocument();
    if (state === 'later page failure') {
      listSkills.mockResolvedValue(skillPage([skills[2]]));
      await userEvent.click(screen.getByRole('button', { name: '重试' }));
      expect(await screen.findByRole('table')).toHaveAttribute('aria-rowcount', '3');
      expect(listSkills.mock.calls.map(([request]) => request?.cursor)).toEqual([
        undefined, 'next', 'next',
      ]);
    }
  });

  it('sorts and filters both connectors, resets tab state and opens school files', async () => {
    const user = userEvent.setup();
    renderPage('/capability?tab=connectors');
    const first = '学校知识库学校各部门里已挂上的材料，对话里可点名引用';
    const second = 'MCP通用 MCP 工具桥，当前未接通';
    expect(rowTitles()).toEqual([first, second]);
    await expectSort(user, '连接器', [second, first], [first, second], [first, second]);
    await expectSort(user, '状态', [first, second], [second, first], [first, second]);
    const nameSort = screen.getByRole('button', { name: /^连接器 column/ });
    await user.click(nameSort);
    await selectFilters(user, '已接通', '未接');
    expect(rowTitles()).toEqual([second, first]);
    await user.click(screen.getByRole('button', { name: '状态：未接 ×' }));
    expect(rowTitles()).toEqual([first]);
    const search = screen.getByPlaceholderText('搜索连接器');
    await user.type(search, 'mcp');
    expect(screen.getByText('暂无符合筛选的记录')).toBeInTheDocument();
    await user.clear(search);
    await user.click(screen.getByRole('button', { name: '清除筛选' }));
    expect(rowTitles()).toEqual([second, first]);
    await selectFilters(user, '已接通');
    await user.type(search, 'mcp');
    await user.click(screen.getByRole('tab', { name: '技能' }));
    await screen.findByRole('switch', { name: '闲聊 已开启' });
    await user.type(screen.getByPlaceholderText('搜索技能'), 'Alpha');
    await user.click(screen.getByRole('tab', { name: '连接器' }));
    expect(screen.getByPlaceholderText('搜索连接器')).toHaveValue('');
    expect(rowTitles()).toEqual([first, second]);

    expect(within(screen.getByRole('row', { name: /MCP/ })).queryByRole('button')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '查看' }));
    expect(screen.getByText('/more/files#school')).toBeInTheDocument();
  });
});
