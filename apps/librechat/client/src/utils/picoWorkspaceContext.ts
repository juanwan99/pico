import type { PicoWorkspace } from '~/data-provider/pico/api';

const STORAGE_KEY = 'pico:workspaces';
const SELECTED_KEY = 'pico:workspaceId';

export function loadWorkspaces(): PicoWorkspace[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]') as PicoWorkspace[];
    return Array.isArray(parsed)
      ? parsed.filter(
          (workspace) =>
            workspace &&
            typeof workspace.id === 'string' &&
            workspace.id.length > 0 &&
            typeof workspace.name === 'string' &&
            workspace.name.length > 0,
        )
      : [];
  } catch {
    return [];
  }
}

export function saveWorkspaces(list: PicoWorkspace[]) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(list));
  } catch {
    /* The API remains authoritative when browser storage is unavailable. */
  }
}

export function loadSelectedId() {
  try {
    return localStorage.getItem(SELECTED_KEY);
  } catch {
    return null;
  }
}

export function saveSelectedId(id: string | null) {
  try {
    if (id) {
      localStorage.setItem(SELECTED_KEY, id);
    } else {
      localStorage.removeItem(SELECTED_KEY);
    }
  } catch {
    /* Selection still works for the current render. */
  }
}

export function getSelectedWorkspace(): PicoWorkspace | null {
  const list = loadWorkspaces();
  const id = loadSelectedId();
  return list.find((workspace) => workspace.id === id) ?? list[0] ?? null;
}

/** Prefix for agent context - includes Pico-Convo for ledger mapping. */
export function workspaceContextPrefix(conversationId?: string | null): string {
  const ws = getSelectedWorkspace();
  const bits: string[] = [];
  if (conversationId && conversationId !== 'new') {
    bits.push(`【Pico-Convo:${conversationId}】`);
  }
  if (ws) {
    bits.push(`【工作空间：${ws.name}】${ws.note ? `（${ws.note}）` : ''}`);
  }
  try {
    const perm = localStorage.getItem('pico:permissionMode') || 'default';
    bits.push(perm === 'full' ? '【权限：完全访问】' : '【权限：默认沙箱】');
    const model = localStorage.getItem('pico:modelMode');
    if (model && model !== 'Auto') {
      bits.push(`【模型偏好：${model}】`);
    }
  } catch {
    /* ignore */
  }
  return bits.length ? `${bits.join(' ')}\n` : '';
}
