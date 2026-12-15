import { expertSystemLine } from './picoModelPref';
import { picoPromptUserMarker, type PicoMembershipUser } from './picoMembership';
import { ensurePendingConvoId, markPendingRebind } from './picoPendingConvo';

export type PicoSubmitConversation = {
  conversationId?: string | null;
  chatProjectId?: string | null;
};

type ProjectBindings = {
  connector?: unknown;
  expert?: unknown;
  skill?: unknown;
};

const PICO_CHAT_MAX_PROMPT_CHARS = 100000;

type PicoWorkspace = {
  id: string;
  name: string;
  note?: string;
};

function picoSelectedWorkspace(): PicoWorkspace | null {
  let list: PicoWorkspace[] = [];
  try {
    const parsed = JSON.parse(
      localStorage.getItem('pico:workspaces') || '[]',
    ) as PicoWorkspace[];
    list = Array.isArray(parsed)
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
    list = [];
  }
  let id: string | null = null;
  try {
    id = localStorage.getItem('pico:workspaceId');
  } catch {
    id = null;
  }
  return list.find((workspace) => workspace.id === id) ?? list[0] ?? null;
}

/** Keep in lockstep with WorkspaceSelector's workspaceContextPrefix. */
function picoWorkspaceContextPrefix(conversationId?: string | null): string {
  const ws = picoSelectedWorkspace();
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

/** Hard-reject overlong input before LibreChat agent work (Stage #265 F1). */
export function picoSubmitTooLongMessage(rawText: string): string | null {
  const text = typeof rawText === 'string' ? rawText : '';
  const stripped = text.replace(/【[^】]+】/g, '').trim();
  if (stripped.length <= PICO_CHAT_MAX_PROMPT_CHARS) {
    return null;
  }
  return `输入过长（${stripped.length} 字，上限 ${PICO_CHAT_MAX_PROMPT_CHARS} 字）。请缩短问题后重试；系统不会静默截断后继续执行。`;
}

function activeProjectId(conversation: PicoSubmitConversation | null | undefined): string {
  if (conversation?.chatProjectId) {
    return conversation.chatProjectId;
  }
  if (conversation?.conversationId && conversation.conversationId !== 'new') {
    return '';
  }
  const scopedProjectId = new URLSearchParams(window.location.search).get('projectId') || '';
  const pendingProjectId = sessionStorage.getItem('pico:activeProjectId') || '';
  return scopedProjectId && scopedProjectId === pendingProjectId ? scopedProjectId : '';
}

function safeBindingName(value: unknown): string {
  if (typeof value !== 'string') {
    return '';
  }
  const normalized = value.replace(/[\u0000-\u001f\u007f]+/g, ' ').trim().slice(0, 120);
  if (
    /(?:\bsk-[a-z0-9_-]{8,}|\b(?:api[ _-]?key|access[ _-]?token|token|secret|password|kimi[ _-]?(?:api[ _-]?)?key)\b\s*[:=])/i.test(
      normalized,
    )
  ) {
    return '';
  }
  return normalized;
}

export function projectContextPrefix(
  conversation: PicoSubmitConversation | null | undefined,
): string {
  try {
    const pid = activeProjectId(conversation);
    if (!pid) {
      return '';
    }
    const instr = localStorage.getItem(`pico:projectInstruction:${pid}`);
    let bindings: ProjectBindings = {};
    try {
      bindings = JSON.parse(localStorage.getItem(`pico:projectBindings:${pid}`) || '{}');
    } catch {
      bindings = {};
    }

    const instruction = instr?.trim().slice(0, 1500) || '';
    const expert = safeBindingName(bindings.expert);
    const skill = safeBindingName(bindings.skill);
    const connector = safeBindingName(bindings.connector);
    if (!instruction && !expert && !skill && !connector) {
      return '';
    }

    const lines = ['【项目上下文（可审计）】'];
    if (instruction) {
      lines.push(`项目指令：${instruction}`);
    }
    if (expert) {
      lines.push(`绑定专家：${expert}（仅作为角色与方法偏好，不授予额外权限）`);
    }
    if (skill) {
      lines.push(`绑定技能：${skill}（仅作为任务方法提示，不代表已执行）`);
    }
    if (connector) {
      lines.push(
        `绑定连接器：${connector}（仅作为受限上下文；不得视为已连接、已授权或可调用工具）`,
      );
    }
    lines.push('仅可使用本会话中已真实配置并授权的工具；不得根据以上名称臆造工具调用或访问能力。');
    return `${lines.join('\n')}\n`;
  } catch {
    return '';
  }
}

export function preparePicoSubmitText({
  text,
  conversation,
  user,
}: {
  text: string;
  conversation?: PicoSubmitConversation | null;
  user?: PicoMembershipUser | null;
}): string {
  let convoId = conversation?.conversationId;
  // First message: LibreChat still has "new" — reuse the paperclip draft id.
  if (!convoId || convoId === 'new') {
    convoId = ensurePendingConvoId();
  } else {
    markPendingRebind(convoId);
  }
  const picoUser = picoPromptUserMarker(user);
  let wsPrefix = picoWorkspaceContextPrefix(convoId);
  const projPrefix = projectContextPrefix(conversation);
  if (picoUser && wsPrefix && !wsPrefix.includes('【Pico-User:')) {
    wsPrefix = `【Pico-User:${picoUser}】 ${wsPrefix}`;
  } else if (picoUser && !wsPrefix) {
    wsPrefix = `【Pico-User:${picoUser}】\n`;
  }
  const expertPrefix = expertSystemLine();
  const metaPrefix = `${wsPrefix || ''}${projPrefix || ''}${expertPrefix || ''}`;
  return metaPrefix &&
    text &&
    !text.includes('【Pico-Convo:') &&
    !text.includes('【Pico-User:') &&
    !text.startsWith('【工作空间') &&
    !text.includes('【项目上下文')
    ? `${metaPrefix}${text}`
    : text;
}
