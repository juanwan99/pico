/**
 * Conversation titles: first-user-turn snippet, not LLM TITLE_CONVO (#260).
 * LibreChat default is "New Chat"; Pico also used 「新对话」.
 */
import { Constants, dataService } from 'librechat-data-provider';
import { PROJECT_CONTEXT_HEAD, PROJECT_CONTEXT_TAIL } from './picoSubmitPrompt';

const UNNAMED = new Set(['', 'New Chat', '新对话']);

export function isUnnamedConvoTitle(title?: string | null): boolean {
  return UNNAMED.has((title ?? '').trim());
}

export const hasRealConvoTitle = (title?: string | null): title is string =>
  !isUnnamedConvoTitle(title);

// The whole project block (its lines follow the marker), not just the marker.
const PROJECT_CONTEXT = new RegExp(`${PROJECT_CONTEXT_HEAD}[\\s\\S]*?${PROJECT_CONTEXT_TAIL}`, 'g');

/** Strip Pico injected 【…】 markers so the sidebar title is the teacher's words. */
export function titleFromFirstMessage(text: string, maxLen = 36): string {
  const cleaned = (text || '')
    .replace(PROJECT_CONTEXT, ' ')
    .replace(/【[^】]+】/g, ' ')
    .replace(/请严格按该专家的方法工作。/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  if (!cleaned) {
    return '';
  }
  if (cleaned.length <= maxLen) {
    return cleaned;
  }
  return `${cleaned.slice(0, maxLen).trim()}…`;
}

export function persistFirstMessageTitle({
  conversationId,
  currentTitle,
  firstMessage,
  isTemporary,
  updateTitle,
}: {
  conversationId?: string | null;
  currentTitle?: string | null;
  firstMessage?: string | null;
  isTemporary?: boolean;
  updateTitle: (conversationId: string, title: string) => Promise<unknown> | unknown;
}): string | null {
  if (isTemporary) {
    return null;
  }
  if (!conversationId || conversationId === 'new') {
    return null;
  }
  if (!isUnnamedConvoTitle(currentTitle)) {
    return null;
  }
  const title = titleFromFirstMessage(firstMessage ?? '');
  if (!title) {
    return null;
  }
  void Promise.resolve(updateTitle(conversationId, title)).catch(() => {
    /* keep the local snippet even if persist lags */
  });
  return title;
}

export function resolveFirstTurnTitle({
  parentId,
  currentTitle,
  firstMessage,
}: {
  parentId?: string | null;
  currentTitle?: string | null;
  firstMessage?: string | null;
}): string | null {
  if (parentId !== Constants.NO_PARENT || !isUnnamedConvoTitle(currentTitle)) {
    return null;
  }
  const snippet = titleFromFirstMessage(firstMessage ?? '');
  return snippet || null;
}

export function persistConvoTitle(
  conversationId: string | null | undefined,
  title: string | null | undefined,
): void {
  if (!conversationId || conversationId === Constants.NEW_CONVO || !hasRealConvoTitle(title)) {
    return;
  }
  void dataService
    .updateConversation({ conversationId, title })
    .catch(() => {
      /* local snippet still shows */
    });
}

type OptimisticConvo = {
  conversationId?: string | null;
  title?: string | null;
};

export function backfillOptimisticConvoTitle<C extends OptimisticConvo>({
  conversationId,
  optimisticConversation,
  firstMessage,
  isTemporary,
  setConversation,
}: {
  conversationId: string;
  optimisticConversation: C;
  firstMessage?: string | null;
  isTemporary?: boolean;
  setConversation?: (updater: (prev: C | null) => C | null) => void;
}): string | null {
  const named = persistFirstMessageTitle({
    conversationId,
    currentTitle: optimisticConversation.title,
    firstMessage,
    isTemporary,
    updateTitle: (id, title) => dataService.updateConversation({ conversationId: id, title }),
  });
  if (!named) {
    return null;
  }
  optimisticConversation.title = named;
  setConversation?.((prev) => {
    if (
      !prev ||
      (prev.conversationId &&
        prev.conversationId !== conversationId &&
        prev.conversationId !== Constants.NEW_CONVO)
    ) {
      return prev;
    }
    return { ...prev, conversationId, title: named } as C;
  });
  return named;
}

export function withOptimisticConvoTitle<
  T extends { conversation: { title?: string | null } },
>(hydrated: T, named: string | null): T {
  if (!named) {
    return hydrated;
  }
  return {
    ...hydrated,
    conversation: { ...hydrated.conversation, title: named },
  } as T;
}
