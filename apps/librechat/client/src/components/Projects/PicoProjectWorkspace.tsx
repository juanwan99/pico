/**
 * Project workspace — 动态 / 计划 / 任务 / 资产 + 右侧配置轨
 * Clean-room IA; wires project chats into dynamic feed + plan board.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRecoilValue } from 'recoil';
import { useQueryClient } from '@tanstack/react-query';
import {
  ArrowLeft,
  Folder,
  Plus,
  Upload,
  FolderPlus,
  MessageSquare,
  CheckCircle2,
  Trash2,
  AlertCircle,
} from 'lucide-react';
import { useNavigate, useParams } from 'react-router-dom';
import { QueryKeys } from 'librechat-data-provider';
import type { ConversationListResponse, TConversation } from 'librechat-data-provider';
import { Spinner, useToastContext } from '@librechat/client';
import { useConversationsInfiniteQuery, useProjectQuery } from '~/data-provider';
import { getPicoTask, listPicoTasks, type PicoArtifact } from '~/data-provider/pico/api';
import { buildConversationStatusMap } from '~/hooks/Pico/usePicoConversationStatusMap';
import PicoListBar, {
  PicoFilterEmpty,
  usePicoListControls,
  type PicoListFilter,
  type PicoListSort,
} from '~/components/Workbench/PicoListBar';
import { useLocalize, useNewConvo } from '~/hooks';
import { cn, clearMessagesCache } from '~/utils';
import ProjectChatList from './ProjectChatList';
import store from '~/store';

type TabId = 'dynamic' | 'plan' | 'tasks' | 'assets';
type PlanCol = 'todo' | 'doing' | 'paused';
type DynamicFilter = 'related' | 'members';
type ProjectBindings = {
  connector?: string;
  expert?: string;
  skill?: string;
};
type ProjectArtifact = PicoArtifact & {
  taskTitle: string;
  createdAt?: string | null;
};
type ProjectNote = { id: string; text: string; at: number };
type AssetRow =
  | {
      rowKind: 'folder';
      key: string;
      name: string;
      typeLabel: '文件夹';
      updatedAt: number | null;
      source: '本地文件夹';
      folderName: string;
    }
  | {
      rowKind: 'artifact';
      key: string;
      name: string;
      typeLabel: string;
      updatedAt: number | null;
      source: string;
      artifact: ProjectArtifact;
    };

const TABS: { id: TabId; label: string }[] = [
  { id: 'dynamic', label: '动态' },
  { id: 'plan', label: '计划' },
  { id: 'tasks', label: '任务' },
  { id: 'assets', label: '资产' },
];

const RAIL = [
  { id: 'instruction', label: '指令', hint: '项目级系统提示与约束' },
  { id: 'connector', label: '连接器', hint: '绑定 MCP / 外部连接' },
  { id: 'expert', label: '专家', hint: '默认可召唤的专家' },
  { id: 'skill', label: '技能', hint: '项目可用技能集' },
  { id: 'automation', label: '自动化', hint: '项目级定时任务' },
] as const;

const PLAN_COLUMNS: { id: PlanCol; label: string }[] = [
  { id: 'todo', label: '待开始' },
  { id: 'doing', label: '进行中' },
  { id: 'paused', label: '已暂停' },
];

function titleOf(c: TConversation) {
  const t = (c.title || '').trim();
  if (!t || t === 'New Chat' || t === '新对话') {
    return '未命名任务';
  }
  return t;
}

function timeLabel(iso?: string | number | Date | null) {
  if (!iso) {
    return '';
  }
  const d = iso instanceof Date ? iso : new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return '';
  }
  const diff = Date.now() - d.getTime();
  if (diff < 60_000) {
    return '刚刚';
  }
  if (diff < 3600_000) {
    return `${Math.floor(diff / 60_000)} 分钟前`;
  }
  if (diff < 86400_000) {
    return `${Math.floor(diff / 3600_000)} 小时前`;
  }
  return d.toLocaleDateString('zh-CN');
}

function toTs(v?: string | number | Date | null): number | null {
  if (v == null || v === '') {
    return null;
  }
  const ms = v instanceof Date ? v.getTime() : typeof v === 'number' ? v : Date.parse(v);
  return Number.isFinite(ms) ? ms : null;
}

function assetKindLabel(a: ProjectArtifact): string {
  const name = a.title || '';
  const kind = a.kind || '';
  if (kind === 'html' || /\.html?$/i.test(name)) {
    return '网页';
  }
  if (/\.(docx?|pptx?|xlsx?|odt|odp|ods)$/i.test(name) || /docx|pptx|xlsx/i.test(kind)) {
    return '办公文档';
  }
  if (/\.pdf$/i.test(name) || /pdf/i.test(kind)) {
    return 'PDF';
  }
  if (/\.(png|jpe?g|gif|webp|svg)$/i.test(name) || /image|png|jpe?g|webp/i.test(kind)) {
    return '图片';
  }
  if (
    kind === 'txt' ||
    /\.(txt|md|csv|json|ya?ml|log)$/i.test(name) ||
    /text|markdown|doc|outline|json/i.test(kind)
  ) {
    return '文本';
  }
  return '其他';
}

const CONVO_SORTS: PicoListSort<TConversation>[] = [
  {
    id: 'title',
    label: '标题',
    value: (c) => {
      const t = (c.title || '').trim();
      return !t || t === 'New Chat' || t === '新对话' ? null : t;
    },
  },
  {
    id: 'updatedAt',
    label: '更新时间',
    type: 'number',
    value: (c) => toTs((c.updatedAt ?? c.createdAt) as string | number | Date | null),
  },
];

const NOTE_SORTS: PicoListSort<ProjectNote>[] = [
  { id: 'at', label: '时间', type: 'number', value: (n) => toTs(n.at) },
  { id: 'len', label: '长度', type: 'number', value: (n) => n.text.length },
];
const noteQueryText = (n: ProjectNote) => n.text;

const ASSET_SORTS: PicoListSort<AssetRow>[] = [
  { id: 'name', label: '名称', value: (r) => r.name.trim() || null },
  { id: 'updatedAt', label: '更新时间', type: 'number', value: (r) => r.updatedAt },
];
const ASSET_FILTERS: PicoListFilter<AssetRow>[] = [
  { label: '类型', value: (r) => r.typeLabel },
  { label: '来源', value: (r) => r.source },
];
const assetQueryText = (r: AssetRow) => `${r.name} ${r.typeLabel} ${r.source}`;

function renderListBar<Row>(
  list: ReturnType<typeof usePicoListControls<Row>>,
  sorts: PicoListSort<Row>[],
  search: string,
  className?: string,
) {
  return (
    <PicoListBar
      sorts={sorts}
      sort={list.sort}
      onToggleSort={list.toggleSort}
      choices={list.choices}
      selected={list.selected}
      onToggleFilter={list.toggleFilter}
      onClearFilters={list.clearFilters}
      query={list.query}
      onQueryChange={list.setQuery}
      searchPlaceholder={search}
      searchLabel={search}
      className={className}
    />
  );
}

export default function ProjectWorkspace() {
  const { projectId = '' } = useParams();
  return <ProjectWorkspaceContent key={projectId} projectId={projectId} />;
}

function ProjectWorkspaceContent({ projectId }: { projectId: string }) {
  const localize = useLocalize();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { showToast } = useToastContext();
  const [tab, setTab] = useState<TabId>('dynamic');
  const { data: project, isLoading: isProjectLoading } = useProjectQuery(projectId);
  const conversation = useRecoilValue(store.conversationByIndex(0));
  const { newConversation } = useNewConvo();
  const activeProjectId = project?._id;

  const [planMap, setPlanMap] = useState<Record<string, PlanCol>>({});
  const [dynamicFilter, setDynamicFilter] = useState<DynamicFilter>('related');
  const [instruction, setInstruction] = useState('');
  const instructionRef = useRef<HTMLTextAreaElement>(null);
  const [note, setNote] = useState('');
  const [notes, setNotes] = useState<ProjectNote[]>([]);
  const [assetFolders, setAssetFolders] = useState<string[]>([]);
  const [isAddingFolder, setIsAddingFolder] = useState(false);
  const [newFolderName, setNewFolderName] = useState('');
  const [bindings, setBindings] = useState<ProjectBindings>({});
  const [projectArtifacts, setProjectArtifacts] = useState<ProjectArtifact[]>([]);
  const [taskStatusByConvo, setTaskStatusByConvo] = useState<Record<string, string>>({});
  const [assetPreview, setAssetPreview] = useState<ProjectArtifact | null>(null);
  const [isCollectingArtifacts, setIsCollectingArtifacts] = useState(false);
  const [assetNotice, setAssetNotice] = useState('');

  useEffect(() => {
    if (!activeProjectId) {
      return;
    }
    try {
      const raw = localStorage.getItem(`pico:projectPlan:${activeProjectId}`);
      setPlanMap(raw ? JSON.parse(raw) : {});
      setInstruction(localStorage.getItem(`pico:projectInstruction:${activeProjectId}`) || '');
      const n = localStorage.getItem(`pico:projectNotes:${activeProjectId}`);
      setNotes(n ? JSON.parse(n) : []);
      const b = localStorage.getItem(`pico:projectBindings:${activeProjectId}`);
      setBindings(b ? JSON.parse(b) : {});
      const folders = localStorage.getItem(`pico:projectAssetFolders:${activeProjectId}`);
      setAssetFolders(folders ? JSON.parse(folders) : []);
    } catch {
      /* ignore */
    }
  }, [activeProjectId]);

  /** Browser storage is the only copy of plan / instruction / folders / notes and of the
   *  project a new chat starts in: a failed write must not look saved. Reading
   *  `localStorage` itself throws when the browser blocks site data, so it is read in here. */
  const saveLocal = useCallback(
    (key: string, value: string, area: 'local' | 'session' = 'local') => {
      try {
        (area === 'session' ? sessionStorage : localStorage).setItem(key, value);
        return true;
      } catch {
        showToast({ message: '没存上：浏览器存储写不进（可能已满或被禁用）', status: 'error' });
        return false;
      }
    },
    [showToast],
  );

  const persistPlan = useCallback(
    (next: Record<string, PlanCol>) => {
      if (
        activeProjectId &&
        !saveLocal(`pico:projectPlan:${activeProjectId}`, JSON.stringify(next))
      ) {
        return;
      }
      setPlanMap(next);
    },
    [activeProjectId, saveLocal],
  );

  const {
    data,
    fetchNextPage,
    isFetchingNextPage,
    isLoading: isConversationsLoading,
  } = useConversationsInfiniteQuery(
    {
      projectId: activeProjectId,
      sortBy: 'updatedAt',
      sortDirection: 'desc',
    },
    {
      enabled: Boolean(activeProjectId),
      staleTime: 30000,
      cacheTime: 300000,
    },
  );

  const conversations = useMemo(
    () => data?.pages.flatMap((page) => page.conversations) ?? [],
    [data?.pages],
  );

  const convoFilters = useMemo<PicoListFilter<TConversation>[]>(
    () => [
      {
        label: '状态',
        value: (c) => (c.conversationId && taskStatusByConvo[c.conversationId]) || '无运行记录',
      },
    ],
    [taskStatusByConvo],
  );
  const convoQueryText = useCallback(
    (c: TConversation) =>
      `${titleOf(c)} ${(c.conversationId && taskStatusByConvo[c.conversationId]) || ''}`,
    [taskStatusByConvo],
  );

  const recentList = usePicoListControls(conversations, {
    sorts: CONVO_SORTS,
    filters: convoFilters,
    queryText: convoQueryText,
  });
  const noteList = usePicoListControls(notes, {
    sorts: NOTE_SORTS,
    queryText: noteQueryText,
  });
  const feedList = usePicoListControls(conversations, {
    sorts: CONVO_SORTS,
    filters: convoFilters,
    queryText: convoQueryText,
  });
  const planList = usePicoListControls(conversations, {
    sorts: CONVO_SORTS,
    filters: convoFilters,
    queryText: convoQueryText,
  });
  const taskList = usePicoListControls(conversations, {
    sorts: CONVO_SORTS,
    filters: convoFilters,
    queryText: convoQueryText,
  });

  const assetRows = useMemo<AssetRow[]>(
    () => [
      ...assetFolders.map((folder) => ({
        rowKind: 'folder' as const,
        key: `folder:${folder}`,
        name: folder,
        typeLabel: '文件夹' as const,
        updatedAt: null,
        source: '本地文件夹' as const,
        folderName: folder,
      })),
      ...projectArtifacts.map((artifact) => ({
        rowKind: 'artifact' as const,
        key: `${artifact.run_id || 'artifact'}:${artifact.id}`,
        name: artifact.title || '未命名产物',
        typeLabel: assetKindLabel(artifact),
        updatedAt: toTs(artifact.created_at ?? artifact.createdAt),
        source: artifact.taskTitle || '未命名任务',
        artifact,
      })),
    ],
    [assetFolders, projectArtifacts],
  );
  const assetList = usePicoListControls(assetRows, {
    sorts: ASSET_SORTS,
    filters: ASSET_FILTERS,
    queryText: assetQueryText,
  });

  const hasNextPage = useMemo(() => {
    const pages = data?.pages;
    if (!pages?.length) {
      return false;
    }
    const lastPage: ConversationListResponse = pages[pages.length - 1];
    return lastPage.nextCursor !== null;
  }, [data?.pages]);

  // Default: newest chats → 进行中, older → 待开始 if not assigned (stable before sort/filter)
  const { convoColMap, rawPlanCounts } = useMemo(() => {
    const colMap: Record<string, PlanCol> = {};
    const counts: Record<PlanCol, number> = { todo: 0, doing: 0, paused: 0 };
    conversations.forEach((c, i) => {
      const id = c.conversationId || String(i);
      const col = planMap[id] || (i === 0 ? 'doing' : 'todo');
      colMap[id] = col;
      counts[col] += 1;
    });
    return { convoColMap: colMap, rawPlanCounts: counts };
  }, [conversations, planMap]);

  const planBuckets = useMemo(() => {
    const buckets: Record<PlanCol, TConversation[]> = { todo: [], doing: [], paused: [] };
    planList.visibleRows.forEach((c, i) => {
      const id = c.conversationId || String(i);
      const col = convoColMap[id] || 'todo';
      buckets[col].push(c);
    });
    return buckets;
  }, [convoColMap, planList.visibleRows]);

  const loadMoreTasks = useCallback(() => {
    if (!isFetchingNextPage && hasNextPage) {
      fetchNextPage();
    }
  }, [fetchNextPage, hasNextPage, isFetchingNextPage]);

  const startProjectChat = useCallback(() => {
    if (
      !activeProjectId ||
      !saveLocal('pico:activeProjectId', String(activeProjectId), 'session')
    ) {
      return;
    }
    clearMessagesCache(queryClient, conversation?.conversationId);
    queryClient.invalidateQueries([QueryKeys.messages]);
    newConversation({ template: { chatProjectId: activeProjectId } });
  }, [activeProjectId, conversation?.conversationId, newConversation, queryClient, saveLocal]);

  const openChat = useCallback(
    (c: TConversation) => {
      if (c.conversationId) {
        navigate(`/c/${c.conversationId}`);
      }
    },
    [navigate],
  );

  const addToPlan = useCallback(
    (col: PlanCol) => {
      if (!activeProjectId) {
        return;
      }
      const pending = JSON.stringify({
        col,
        existingIds: conversations
          .map((item) => item.conversationId)
          .filter((value): value is string => Boolean(value)),
        createdAt: Date.now(),
      });
      if (!saveLocal(`pico:planColAfterCreate:${activeProjectId}`, pending, 'session')) {
        return;
      }
      startProjectChat();
    },
    [activeProjectId, conversations, saveLocal, startProjectChat],
  );

  const movePlan = useCallback(
    (convoId: string, col: PlanCol) => {
      persistPlan({ ...planMap, [convoId]: col });
    },
    [planMap, persistPlan],
  );

  useEffect(() => {
    if (!activeProjectId || conversations.length === 0) {
      return;
    }
    const storageKey = `pico:planColAfterCreate:${activeProjectId}`;
    try {
      const raw = sessionStorage.getItem(storageKey);
      if (!raw) {
        return;
      }
      let pending: { col: PlanCol; existingIds: string[]; createdAt: number };
      try {
        const parsed = JSON.parse(raw);
        pending = {
          col: parsed.col,
          existingIds: Array.isArray(parsed.existingIds) ? parsed.existingIds : [],
          createdAt: Number(parsed.createdAt) || 0,
        };
      } catch {
        pending = { col: raw as PlanCol, existingIds: [], createdAt: 0 };
      }
      if (!PLAN_COLUMNS.some((item) => item.id === pending.col)) {
        sessionStorage.removeItem(storageKey);
        return;
      }
      const existing = new Set(pending.existingIds);
      const created = conversations.find(
        (item) => item.conversationId && !existing.has(item.conversationId),
      );
      if (!created?.conversationId) {
        if (pending.createdAt && Date.now() - pending.createdAt > 24 * 60 * 60 * 1000) {
          sessionStorage.removeItem(storageKey);
        }
        return;
      }
      persistPlan({ ...planMap, [created.conversationId]: pending.col });
      sessionStorage.removeItem(storageKey);
    } catch {
      /* ignore */
    }
  }, [activeProjectId, conversations, persistPlan, planMap]);

  const saveInstruction = useCallback(() => {
    if (!activeProjectId) {
      return;
    }
    saveLocal(`pico:projectInstruction:${activeProjectId}`, instruction);
  }, [activeProjectId, instruction, saveLocal]);

  const openProjectCapability = useCallback(
    (tabId: 'experts' | 'skills' | 'connectors') => {
      if (!activeProjectId) {
        return;
      }
      const params = new URLSearchParams({
        tab: tabId,
        projectId: activeProjectId,
        return: `/projects/${activeProjectId}`,
      });
      navigate(`/capability?${params.toString()}`);
    },
    [activeProjectId, navigate],
  );

  const openProjectAutomation = useCallback(() => {
    if (!activeProjectId) {
      return;
    }
    const params = new URLSearchParams({
      projectId: activeProjectId,
      return: `/projects/${activeProjectId}`,
    });
    navigate(`/automation?${params.toString()}`);
  }, [activeProjectId, navigate]);

  const collectProjectArtifacts = useCallback(
    async (showNotice = false) => {
      const conversationIds = new Set(
        conversations
          .map((item) => item.conversationId)
          .filter((value): value is string => Boolean(value)),
      );
      setIsCollectingArtifacts(true);
      setAssetNotice('');
      try {
        const { tasks } = await listPicoTasks();
        setTaskStatusByConvo(buildConversationStatusMap(tasks));
        const projectTasks = (tasks || []).filter(
          (task) =>
            task.workspace_id === activeProjectId ||
            (task.conversation_id && conversationIds.has(task.conversation_id)),
        );
        const reads = await Promise.allSettled(
          projectTasks.map(async (task) => ({ task, detail: await getPicoTask(task.id) })),
        );
        const details = reads.flatMap((read) => (read.status === 'fulfilled' ? [read.value] : []));
        const failed = reads.length - details.length;
        const artifacts = details.flatMap(({ task, detail }) =>
          (detail.artifacts || [])
            .filter((artifact) => !(artifact.kind === 'doc' && artifact.title === '回复摘要'))
            .map((artifact) => ({
              ...artifact,
              taskTitle: task.title || '未命名任务',
              createdAt: artifact.created_at || task.created_at,
            })),
        );
        setProjectArtifacts(artifacts);
        if (failed > 0) {
          setAssetNotice(`有 ${failed} 个任务的产物没读出来，可点「从任务收集产物」重试`);
        } else if (showNotice) {
          setAssetNotice(
            artifacts.length > 0
              ? `已从 ${projectTasks.length} 个项目任务刷新 ${artifacts.length} 个产物`
              : `已检查 ${projectTasks.length} 个项目任务，暂无文件产物`,
          );
        }
      } catch {
        setProjectArtifacts([]);
        setAssetNotice('产物读取失败，可点「从任务收集产物」重试');
      } finally {
        setIsCollectingArtifacts(false);
      }
    },
    [activeProjectId, conversations],
  );

  useEffect(() => {
    void collectProjectArtifacts(false);
  }, [collectProjectArtifacts]);

  const persistAssetFolders = useCallback(
    (folders: string[]) => {
      if (
        activeProjectId &&
        !saveLocal(`pico:projectAssetFolders:${activeProjectId}`, JSON.stringify(folders))
      ) {
        return false;
      }
      setAssetFolders(folders);
      return true;
    },
    [activeProjectId, saveLocal],
  );

  const createAssetFolder = useCallback(() => {
    const name = newFolderName.trim();
    if (!name || assetFolders.includes(name)) {
      return;
    }
    if (!persistAssetFolders([...assetFolders, name])) {
      return;
    }
    setNewFolderName('');
    setIsAddingFolder(false);
  }, [assetFolders, newFolderName, persistAssetFolders]);

  const deleteAssetFolder = useCallback(
    (name: string) => {
      persistAssetFolders(assetFolders.filter((folder) => folder !== name));
    },
    [assetFolders, persistAssetFolders],
  );

  const publishNote = useCallback(() => {
    const text = note.trim();
    if (!text || !activeProjectId) {
      return;
    }
    const next = [{ id: `${Date.now()}`, text, at: Date.now() }, ...notes].slice(0, 50);
    if (!saveLocal(`pico:projectNotes:${activeProjectId}`, JSON.stringify(next))) {
      return;
    }
    setNotes(next);
    setNote('');
  }, [note, notes, activeProjectId, saveLocal]);

  if (isProjectLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner className="text-text-primary" />
      </div>
    );
  }

  if (!project) {
    return (
      <div className="flex h-full items-center justify-center bg-[#fafafa] px-4 text-sm text-text-secondary">
        <div
          role="alert"
          className="w-full max-w-sm rounded-lg border border-black/[0.06] bg-white p-5 text-center shadow-sm"
        >
          <AlertCircle className="mx-auto mb-2 h-7 w-7 text-[#8c8c8c]" />
          <p className="text-[14px] font-semibold text-[#1a1a1a]">
            {localize('com_ui_project_not_found')}
          </p>
          <p className="mt-1 text-[12.5px] leading-5 text-[#8c8c8c]">
            该项目可能已删除，或当前账号没有访问权限。
          </p>
          <button
            type="button"
            onClick={() => navigate('/projects')}
            className="mt-4 rounded-lg bg-[#1a1a1a] px-3 py-2 text-[12.5px] font-medium text-white"
          >
            返回项目列表
          </button>
        </div>
      </div>
    );
  }

  return (
    <main className="flex h-full min-h-0 bg-[#fafafa] text-[#1a1a1a] dark:bg-presentation dark:text-text-primary">
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="border-b border-black/[0.06] bg-white px-4 pb-0 pt-2 dark:border-border-light dark:bg-surface-primary">
          <button
            type="button"
            onClick={() => navigate('/projects')}
            className="mb-2 inline-flex items-center gap-1 text-[12.5px] text-[#6b6b6b] hover:text-[#1a1a1a]"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
            全部项目
          </button>
          <div className="mb-3 flex items-start gap-3">
            <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg bg-[#edf1f4]">
              <Folder className="h-5 w-5 text-[#3d3d3d]" />
            </span>
            <div className="min-w-0 flex-1">
              <h1 className="truncate text-[16px] font-semibold tracking-normal">{project.name}</h1>
              {project.description ? (
                <p className="mt-0.5 line-clamp-2 text-[12.5px] text-[#6b6b6b]">
                  {project.description}
                </p>
              ) : (
                <p className="mt-0.5 text-[12.5px] text-[#9a9a9a]">多人协同，打造超级团队</p>
              )}
            </div>
            <button
              type="button"
              onClick={startProjectChat}
              className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[#1a1a1a] px-3 py-1.5 text-[12.5px] font-medium text-white"
            >
              <Plus className="h-3.5 w-3.5" />
              新任务
            </button>
          </div>
          <div className="flex gap-1">
            {TABS.map((t) => (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={cn(
                  'rounded-t-lg px-3.5 py-2 text-[13px] font-medium',
                  tab === t.id
                    ? 'border-b-2 border-[#1a1a1a] text-[#1a1a1a] dark:border-white dark:text-text-primary'
                    : 'text-[#8c8c8c]',
                )}
              >
                {t.label}
                {t.id === 'tasks' ? (
                  <span className="ml-1 text-[#9a9a9a]">{conversations.length}</span>
                ) : null}
              </button>
            ))}
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          {tab === 'dynamic' && (
            <div className="mx-auto max-w-2xl space-y-3">
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  aria-pressed={dynamicFilter === 'related'}
                  onClick={() => setDynamicFilter('related')}
                  className={cn(
                    'rounded-full px-3 py-1 text-[12px]',
                    dynamicFilter === 'related'
                      ? 'bg-[#1a1a1a] text-white'
                      : 'bg-white text-[#6b6b6b] ring-1 ring-black/[0.06]',
                  )}
                >
                  与我相关
                </button>
                <button
                  type="button"
                  aria-pressed={dynamicFilter === 'members'}
                  onClick={() => setDynamicFilter('members')}
                  className={cn(
                    'rounded-full px-3 py-1 text-[12px]',
                    dynamicFilter === 'members'
                      ? 'bg-[#1a1a1a] text-white'
                      : 'bg-white text-[#6b6b6b] ring-1 ring-black/[0.06]',
                  )}
                >
                  成员动态
                </button>
                <button
                  type="button"
                  onClick={startProjectChat}
                  className="ml-auto rounded-full bg-white px-3 py-1 text-[12px] font-medium text-[#1a1a1a] ring-1 ring-black/[0.08]"
                >
                  任务台入口 · 新任务
                </button>
              </div>
              {dynamicFilter === 'related' && conversations.length > 0 ? (
                <div
                  data-testid="workspace-recent-tasks"
                  className="rounded-lg border border-black/[0.06] bg-white p-3 dark:border-border-light dark:bg-surface-secondary"
                >
                  <p className="mb-2 text-[12px] font-medium text-[#8c8c8c]">最近任务</p>
                  {renderListBar(recentList, CONVO_SORTS, '搜索最近任务')}
                  {recentList.visibleRows.length === 0 ? (
                    <PicoFilterEmpty onClear={recentList.clearFilters} />
                  ) : (
                  <ul className="space-y-1">
                    {(recentList.hasActiveFilter || recentList.sort
                      ? recentList.visibleRows
                      : recentList.visibleRows.slice(0, 5)
                    ).map((c) => (
                      <li key={c.conversationId}>
                        <button
                          type="button"
                          onClick={() => openChat(c)}
                          className="flex w-full items-center gap-2 rounded-xl px-2 py-2 text-left hover:bg-[#f5f5f5]"
                        >
                          <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[#1a1a1a]" />
                          <span className="min-w-0 flex-1 truncate text-[13px] font-medium">
                            {titleOf(c)}
                          </span>
                          {c.conversationId && taskStatusByConvo[c.conversationId] ? (
                            <span className="shrink-0 rounded-full bg-[#edf1f4] px-1.5 py-0.5 text-[10px] font-medium text-[#3d3d3d]">
                              {taskStatusByConvo[c.conversationId]}
                            </span>
                          ) : null}
                          <span className="text-[11px] text-[#9a9a9a]">
                            {timeLabel(c.updatedAt as string)}
                          </span>
                        </button>
                      </li>
                    ))}
                  </ul>
                  )}
                </div>
              ) : null}
              {dynamicFilter === 'related' ? (
                <div className="rounded-lg border border-black/[0.06] bg-white p-4 dark:border-border-light dark:bg-surface-secondary">
                  <textarea
                    className="w-full resize-none bg-transparent text-[13px] outline-none placeholder:text-[#b0b0b0]"
                    rows={3}
                    value={note}
                    onChange={(e) => setNote(e.target.value)}
                    placeholder="发布与项目相关的留言"
                  />
                  <div className="mt-2 flex justify-end">
                    <button
                      type="button"
                      disabled={!note.trim()}
                      onClick={publishNote}
                      className="rounded-lg bg-[#1a1a1a] px-3 py-1 text-[12px] text-white disabled:opacity-40"
                    >
                      发布
                    </button>
                  </div>
                </div>
              ) : null}

              {dynamicFilter === 'related' && notes.length > 0 ? (
                <div data-testid="workspace-notes" className="space-y-2">
                  {renderListBar(noteList, NOTE_SORTS, '搜索项目留言')}
                  {noteList.visibleRows.length === 0 ? (
                    <PicoFilterEmpty onClear={noteList.clearFilters} />
                  ) : (
                  noteList.visibleRows.map((n) => (
                    <div
                      key={n.id}
                      data-testid="workspace-note-item"
                      className="rounded-lg border border-black/[0.06] bg-white px-4 py-3 dark:border-border-light dark:bg-surface-secondary"
                    >
                      <p className="text-[12px] text-[#9a9a9a]">你 · {timeLabel(n.at)}</p>
                      <p className="mt-1 whitespace-pre-wrap text-[13.5px]">{n.text}</p>
                    </div>
                  ))
                  )}
                </div>
              ) : null}

              {conversations.length === 0 && (dynamicFilter === 'members' || notes.length === 0) ? (
                <div className="rounded-lg border border-dashed border-black/[0.08] px-4 py-10 text-center text-[13px] text-[#9a9a9a]">
                  {dynamicFilter === 'members'
                    ? '暂无成员任务动态。项目任务更新后会出现在此。'
                    : '暂无与你相关的动态。发起任务或发布留言后会出现在此。'}
                </div>
              ) : conversations.length > 0 ? (
                <div data-testid="workspace-feed" className="space-y-2">
                  {renderListBar(feedList, CONVO_SORTS, '搜索会话动态')}
                  {feedList.visibleRows.length === 0 ? (
                    <PicoFilterEmpty onClear={feedList.clearFilters} />
                  ) : (
                (feedList.hasActiveFilter || feedList.sort
                  ? feedList.visibleRows
                  : feedList.visibleRows.slice(0, 20)
                ).map((c) => {
                  const statusLabel =
                    (c.conversationId && taskStatusByConvo[c.conversationId]) || null;
                  const failed = statusLabel === '失败';
                  const active = statusLabel === '进行中' || statusLabel === '停止中';
                  return (
                  <button
                    key={c.conversationId}
                    data-testid="workspace-feed-item"
                    type="button"
                    onClick={() => openChat(c)}
                    className="flex w-full items-start gap-3 rounded-lg border border-black/[0.06] bg-white px-4 py-3 text-left hover:bg-[#fafafa] dark:border-border-light dark:bg-surface-secondary"
                  >
                    <CheckCircle2
                      className={
                        failed
                          ? 'mt-0.5 h-4 w-4 shrink-0 text-[#9a3b3b]'
                          : active
                            ? 'mt-0.5 h-4 w-4 shrink-0 text-[#3b6fd9]'
                            : 'mt-0.5 h-4 w-4 shrink-0 text-[#5a9a6a]'
                      }
                    />
                    <div className="min-w-0 flex-1">
                      <p className="text-[12px] text-[#9a9a9a]">
                        任务更新 · {timeLabel(c.updatedAt as string)}
                        {statusLabel ? ` · ${statusLabel}` : ''}
                      </p>
                      <p className="mt-0.5 truncate text-[13.5px] font-medium">{titleOf(c)}</p>
                    </div>
                    {statusLabel ? (
                      <span className="shrink-0 rounded-full bg-[#edf1f4] px-2 py-0.5 text-[10px] font-medium text-[#3d3d3d]">
                        {statusLabel}
                      </span>
                    ) : null}
                  </button>
                  );
                })
                  )}
                </div>
              ) : null}
            </div>
          )}

          {tab === 'plan' && (
            <div data-testid="workspace-plan-board" className="flex h-full min-h-[320px] flex-col">
              {conversations.length > 0 ? renderListBar(planList, CONVO_SORTS, '搜索计划任务', 'mb-3') : null}
              {/* ui-allow: 顺序例外 agent-policy#365：保留业务状态列，列内可筛 */}
              <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 md:grid-cols-3">
              {PLAN_COLUMNS.map((col) => {
                const cards = planBuckets[col.id];
                const isFilteredEmpty = rawPlanCounts[col.id] > 0 && cards.length === 0;
                return (
                  <div
                    key={col.id}
                    data-testid={`plan-col-${col.id}`}
                    className="flex min-h-[280px] flex-col rounded-lg border border-black/[0.06] bg-white dark:border-border-light dark:bg-surface-secondary"
                  >
                    <div className="flex items-center justify-between border-b border-black/[0.05] px-3 py-2.5">
                      <span className="text-[13px] font-medium">
                        {col.label} <span className="text-[#9a9a9a]">{cards.length}</span>
                      </span>
                      <button
                        type="button"
                        className="text-[#9a9a9a] hover:text-[#1a1a1a]"
                        aria-label="添加"
                        onClick={() => addToPlan(col.id)}
                      >
                        <Plus className="h-4 w-4" />
                      </button>
                    </div>
                    <div className="flex flex-1 flex-col gap-2 overflow-y-auto p-2">
                      {isFilteredEmpty ? (
                        <PicoFilterEmpty onClear={planList.clearFilters} />
                      ) : cards.length === 0 ? (
                        <div className="flex flex-1 items-center justify-center p-3 text-[12px] text-[#b0b0b0]">
                          点击 + 新建任务；首次保存后自动归入此列
                        </div>
                      ) : (
                        cards.map((c, idx) => {
                          const id = c.conversationId || String(idx);
                          const currentCol = convoColMap[id] || col.id;
                          return (
                            <div
                              key={id}
                              className="rounded-xl border border-black/[0.06] bg-[#fafafa] p-2.5 dark:bg-surface-tertiary"
                            >
                              <button
                                type="button"
                                className="w-full text-left text-[13px] font-medium hover:underline"
                                onClick={() => openChat(c)}
                              >
                                {titleOf(c)}
                              </button>
                              <div className="mt-2 flex flex-wrap gap-1">
                                {PLAN_COLUMNS.map((pc) => (
                                  <button
                                    key={pc.id}
                                    type="button"
                                    onClick={() => c.conversationId && movePlan(c.conversationId, pc.id)}
                                    className={cn(
                                      'rounded-full px-2 py-0.5 text-[10px]',
                                      currentCol === pc.id
                                        ? 'bg-[#1a1a1a] text-white'
                                        : 'bg-white text-[#6b6b6b] ring-1 ring-black/[0.06]',
                                    )}
                                  >
                                    {pc.label}
                                  </button>
                                ))}
                              </div>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                );
              })}
              </div>
            </div>
          )}

          {tab === 'tasks' && (
            <div className="mx-auto max-w-3xl">
              <p className="mb-3 text-[12.5px] text-[#8c8c8c]">你的任务是私密的，除非你共享它们</p>
              {conversations.length > 0 ? renderListBar(taskList, CONVO_SORTS, '搜索任务标题', 'mb-3') : null}
              <ProjectChatList
                conversations={taskList.visibleRows}
                isLoading={isConversationsLoading}
                isFetchingNextPage={isFetchingNextPage}
                hasNextPage={hasNextPage && !taskList.hasActiveFilter && !taskList.sort}
                sortBy="updatedAt"
                preserveOrder={Boolean(taskList.sort)}
                emptyLabel="暂无项目任务"
                emptyNode={
                  conversations.length > 0 && taskList.visibleRows.length === 0 ? (
                    <div className="py-8 text-center">
                      <PicoFilterEmpty onClear={taskList.clearFilters} />
                      {hasNextPage ? (
                        <button
                          type="button"
                          disabled={isFetchingNextPage}
                          onClick={loadMoreTasks}
                          className="mt-1 rounded-md border border-black/[0.08] bg-white px-3 py-1 text-xs text-[#3d3d3d] hover:bg-[#f5f5f5] disabled:opacity-50"
                        >
                          {isFetchingNextPage ? '正在加载…' : '加载更多以筛选其余任务'}
                        </button>
                      ) : null}
                    </div>
                  ) : undefined
                }
                loadMore={loadMoreTasks}
              />
              {hasNextPage &&
              taskList.visibleRows.length > 0 &&
              (taskList.hasActiveFilter || Boolean(taskList.sort)) ? (
                <div className="mt-2 flex justify-center">
                  <button
                    type="button"
                    disabled={isFetchingNextPage}
                    onClick={loadMoreTasks}
                    className="rounded-md border border-black/[0.08] bg-white px-3 py-1 text-xs text-[#3d3d3d] hover:bg-[#f5f5f5] disabled:opacity-50"
                  >
                    {isFetchingNextPage ? '正在加载…' : '加载更多以筛选其余任务'}
                  </button>
                </div>
              ) : null}
            </div>
          )}

          {tab === 'assets' && (
            <div className="mx-auto max-w-3xl">
              <div className="mb-3 flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={() => setIsAddingFolder((value) => !value)}
                  className="inline-flex items-center gap-1 rounded-lg bg-[#1a1a1a] px-3 py-1.5 text-[12.5px] text-white"
                >
                  <FolderPlus className="h-3.5 w-3.5" />
                  新建文件夹
                </button>
                <button
                  type="button"
                  disabled={isCollectingArtifacts}
                  onClick={() => void collectProjectArtifacts(true)}
                  className="inline-flex items-center gap-1 rounded-lg border border-black/[0.08] bg-white px-3 py-1.5 text-[12.5px]"
                >
                  <Upload className="h-3.5 w-3.5" />
                  {isCollectingArtifacts ? '正在刷新…' : '从任务收集产物'}
                </button>
                <span className="ml-auto text-[12px] text-[#8c8c8c]">
                  来自项目任务账本 · {projectArtifacts.length} 个产物
                </span>
              </div>
              {isAddingFolder ? (
                <div className="mb-3 flex items-center gap-2 rounded-lg border border-black/[0.06] bg-white p-2">
                  <input
                    autoFocus
                    value={newFolderName}
                    onChange={(event) => setNewFolderName(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter') {
                        createAssetFolder();
                      }
                      if (event.key === 'Escape') {
                        setIsAddingFolder(false);
                        setNewFolderName('');
                      }
                    }}
                    placeholder="文件夹名称"
                    className="min-w-0 flex-1 rounded-md border border-black/[0.08] px-2 py-1.5 text-[12.5px] outline-none focus:border-black/30"
                  />
                  <button
                    type="button"
                    disabled={!newFolderName.trim() || assetFolders.includes(newFolderName.trim())}
                    onClick={createAssetFolder}
                    className="rounded-md bg-[#1a1a1a] px-2.5 py-1.5 text-[11.5px] text-white disabled:opacity-40"
                  >
                    创建
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setIsAddingFolder(false);
                      setNewFolderName('');
                    }}
                    className="rounded-md px-2.5 py-1.5 text-[11.5px] text-[#6b6b6b] hover:bg-[#f5f5f5]"
                  >
                    取消
                  </button>
                </div>
              ) : null}
              {assetNotice ? (
                <p className="mb-3 rounded-lg bg-[#f0f0f0] px-3 py-2 text-[12px] text-[#5f5f5f]">
                  {assetNotice}
                </p>
              ) : null}
              {assetRows.length > 0 ? renderListBar(assetList, ASSET_SORTS, '搜索项目资产', 'mb-3') : null}
              <div className="rounded-lg border border-black/[0.06] bg-white dark:border-border-light dark:bg-surface-secondary">
                <div className="hidden grid-cols-[1fr_80px_100px_80px] gap-2 border-b border-black/[0.05] px-4 py-2 text-[11px] text-[#9a9a9a] sm:grid">
                  <span>名称</span>
                  <span>类型</span>
                  <span>更新时间</span>
                  <span>来源</span>
                </div>
                {assetRows.length === 0 ? (
                  <div className="flex flex-col items-center justify-center gap-2 px-4 py-16 text-[#9a9a9a]">
                    <Folder className="h-8 w-8 opacity-40" />
                    <p className="text-[13px]">空目录</p>
                    <p className="text-[12px]">项目任务产生文件后会在此汇总</p>
                  </div>
                ) : assetList.visibleRows.length === 0 ? (
                  <PicoFilterEmpty onClear={assetList.clearFilters} />
                ) : (
                  <ul>
                    {assetList.visibleRows.map((row) =>
                      row.rowKind === 'folder' ? (
                        <li
                          key={row.key}
                          data-testid="workspace-asset-row"
                          className="flex items-center gap-2 border-b border-black/[0.04] px-4 py-2.5 text-[13px] sm:grid sm:grid-cols-[1fr_80px_100px_80px]"
                        >
                          <span className="flex min-w-0 flex-1 items-center gap-2">
                            <Folder className="h-4 w-4 shrink-0 text-[#6b6b6b]" />
                            <span className="truncate font-medium">{row.name}</span>
                          </span>
                          <span className="text-[12px] text-[#9a9a9a]">{row.typeLabel}</span>
                          <span className="hidden text-[#9a9a9a] sm:block">—</span>
                          <span className="flex items-center justify-end gap-1 text-[12px] text-[#9a9a9a] sm:justify-between">
                            <span className="hidden truncate sm:inline">{row.source}</span>
                            <button
                              type="button"
                              onClick={() => deleteAssetFolder(row.folderName)}
                              className="shrink-0 rounded-md p-1 text-[#9a9a9a] hover:bg-[#f0f0f0] hover:text-[#1a1a1a]"
                              aria-label={`删除文件夹 ${row.folderName}`}
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </span>
                        </li>
                      ) : (
                        <li key={row.key} data-testid="workspace-asset-row">
                          <button
                            type="button"
                            disabled={!row.artifact.inline}
                            onClick={() => setAssetPreview(row.artifact)}
                            className="grid w-full grid-cols-1 gap-1 border-b border-black/[0.04] px-4 py-2.5 text-left text-[13px] hover:bg-[#fafafa] sm:grid-cols-[1fr_80px_100px_80px] sm:gap-2"
                          >
                            <span className="truncate font-medium">{row.name}</span>
                            <span className="text-[11.5px] text-[#9a9a9a] sm:hidden">
                              {row.typeLabel} · {timeLabel(row.artifact.createdAt)} · {row.source}
                            </span>
                            <span className="hidden text-[#9a9a9a] sm:block">{row.typeLabel}</span>
                            <span className="hidden text-[#9a9a9a] sm:block">
                              {timeLabel(row.artifact.createdAt)}
                            </span>
                            <span className="hidden truncate text-[#9a9a9a] sm:block">
                              {row.source}
                            </span>
                          </button>
                        </li>
                      ),
                    )}
                  </ul>
                )}
              </div>
              {assetPreview ? (
                <div className="mt-3 rounded-lg border border-black/[0.06] bg-white">
                  <div className="flex items-center justify-between border-b border-black/[0.05] px-3 py-2">
                    <p className="truncate text-[12.5px] font-medium">{assetPreview.title}</p>
                    <button
                      type="button"
                      onClick={() => setAssetPreview(null)}
                      className="rounded-md px-2 py-1 text-[11.5px] text-[#6b6b6b] hover:bg-[#f5f5f5]"
                    >
                      关闭
                    </button>
                  </div>
                  <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words p-3 font-mono text-[11.5px] leading-relaxed text-[#3d3d3d]">
                    {assetPreview.inline || '（无正文）'}
                  </pre>
                </div>
              ) : null}
            </div>
          )}
        </div>
      </div>

      <aside
        className="pico-result-panel hidden w-[340px] shrink-0 flex-col border-l border-black/[0.06] bg-white dark:border-border-light dark:bg-surface-primary lg:flex"
        aria-label="项目配置"
      >
        <div className="flex h-11 items-center border-b border-black/[0.06] bg-[#fafafa] px-4 text-[13px] font-semibold">
          项目配置
        </div>
        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-3">
          {RAIL.map((item) => (
            <div
              key={item.id}
              className="rounded-xl border border-black/[0.06] bg-[#fafafa] p-3 dark:border-border-light dark:bg-surface-secondary"
            >
              <div className="mb-1 flex items-center justify-between">
                <span className="text-[13px] font-medium">{item.label}</span>
                <button
                  type="button"
                  className="rounded-md p-0.5 text-[#8c8c8c] hover:bg-black/[0.04]"
                  aria-label={`添加${item.label}`}
                  onClick={() => {
                    if (item.id === 'instruction') {
                      instructionRef.current?.focus();
                      instructionRef.current?.scrollIntoView({ block: 'nearest' });
                    } else if (item.id === 'automation') {
                      openProjectAutomation();
                    } else if (item.id === 'expert') {
                      openProjectCapability('experts');
                    } else if (item.id === 'skill') {
                      openProjectCapability('skills');
                    } else if (item.id === 'connector') {
                      openProjectCapability('connectors');
                    }
                  }}
                >
                  <Plus className="h-4 w-4" />
                </button>
              </div>
              <p className="text-[11.5px] leading-relaxed text-[#8c8c8c]">{item.hint}</p>
              {item.id !== 'instruction' && item.id !== 'automation' && bindings[item.id] ? (
                <div className="mt-2 flex items-center gap-1.5 rounded-lg bg-white px-2 py-1.5 text-[12px] ring-1 ring-black/[0.05]">
                  <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" />
                  <span className="min-w-0 flex-1 truncate">{bindings[item.id]}</span>
                </div>
              ) : null}
              {item.id === 'instruction' ? (
                <div className="mt-2 space-y-2">
                  <textarea
                    ref={instructionRef}
                    value={instruction}
                    onChange={(e) => setInstruction(e.target.value)}
                    rows={3}
                    placeholder="例如：回答使用中文，优先生成表格…"
                    className="w-full resize-none rounded-lg border border-black/[0.06] bg-white px-2 py-1.5 text-[12px] outline-none"
                  />
                  <button
                    type="button"
                    onClick={saveInstruction}
                    className="rounded-lg bg-[#1a1a1a] px-2.5 py-1 text-[11.5px] text-white"
                  >
                    保存指令
                  </button>
                </div>
              ) : null}
              {item.id === 'automation' ? (
                <button
                  type="button"
                  onClick={openProjectAutomation}
                  className="mt-2 flex w-full items-center gap-2 rounded-lg bg-white px-2 py-1.5 text-left text-[12px] ring-1 ring-black/[0.05]"
                >
                  <MessageSquare className="h-3.5 w-3.5 text-[#6b6b6b]" />
                  <span className="min-w-0 flex-1 truncate">管理定时任务</span>
                </button>
              ) : null}
            </div>
          ))}
        </div>
      </aside>
    </main>
  );
}
