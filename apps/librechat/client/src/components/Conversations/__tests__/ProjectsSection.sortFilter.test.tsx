import React from 'react';
import { fireEvent, render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { RecoilRoot } from 'recoil';
import type { TChatProject, TConversation } from 'librechat-data-provider';
import ProjectsSection from '../ProjectsSection';

const mockNavigate = jest.fn();
let mockProjectsPages: Array<{ projects: TChatProject[]; nextCursor: string | null }> = [];
let mockConvosByProject: Record<string, Array<{ conversations: TConversation[]; nextCursor: string | null }>> = {};
let mockActiveJobIds: string[] = [];

jest.mock('react-router-dom', () => ({
  useNavigate: () => mockNavigate,
  useLocation: () => ({ pathname: '/c/new' }),
}));

jest.mock('@ariakit/react', () => ({
  MenuButton: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button type="button" {...props}>
      {children}
    </button>
  ),
}));

jest.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: jest.fn() }),
}));

jest.mock('~/store', () => {
  const { atomFamily } = jest.requireActual('recoil');
  return {
    __esModule: true,
    default: {
      conversationByIndex: atomFamily({ key: 'test-projects-section-convo', default: null }),
    },
  };
});

jest.mock('@librechat/client', () => {
  const R = require('react');
  return {
    Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => <button {...props}>{children}</button>,
    Input: R.forwardRef((props: React.InputHTMLAttributes<HTMLInputElement>, ref: React.Ref<HTMLInputElement>) => <input ref={ref} {...props} />),
    Spinner: () => <div data-testid="spinner" />,
    OGDialog: ({ open, children }: { open: boolean; children: React.ReactNode }) => (open ? <div>{children}</div> : null),
    OGDialogClose: ({ children }: { children: React.ReactNode }) => <>{children}</>,
    OGDialogTitle: ({ children }: { children: React.ReactNode }) => <h2>{children}</h2>,
    OGDialogHeader: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
    OGDialogContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
    TooltipAnchor: ({ render: node }: { render: React.ReactNode }) => node,
    DropdownPopup: ({ trigger }: { trigger: React.ReactNode }) => <>{trigger}</>,
    NewChatIcon: () => <span />,
    useToastContext: () => ({ showToast: jest.fn() }),
  };
});

jest.mock('~/components/Projects/ProjectCreateDialog', () => () => null);

jest.mock('../Convo', () => ({
  __esModule: true,
  default: ({ conversation, isGenerating }: { conversation: TConversation; isGenerating: boolean }) => (
    <div data-testid="inline-convo" data-id={conversation.conversationId} data-running={isGenerating ? '1' : '0'}>
      {conversation.title}
    </div>
  ),
}));

jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) =>
    (({
      com_ui_new_project: '新建项目',
      com_ui_all_projects: '全部项目',
      com_ui_show_all: '查看全部',
      com_ui_no_project_chats: '暂无项目会话',
      com_ui_open_project: '打开项目',
      com_ui_rename: '重命名',
      com_ui_delete: '删除',
      com_ui_more_options: '更多选项',
      com_ui_new_chat_in_project: '在项目中新建对话',
    }) as Record<string, string>)[key] || key,
  useLocalStorage: <T,>(_key: string, initial: T) => require('react').useState(initial) as [T, React.Dispatch<React.SetStateAction<T>>],
  useNewConvo: () => ({ newConversation: jest.fn() }),
}));

jest.mock('~/data-provider', () => ({
  useProjectsInfiniteQuery: () => ({ data: { pages: mockProjectsPages }, isLoading: false }),
  useConversationsInfiniteQuery: ({ projectId }: { projectId?: string }) => ({
    data: { pages: (projectId && mockConvosByProject[projectId]) || [{ conversations: [], nextCursor: null }] },
    isLoading: false,
  }),
  useActiveJobs: () => ({ data: { activeJobIds: mockActiveJobIds } }),
  useUpdateProjectMutation: () => ({ mutate: jest.fn(), isLoading: false }),
  useDeleteProjectMutation: () => ({ mutate: jest.fn(), isLoading: false }),
}));

const mkProject = (id: string, name: string, updatedAt: string, lastConversationAt?: string | null): TChatProject => ({
  _id: id,
  name,
  conversationCount: 0,
  createdAt: updatedAt,
  updatedAt,
  lastConversationAt,
});

const mkConvo = (id: string, title: string, updatedAt?: string): TConversation =>
  ({ conversationId: id, title, updatedAt: updatedAt ?? '' }) as TConversation;

const renderSection = () =>
  render(
    <RecoilRoot>
      <ProjectsSection toggleNav={jest.fn()} isAuthenticated={true} />
    </RecoilRoot>,
  );

describe('ProjectsSection sort & filter (#1499)', () => {
  beforeEach(() => {
    mockProjectsPages = [];
    mockConvosByProject = {};
    mockActiveJobIds = [];
  });

  it('shows empty CTA without PicoListBar when there are no projects', () => {
    mockProjectsPages = [{ projects: [], nextCursor: null }];
    renderSection();
    fireEvent.click(screen.getByRole('button', { name: '项目夹' }));
    expect(screen.getAllByRole('button', { name: '新建项目' }).length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByRole('textbox', { name: '搜索项目' })).not.toBeInTheDocument();
  });

  it('sorts projects by name/updatedAt (empty time last), searches, and clears filter keeping sort', () => {
    mockProjectsPages = [
      {
        projects: [
          mkProject('p-z', '英语组', '2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z'),
          mkProject('p-none', '数学组', '', null),
          mkProject('p-a', '语文组', '2026-11-20T00:00:00Z', '2026-11-20T00:00:00Z'),
        ],
        nextCursor: 'next-1',
      },
    ];
    renderSection();

    const names = () =>
      screen
        .getAllByRole('listitem')
        .map((li) => li.textContent?.trim() || '')
        .filter((t) => ['英语组', '数学组', '语文组'].includes(t));

    // Sort by updatedAt asc -> empty time stays last
    fireEvent.click(screen.getByRole('button', { name: /更新时间排序/ }));
    expect(names()).toEqual(['英语组', '语文组', '数学组']);
    // desc -> empty time still last
    fireEvent.click(screen.getByRole('button', { name: /更新时间排序/ }));
    expect(names()).toEqual(['语文组', '英语组', '数学组']);

    // Search -> filter empty keeps "全部项目" link, clearing filter preserves desc sort
    const search = screen.getByRole('textbox', { name: '搜索项目' });
    fireEvent.change(search, { target: { value: '不存在项目' } });
    expect(screen.getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    expect(screen.getAllByRole('button', { name: '全部项目' })).toHaveLength(2);

    fireEvent.click(screen.getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(names()).toEqual(['语文组', '英语组', '数学组']);
  });

  it('sorts/filters inline project chats across all loaded rows and preserves empty state', () => {
    mockProjectsPages = [
      {
        projects: [
          mkProject('p1', '校务项目', '2026-11-20T00:00:00Z', '2026-11-20T00:00:00Z'),
          mkProject('p-empty', '空项目', '2026-11-19T00:00:00Z', '2026-11-19T00:00:00Z'),
        ],
        nextCursor: null,
      },
    ];
    const convos = Array.from({ length: 9 }, (_, i) =>
      mkConvo(
        `c-${i + 1}`,
        i === 8 ? '第9条排课汇总' : `常规任务 ${i + 1}`,
        i === 0 ? '' : `2026-11-${String(10 + i).padStart(2, '0')}T08:00:00Z`,
      ),
    );
    mockConvosByProject = {
      p1: [{ conversations: convos, nextCursor: null }],
      'p-empty': [{ conversations: [], nextCursor: null }],
    };
    mockActiveJobIds = ['c-9'];

    renderSection();
    // Expand empty project -> no bar
    fireEvent.click(screen.getByRole('button', { name: '空项目' }));
    expect(screen.getByText('暂无项目会话')).toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: '搜索项目会话' })).not.toBeInTheDocument();

    // Expand p1 -> default shows first 8 rows + show all
    fireEvent.click(screen.getByRole('button', { name: '校务项目' }));
    const box = screen.getByTestId('project-chats-p1');
    expect(within(box).getAllByTestId('inline-convo')).toHaveLength(8);
    expect(within(box).getByRole('button', { name: '查看全部' })).toBeInTheDocument();

    // Search hits the 9th loaded conversation
    fireEvent.change(within(box).getByRole('textbox', { name: '搜索项目会话' }), {
      target: { value: '第9条排课' },
    });
    expect(within(box).getAllByTestId('inline-convo').map((n) => n.textContent)).toEqual(['第9条排课汇总']);

    // Clear search and filter by status = 进行中
    fireEvent.click(within(box).getByRole('button', { name: '清除筛选' }));
    fireEvent.click(within(box).getByRole('button', { name: '筛选' }));
    fireEvent.click(screen.getByLabelText('进行中'));
    expect(within(box).getAllByTestId('inline-convo').map((n) => n.textContent)).toEqual(['第9条排课汇总']);

    // Combine with unmatched search -> filter empty, clear keeps sort
    fireEvent.click(within(box).getByRole('button', { name: /更新时间排序/ }));
    fireEvent.change(within(box).getByRole('textbox', { name: '搜索项目会话' }), {
      target: { value: '无此记录' },
    });
    expect(within(box).getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    fireEvent.click(within(box).getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    const orderedIds = within(box).getAllByTestId('inline-convo').map((n) => n.getAttribute('data-id'));
    expect(orderedIds).toHaveLength(9);
    expect(orderedIds.at(-1)).toBe('c-1'); // missing updatedAt stays last
  });
});
