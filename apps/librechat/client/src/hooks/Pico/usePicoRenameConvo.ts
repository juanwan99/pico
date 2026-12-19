import { useCallback } from 'react';
import { useSetRecoilState } from 'recoil';
import { useUpdateConversationMutation } from '~/data-provider';
import store from '~/store';

/**
 * Rename a conversation from the header or the sidebar (#1815). The update
 * mutation only refreshes the query caches the sidebar reads; the header reads
 * the open conversation's atom, so when the renamed conversation is the one on
 * screen its title is replaced there too — the same three places the first-turn
 * title write updates (`saveFirstTurnTitle`). Errors propagate to the caller.
 */
export default function usePicoRenameConvo() {
  const { mutateAsync } = useUpdateConversationMutation('');
  const setConversation = useSetRecoilState(store.conversationByIndex(0));

  return useCallback(
    async (conversationId: string, title: string) => {
      const updated = await mutateAsync({ conversationId, title });
      setConversation((prev) =>
        prev?.conversationId === conversationId ? { ...prev, title: updated.title } : prev,
      );
      return updated;
    },
    [mutateAsync, setConversation],
  );
}
