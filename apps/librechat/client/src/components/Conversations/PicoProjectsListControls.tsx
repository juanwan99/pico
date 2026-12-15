import type { TChatProject, TConversation } from 'librechat-data-provider';
import PicoListBar, {
  type PicoListFilter,
  type PicoListSort,
} from '~/components/Workbench/PicoListBar';

export const toTs = (v?: string | number | Date | null): number | null => {
  if (v == null || v === '') {
    return null;
  }
  const ms = v instanceof Date ? v.getTime() : typeof v === 'number' ? v : Date.parse(v);
  return Number.isFinite(ms) ? ms : null;
};

export const PROJECT_SORTS: PicoListSort<TChatProject>[] = [
  { id: 'name', label: '名称', value: (p) => (p.name || '').trim() || null },
  {
    id: 'updatedAt',
    label: '更新时间',
    type: 'number',
    value: (p) => toTs(p.lastConversationAt || p.updatedAt || p.createdAt),
  },
];
export const projectQueryText = (p: TChatProject) => `${p.name || ''} ${p.description || ''}`;

export const INLINE_CHAT_SORTS: PicoListSort<TConversation>[] = [
  { id: 'title', label: '标题', value: (c) => (c.title || '').trim() || null },
  {
    id: 'updatedAt',
    label: '更新时间',
    type: 'number',
    value: (c) => toTs((c.updatedAt ?? c.createdAt) as string | number | Date | null),
  },
];
export const inlineChatQueryText = (c: TConversation) => (c.title || '').trim();

export const projectChatFilters = (
  activeJobIds: Set<string>,
): PicoListFilter<TConversation>[] => [
  {
    label: '状态',
    value: (c) => (activeJobIds.has(c.conversationId ?? '') ? '进行中' : '空闲'),
  },
];

export function PicoListControlsBar(props: React.ComponentProps<typeof PicoListBar>) {
  return <PicoListBar {...props} />;
}
