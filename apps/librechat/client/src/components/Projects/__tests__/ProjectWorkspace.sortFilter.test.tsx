import React from 'react';
import fs from 'node:fs';
import path from 'node:path';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { RecoilRoot } from 'recoil';
import type { TChatProject, TConversation } from 'librechat-data-provider';
import ProjectWorkspace from '../ProjectWorkspace';
import ProjectChatList from '../ProjectChatList';

const mockNavigate = jest.fn();
const mockFetchNextPage = jest.fn();
let mockRouteProjectId = 'proj-1';
let mockProjectsById: Record<string, TChatProject> = {};
let mockConvosByProject: Record<string, { conversations: TConversation[]; nextCursor: string | null }> = {};
let mockTasks: Array<{ id: string; title: string; conversation_id?: string; workspace_id?: string; created_at?: string | null; latest_run?: { id: string; status: string } | null }> = [];
let mockDetailFails = false;
let mockListFails = false;
const mockShowToast = jest.fn();
// Like react-query, the same page keeps the same data object across renders.
const mockEmptyPage = { conversations: [] as TConversation[], nextCursor: null };
const mockPagesData = new WeakMap<object, { pages: object[] }>();
const mockQueryData = (page: object) => {
  if (!mockPagesData.has(page)) {
    mockPagesData.set(page, { pages: [page] });
  }
  return mockPagesData.get(page);
};
const mockNewConversation = jest.fn();
let mockTaskArtifacts: Record<string, Array<{ id: string; kind: string; title: string; inline?: string; run_id?: string; created_at?: string | null }>> = {};

jest.mock('react-router-dom', () => ({ useNavigate: () => mockNavigate, useParams: () => ({ projectId: mockRouteProjectId }) }));
jest.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: jest.fn(), removeQueries: jest.fn(), setQueryData: jest.fn() }),
}));
jest.mock('~/store', () => {
  const { atomFamily } = jest.requireActual('recoil');
  return { __esModule: true, default: { conversationByIndex: atomFamily({ key: 'test-pw-convo', default: null }) } };
});
jest.mock('@librechat/client', () => ({
  Spinner: () => <div data-testid="spinner" />,
  useToastContext: () => ({ showToast: mockShowToast }),
}));
jest.mock('react-virtualized', () => {
  const actual = jest.requireActual('react-virtualized');
  return {
    ...actual,
    AutoSizer: ({ children }: { children: (s: { width: number; height: number }) => React.ReactNode }) => <div>{children({ width: 640, height: 480 })}</div>,
    CellMeasurer: ({ children }: { children: (o: { registerChild: () => void }) => React.ReactNode }) => children({ registerChild: () => {} }),
    List: ({ rowRenderer, rowCount, onRowsRendered }: { rowRenderer: (o: { index: number; key: string; style: object; parent: object }) => React.ReactNode; rowCount: number; onRowsRendered?: (o: { stopIndex: number }) => void }) => {
      onRowsRendered?.({ stopIndex: Math.max(0, rowCount - 1) });
      return (
        <div data-testid="project-chat-virtual-list" data-row-count={rowCount}>
          {Array.from({ length: rowCount }, (_, i) => rowRenderer({ index: i, key: `r-${i}`, style: {}, parent: {} }))}
        </div>
      );
    },
  };
});
jest.mock('~/components/Conversations/ConversationEndpointIcon', () => () => <span />);
jest.mock('~/components/Conversations/Conversations', () => ({
  DateLabel: ({ groupName }: { groupName: string }) => <div data-testid="date-label">{groupName}</div>,
}));
jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
  useNewConvo: () => ({ newConversation: mockNewConversation }),
  useNavigateToConvo: () => ({ navigateToConvo: jest.fn() }),
}));
jest.mock('~/data-provider', () => ({
  useProjectQuery: (id: string) => ({ data: mockProjectsById[id], isLoading: false }),
  useConversationsInfiniteQuery: ({ projectId }: { projectId?: string }) => ({
    data: mockQueryData((projectId && mockConvosByProject[projectId]) || mockEmptyPage),
    fetchNextPage: mockFetchNextPage,
    isFetchingNextPage: false,
    isLoading: false,
  }),
  useActiveJobs: () => ({ data: { activeJobIds: [] } }),
}));
jest.mock('~/data-provider/pico/api', () => ({
  listPicoTasks: jest.fn(() =>
    mockListFails ? Promise.reject(new Error('502 Bad Gateway')) : Promise.resolve({ tasks: mockTasks }),
  ),
  getPicoTask: jest.fn((id: string) =>
    mockDetailFails && id === 't3'
      ? Promise.reject(new Error('502 Bad Gateway'))
      : Promise.resolve({ artifacts: mockTaskArtifacts[id] ?? [] }),
  ),
  labelForLatestRun: (run?: { status: string } | null) =>
    run?.status === 'succeeded' ? '已完成' : run?.status === 'failed' ? '失败' : run?.status === 'running' ? '仍在处理…' : null,
}));

const mkProject = (id: string, name: string): TChatProject => ({
  _id: id,
  name,
  conversationCount: 0,
  createdAt: '2026-11-01T00:00:00Z',
  updatedAt: '2026-11-20T00:00:00Z',
});
const mkConvo = (id: string, title: string, updatedAt?: string): TConversation =>
  ({ conversationId: id, title, updatedAt: updatedAt ?? '' }) as TConversation;
const renderWorkspace = () => render(<RecoilRoot><ProjectWorkspace /></RecoilRoot>);

describe('ProjectWorkspace & ProjectChatList sort/filter (#1499)', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    mockFetchNextPage.mockReset();
    mockShowToast.mockReset();
    mockNewConversation.mockReset();
    mockDetailFails = false;
    mockListFails = false;
    mockRouteProjectId = 'proj-1';
    mockProjectsById = { 'proj-1': mkProject('proj-1', '高一排课项目'), 'proj-2': mkProject('proj-2', '教研评估项目') };
    mockConvosByProject = {
      'proj-1': {
        conversations: [
          mkConvo('c1', '丙班课表核对', '2026-11-20T08:00:00Z'),
          mkConvo('c2', '甲班课时统计', ''),
          mkConvo('c3', '乙班场地冲突', '2026-11-18T08:00:00Z'),
        ],
        nextCursor: 'cursor-2',
      },
      'proj-2': { conversations: [mkConvo('c9', '评课方案', '2026-11-21T08:00:00Z')], nextCursor: null },
    };
    mockTasks = [
      { id: 't1', title: '丙班课表核对', conversation_id: 'c1', workspace_id: 'proj-1', created_at: '2026-11-20T09:00:00Z', latest_run: { id: 'r1', status: 'succeeded' } },
      { id: 't1-old', title: '丙班课表核对', conversation_id: 'c1', workspace_id: 'proj-1', created_at: '2026-11-17T09:00:00Z', latest_run: { id: 'r0', status: 'failed' } },
      { id: 't3', title: '乙班场地冲突', conversation_id: 'c3', workspace_id: 'proj-1', created_at: '2026-11-18T09:00:00Z', latest_run: { id: 'r3', status: 'failed' } },
    ];
    mockTaskArtifacts = {
      t1: [
        { id: 'a1', kind: 'doc', title: '总表.xlsx', inline: 'x', run_id: 'r1', created_at: '2026-11-20T10:00:00Z' },
        { id: 'a2', kind: 'file', title: '封面.png', inline: 'p', run_id: 'r1', created_at: '2026-11-19T10:00:00Z' },
      ],
      t3: [{ id: 'a3', kind: 'txt', title: '冲突说明.md', inline: 'm', run_id: 'r3', created_at: '2026-11-18T10:00:00Z' }],
    };
  });

  it('guards plan board with ui-allow: 顺序例外 comment in source', () => {
    const wrapper = fs.readFileSync(path.resolve(__dirname, '../ProjectWorkspace.tsx'), 'utf8');
    expect(wrapper).toMatch(/export\s*\{\s*default\s*\}\s*from\s*'\.\/PicoProjectWorkspace'/);
    const src = fs.readFileSync(path.resolve(__dirname, '../PicoProjectWorkspace.tsx'), 'utf8');
    expect(src).toMatch(/ui-allow:\s*顺序例外\s+agent-policy#365/);
  });

  it('ProjectChatList preserves caller order when preserveOrder is true and keeps pinned convos', () => {
    const loadMore = jest.fn();
    const convos = [
      { ...mkConvo('b', '甲任务', '2026-11-10T08:00:00Z'), pinned: true } as TConversation,
      mkConvo('a', '乙任务', '2026-11-20T08:00:00Z'),
    ];
    const base = { conversations: convos, isLoading: false, isFetchingNextPage: false, hasNextPage: false, sortBy: 'updatedAt' as const, emptyLabel: '暂无', loadMore };
    const { rerender } = render(<ProjectChatList {...base} />);
    expect(screen.getAllByTestId('date-label').length).toBeGreaterThan(0);
    expect(screen.getByText('甲任务')).toBeInTheDocument();

    rerender(<ProjectChatList {...base} preserveOrder={true} />);
    expect(screen.queryByTestId('date-label')).not.toBeInTheDocument();
    expect(within(screen.getByTestId('project-chat-virtual-list')).getAllByRole('button').map((b) => b.textContent)).toEqual([
      expect.stringContaining('甲任务'),
      expect.stringContaining('乙任务'),
    ]);

    rerender(<ProjectChatList {...base} conversations={[]} hasNextPage={true} />);
    expect(loadMore).not.toHaveBeenCalled();
  });

  it('supports dynamic tab recent tasks, notes (keep filter after publish), and feed sort/filter', async () => {
    renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));

    const recentSec = screen.getByTestId('workspace-recent-tasks');
    fireEvent.click(within(recentSec).getByRole('button', { name: /更新时间排序/ }));
    expect(within(recentSec).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      expect.stringContaining('乙班场地冲突'),
      expect.stringContaining('丙班课表核对'),
      expect.stringContaining('甲班课时统计'),
    ]);
    fireEvent.change(within(recentSec).getByRole('textbox', { name: '搜索最近任务' }), { target: { value: '不存在' } });
    expect(within(recentSec).getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    fireEvent.click(within(recentSec).getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(within(recentSec).getAllByRole('listitem')).toHaveLength(3);

    expect(screen.queryByRole('textbox', { name: '搜索项目留言' })).not.toBeInTheDocument();
    const textarea = screen.getByPlaceholderText('发布与项目相关的留言');
    fireEvent.change(textarea, { target: { value: '较长的第一条项目留言内容' } });
    fireEvent.click(screen.getByRole('button', { name: '发布' }));
    fireEvent.change(textarea, { target: { value: '短评' } });
    fireEvent.click(screen.getByRole('button', { name: '发布' }));

    const notesSec = screen.getByTestId('workspace-notes');
    fireEvent.click(within(notesSec).getByRole('button', { name: /长度排序/ }));
    fireEvent.change(textarea, { target: { value: '中等长度留言' } });
    fireEvent.click(screen.getByRole('button', { name: '发布' }));
    expect(within(notesSec).getAllByTestId('workspace-note-item').map((n) => n.textContent)).toEqual([
      expect.stringContaining('短评'),
      expect.stringContaining('中等长度留言'),
      expect.stringContaining('较长的第一条项目留言内容'),
    ]);

    const feedSec = screen.getByTestId('workspace-feed');
    fireEvent.click(within(feedSec).getByRole('button', { name: '筛选' }));
    fireEvent.click(screen.getByLabelText('失败'));
    expect(within(feedSec).getAllByTestId('workspace-feed-item')).toHaveLength(1);
    expect(within(feedSec).getByTestId('workspace-feed-item')).toHaveTextContent('乙班场地冲突');
  });

  it('supports plan board in-column sort/filter, distinguishes empty vs filtered-empty, keeps filter after move', async () => {
    renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole('button', { name: '计划' }));

    const pausedCol = screen.getByTestId('plan-col-paused');
    expect(within(pausedCol).getByText(/点击 \+ 新建任务/)).toBeInTheDocument();

    fireEvent.change(screen.getByRole('textbox', { name: '搜索计划任务' }), { target: { value: '丙班' } });
    expect(within(screen.getByTestId('plan-col-doing')).getByText('丙班课表核对')).toBeInTheDocument();
    expect(within(screen.getByTestId('plan-col-todo')).getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    expect(within(pausedCol).getByText(/点击 \+ 新建任务/)).toBeInTheDocument();

    fireEvent.click(within(screen.getByTestId('plan-col-doing')).getByRole('button', { name: '已暂停' }));
    expect(within(screen.getByTestId('plan-col-paused')).getByText('丙班课表核对')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: '搜索计划任务' })).toHaveValue('丙班');
  });

  it('supports tasks tab real PicoListBar, preserveOrder sort, filter-empty with loadMore, and resets on project switch', async () => {
    const { rerender } = renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole('button', { name: /^任务\s*\d+$/ }));

    expect(screen.queryByText('全部任务')).not.toBeInTheDocument();
    expect(screen.queryByText('全部来源')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /标题排序/ }));
    expect(screen.queryByTestId('date-label')).not.toBeInTheDocument();

    mockFetchNextPage.mockClear();
    fireEvent.change(screen.getByRole('textbox', { name: '搜索任务标题' }), { target: { value: '查无此任务' } });
    expect(screen.getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    expect(mockFetchNextPage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '加载更多以筛选其余任务' }));
    expect(mockFetchNextPage).toHaveBeenCalledTimes(1);

    mockRouteProjectId = 'proj-2';
    rerender(<RecoilRoot><ProjectWorkspace /></RecoilRoot>);
    await waitFor(() => expect(screen.getByText('教研评估项目')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: /^任务\s*\d+$/ }));
    expect(screen.getByRole('textbox', { name: '搜索任务标题' })).toHaveValue('');
    expect(screen.getByText('评课方案')).toBeInTheDocument();
  });

  it('supports assets tab unified folder+artifact sort/filter in Chinese and preserves state after folder create/delete', async () => {
    const { unmount } = renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole('button', { name: '资产' }));

    await waitFor(() => expect(screen.getByText('总表.xlsx')).toBeInTheDocument());
    expect(screen.queryByText(/^doc$/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '新建文件夹' }));
    fireEvent.change(screen.getByPlaceholderText('文件夹名称'), { target: { value: '教务归档' } });
    fireEvent.click(screen.getByRole('button', { name: '创建' }));
    expect(screen.getByText('教务归档')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '筛选' }));
    fireEvent.click(screen.getByLabelText('图片'));
    expect(screen.getByText('封面.png')).toBeInTheDocument();
    expect(screen.queryByText('教务归档')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '清除筛选' }));
    fireEvent.click(screen.getByRole('button', { name: /更新时间排序/ }));
    expect(screen.getAllByTestId('workspace-asset-row').at(-1)?.textContent).toContain('教务归档');

    fireEvent.click(screen.getByRole('button', { name: '删除文件夹 教务归档' }));
    expect(screen.queryByText('教务归档')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /更新时间排序（升序）/ })).toBeInTheDocument();

    unmount();
    mockTasks = [];
    mockTaskArtifacts = {};
    mockConvosByProject = { 'proj-2': { conversations: [], nextCursor: null } };
    mockRouteProjectId = 'proj-2';
    renderWorkspace();
    await waitFor(() => expect(screen.getByText('教研评估项目')).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: '资产' }));
    expect(screen.getByText('空目录')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: '搜索项目资产' })).not.toBeInTheDocument();
  });

  it('keeps the artifacts it could read, says how many tasks failed, and retry recovers (#1799)', async () => {
    mockDetailFails = true;
    renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole('button', { name: '资产' }));
    await waitFor(() =>
      expect(
        screen.getByText('有 1 个任务的产物没读出来，可点「从任务收集产物」重试'),
      ).toBeInTheDocument(),
    );
    expect(screen.getByText('总表.xlsx')).toBeInTheDocument();
    expect(screen.queryByText('冲突说明.md')).not.toBeInTheDocument();

    // The read reruns once the project's conversations load; retry after it settles.
    const retry = await screen.findByRole('button', { name: '从任务收集产物' });
    mockDetailFails = false;
    fireEvent.click(retry);
    await waitFor(() => expect(screen.getByText('已从 3 个项目任务刷新 3 个产物')).toBeInTheDocument());
    expect(screen.getByText('总表.xlsx')).toBeInTheDocument();
    expect(screen.getByText('冲突说明.md')).toBeInTheDocument();
  });

  it('says reading the task list failed and shows no artifacts (#1799)', async () => {
    mockListFails = true;
    renderWorkspace();
    fireEvent.click(screen.getByRole('button', { name: '资产' }));
    await waitFor(() =>
      expect(screen.getByText('产物读取失败，可点「从任务收集产物」重试')).toBeInTheDocument(),
    );
    expect(screen.queryByText('总表.xlsx')).not.toBeInTheDocument();
  });

  it('keeps plan, instruction, folders, notes and new plan cards unchanged and says so when browser storage rejects writes (#1799)', async () => {
    renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));
    const instruction = screen.getByPlaceholderText('例如：回答使用中文，优先生成表格…');
    fireEvent.change(instruction, { target: { value: '一律用人教版' } });
    fireEvent.click(screen.getByRole('button', { name: '保存指令' }));
    expect(localStorage.getItem('pico:projectInstruction:proj-1')).toBe('一律用人教版');
    expect(mockShowToast).not.toHaveBeenCalled();

    const setItem = jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('quota', 'QuotaExceededError');
    });
    try {
      const textarea = screen.getByPlaceholderText('发布与项目相关的留言');
      fireEvent.change(textarea, { target: { value: '周五前交教案' } });
      fireEvent.click(screen.getByRole('button', { name: '发布' }));
      expect(textarea).toHaveValue('周五前交教案');
      expect(screen.queryAllByTestId('workspace-note-item')).toHaveLength(0);

      fireEvent.change(instruction, { target: { value: '一律用北师大版' } });
      fireEvent.click(screen.getByRole('button', { name: '保存指令' }));

      fireEvent.click(screen.getByRole('button', { name: '计划' }));
      fireEvent.change(screen.getByRole('textbox', { name: '搜索计划任务' }), { target: { value: '丙班' } });
      fireEvent.click(within(screen.getByTestId('plan-col-doing')).getByRole('button', { name: '已暂停' }));
      expect(within(screen.getByTestId('plan-col-doing')).getByText('丙班课表核对')).toBeInTheDocument();

      fireEvent.click(within(screen.getByTestId('plan-col-todo')).getByRole('button', { name: '添加' }));
      expect(sessionStorage.getItem('pico:planColAfterCreate:proj-1')).toBeNull();
      expect(mockNewConversation).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: '资产' }));
      fireEvent.click(screen.getByRole('button', { name: '新建文件夹' }));
      fireEvent.change(screen.getByPlaceholderText('文件夹名称'), { target: { value: '教务归档' } });
      fireEvent.click(screen.getByRole('button', { name: '创建' }));
      expect(screen.getByPlaceholderText('文件夹名称')).toHaveValue('教务归档');
      expect(screen.queryByText('教务归档')).not.toBeInTheDocument();

      expect(mockShowToast).toHaveBeenCalledTimes(5);
      expect(mockShowToast).toHaveBeenCalledWith({
        message: '没存上：浏览器存储写不进（可能已满或被禁用）',
        status: 'error',
      });
    } finally {
      setItem.mockRestore();
    }
    expect(localStorage.getItem('pico:projectInstruction:proj-1')).toBe('一律用人教版');

    // Storage writable again: adding to a plan column remembers the column and opens the new chat.
    fireEvent.click(screen.getByRole('button', { name: '计划' }));
    fireEvent.click(within(screen.getByTestId('plan-col-todo')).getByRole('button', { name: '添加' }));
    expect(JSON.parse(sessionStorage.getItem('pico:planColAfterCreate:proj-1') ?? '{}').col).toBe('todo');
    expect(sessionStorage.getItem('pico:activeProjectId')).toBe('proj-1');
    expect(mockNewConversation).toHaveBeenCalledTimes(1);
  });

  it('says so instead of throwing when the browser blocks site storage altogether (#1799)', async () => {
    renderWorkspace();
    await waitFor(() => expect(screen.getAllByText('已完成').length).toBeGreaterThan(0));
    // Blocked site data: reading window.localStorage / sessionStorage itself throws.
    const block = () => {
      const denied = () => {
        throw new DOMException('denied', 'SecurityError');
      };
      const spies = [
        jest.spyOn(window, 'localStorage', 'get').mockImplementation(denied),
        jest.spyOn(window, 'sessionStorage', 'get').mockImplementation(denied),
      ];
      return () => spies.forEach((spy) => spy.mockRestore());
    };

    let unblock = block();
    try {
      fireEvent.change(screen.getByPlaceholderText('例如：回答使用中文，优先生成表格…'), {
        target: { value: '一律用人教版' },
      });
      fireEvent.click(screen.getByRole('button', { name: '保存指令' }));
    } finally {
      unblock();
    }
    expect(localStorage.getItem('pico:projectInstruction:proj-1')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '计划' }));
    unblock = block();
    try {
      fireEvent.click(within(screen.getByTestId('plan-col-todo')).getByRole('button', { name: '添加' }));
    } finally {
      unblock();
    }
    expect(mockNewConversation).not.toHaveBeenCalled();
    expect(mockShowToast).toHaveBeenCalledTimes(2);
    expect(mockShowToast).toHaveBeenCalledWith({
      message: '没存上：浏览器存储写不进（可能已满或被禁用）',
      status: 'error',
    });
  });
});
