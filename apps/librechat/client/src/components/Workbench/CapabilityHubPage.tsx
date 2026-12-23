/**
 * 技能与连接器 — one page, two tabs. Skills toggle in place; no prompt injection.
 */
import { useCallback, useEffect, useState } from 'react';
import type { TableColumn } from '@librechat/client';
import { useQueryClient } from '@tanstack/react-query';
import { Permissions, PermissionTypes, QueryKeys, type TSkillSummary } from 'librechat-data-provider';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { PicoIcon } from '~/components/ui/pico-icons';
import { useSkillsInfiniteQuery } from '~/data-provider';
import { useAuthContext, useHasAccess, useSkillActiveState } from '~/hooks';
import SkillToggle from '~/components/Skills/buttons/SkillToggle';
import { cn } from '~/utils';
import { picoSkillDesc, picoSkillTitle } from '~/utils/picoFace';
import PicoListTable from './PicoListTable';
import WorkbenchShell from './WorkbenchShell';

type HubTab = 'skills' | 'connectors';

const TABS: { id: HubTab; label: string }[] = [
  { id: 'skills', label: '技能' },
  { id: 'connectors', label: '连接器' },
];

const CONNECTORS = [
  {
    id: 'school-kb',
    name: '学校知识库',
    desc: '学校各部门里已挂上的材料，对话里可点名引用',
    status: 'connected' as const,
  },
  {
    id: 'mcp',
    name: 'MCP',
    desc: '通用 MCP 工具桥，当前未接通',
    status: 'disconnected' as const,
  },
];

type SkillRow = { id: string; title: string; desc?: string; enabled: boolean; skill: TSkillSummary; toggle: () => void };
type Connector = (typeof CONNECTORS)[number];

const skillFilters = [
  { label: '启用状态', value: (row: SkillRow) => row.enabled ? '已开启' : '已关闭' },
];
const connectorFilters = [
  { label: '状态', value: (row: Connector) => row.status === 'connected' ? '已接通' : '未接' },
];

function renderName(title: string, desc?: string) {
  return (
    <>
      <span className="font-medium">{title}</span>
      {desc && <p className="truncate text-xs text-text-secondary" title={desc}>{desc}</p>}
    </>
  );
}

const skillColumns: TableColumn<SkillRow, unknown>[] = [
  {
    accessorKey: 'title', header: '技能名', sortingFn: 'text',
    meta: { isRowHeader: true, width: 65 },
    cell: ({ row: { original: { title, desc } } }) => renderName(title, desc),
  },
  { id: 'enabled', header: '启用状态', accessorFn: skillFilters[0].value, sortingFn: 'text', meta: { width: 20 } },
  {
    id: 'actions', header: '操作', enableSorting: false, meta: { width: 15 },
    cell: ({ row: { original: row } }) => (
      <SkillToggle enabled={row.enabled} onChange={row.toggle}
        ariaLabel={`${row.title} ${skillFilters[0].value(row)}`} />
    ),
  },
];

export default function CapabilityHubPage() {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const tab = params.get('tab') === 'connectors' ? 'connectors' : 'skills';
  const [q, setQ] = useState('');
  const { user, roles } = useAuthContext();
  const canUseSkills = useHasAccess({ permissionType: PermissionTypes.SKILLS, permission: Permissions.USE });
  const rolesLoaded = user?.role != null && roles?.[user.role] != null;

  useEffect(() => setQ(''), [tab]);

  const setTabNav = (id: HubTab) => {
    const next = new URLSearchParams(params);
    if (id === 'skills') {
      next.delete('tab');
    } else {
      next.set('tab', id);
    }
    setParams(next);
  };

  const search = q.trim().toLowerCase();
  const connectors = CONNECTORS.filter(({ name, desc }) =>
    name.toLowerCase().includes(search) || desc.toLowerCase().includes(search),
  );

  const connectorColumns: TableColumn<Connector, unknown>[] = [
    {
      accessorKey: 'name', header: '连接器', sortingFn: 'text',
      meta: { isRowHeader: true, width: 65 },
      cell: ({ row: { original: { name, desc } } }) => renderName(name, desc),
    },
    { id: 'status', header: '状态', accessorFn: connectorFilters[0].value, sortingFn: 'text', meta: { width: 20 } },
    {
      id: 'actions', header: '操作', enableSorting: false, meta: { width: 15 },
      cell: ({ row }) => row.original.id === 'school-kb' && (
        <button type="button" onClick={() => navigate('/more/files#school')}
          className="rounded-md px-2 py-1 text-text-secondary hover:bg-surface-secondary">
          查看
        </button>
      ),
    },
  ];

  return (
    <WorkbenchShell title="技能与连接器" subtitle="能力" backTo="/c/new">
      <div className="border-b border-[color:var(--pico-line)] bg-[color:var(--pico-surface)] px-4 dark:bg-surface-primary">
        <div className="flex gap-1" role="tablist" aria-label="技能与连接器">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={tab === t.id}
              onClick={() => setTabNav(t.id)}
              className={cn(
                'pico-type-aux pico-type-medium rounded-t-lg px-3.5 py-2.5',
                tab === t.id
                  ? 'border-b-2 border-[color:var(--pico-ink)] text-[color:var(--pico-ink)]'
                  : 'text-[color:var(--pico-ink-3)] hover:text-[color:var(--pico-ink)]',
              )}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      <div className="border-b border-[color:var(--pico-line)] bg-[color:var(--pico-surface)] px-4 py-2">
        <div className="flex items-center gap-2 rounded-lg bg-[color:var(--pico-surface-2)] px-2.5 py-1.5">
          <PicoIcon name="search" size="sm" className="text-[color:var(--pico-ink-3)]" />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder={tab === 'skills' ? '搜索技能' : '搜索连接器'}
            className="pico-type-aux w-full bg-transparent outline-none"
          />
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {canUseSkills && (
          <SkillCatalog key={`${user?.id}:${user?.role}`} visible={tab === 'skills'} search={search} />
        )}
        {tab === 'skills' && !canUseSkills && (
          <p role="status" className="pico-type-aux mx-auto max-w-2xl text-text-secondary">
            {rolesLoaded ? '当前角色无权限使用技能。' : '正在读取技能…'}
          </p>
        )}

        {tab === 'connectors' && (
          <div className="mx-auto max-w-2xl space-y-2">
            <PicoListTable data={connectors} columns={connectorColumns} filters={connectorFilters}
              emptyState="暂无符合筛选的记录" />
          </div>
        )}
      </div>
    </WorkbenchShell>
  );
}

function SkillCatalog({ visible, search }: { visible: boolean; search: string }) {
  const queryClient = useQueryClient();
  const { data, error, isError, isFetchedAfterMount, isFetching, hasNextPage, fetchNextPage, refetch } =
    useSkillsInfiniteQuery({ limit: 100 }, { refetchOnMount: 'always' });
  const { isActive, toggle, isLoading: statesLoading, isError: statesError } = useSkillActiveState();
  const [pageError, setPageError] = useState<unknown>();
  const loadNextPage = useCallback(() => {
    void fetchNextPage().then((result) => setPageError(result.error));
  }, [fetchNextPage]);

  useEffect(() => {
    if (hasNextPage && !isFetching && !isError && isFetchedAfterMount) {
      loadNextPage();
    }
  }, [data, hasNextPage, isFetching, isError, isFetchedAfterMount, loadNextPage]);

  if (!visible) {
    return null;
  }
  const retryCatalog = error === pageError ? loadNextPage : refetch;
  const retry = isError ? retryCatalog : () =>
    queryClient.refetchQueries({ queryKey: [QueryKeys.skillStates], exact: true });
  const skillCatalog = data?.pages.flatMap((page) =>
    page.skills.map((skill): SkillRow => ({
      id: skill._id, title: picoSkillTitle(skill), desc: picoSkillDesc(skill),
      enabled: isActive(skill), skill, toggle: () => toggle(skill),
    })),
  ) ?? [];
  const skills = skillCatalog.filter(({ skill, title, desc }) =>
    [skill.name, skill.displayTitle, skill.description, title, desc].some(
      (text) => text?.toLowerCase().includes(search),
    ),
  );
  return (
    <div className="mx-auto max-w-2xl space-y-2">
      {isError || statesError ? (
        <div role="alert" className="pico-type-aux rounded-lg border border-amber-200 bg-amber-50 p-4 text-amber-900">
          {isError ? '技能目录暂时不可用，请稍后重试。' : '技能启用状态暂时不可用，请稍后重试。'}
          <button type="button" className="ml-2 underline" disabled={isFetching} onClick={() => void retry()}>
            重试
          </button>
        </div>
      ) : !isFetchedAfterMount || isFetching || hasNextPage || statesLoading ? (
        <p role="status" className="pico-type-aux rounded-lg border border-[color:var(--pico-line)] bg-[color:var(--pico-surface)] p-4 text-[color:var(--pico-ink-2)]">
          正在读取技能…
        </p>
      ) : (
        <PicoListTable data={skills} columns={skillColumns} filters={skillFilters}
          emptyState={skillCatalog.length ? '暂无符合筛选的记录' : '还没有技能。'} />
      )}
    </div>
  );
}
