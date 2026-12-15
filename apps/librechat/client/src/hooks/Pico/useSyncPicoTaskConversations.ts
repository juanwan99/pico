import { useEffect } from 'react';
import { QueryKeys } from 'librechat-data-provider';
import { useQueryClient } from '@tanstack/react-query';
import { PicoHttpError, syncPicoTaskConversations } from '~/data-provider/pico/api';
import { getPicoModelMode } from '~/utils/picoModelPref';

export function useSyncPicoTaskConversations() {
  const queryClient = useQueryClient();
  useEffect(() => {
    let cancelled = false;
    const sync = async () => {
      const { created } = await syncPicoTaskConversations(getPicoModelMode()).catch(
        (error: unknown) => {
          console.error('Pico task conversation sync failed', error);
          window.__lcRumPush?.('pico-task-conversation-sync-error');
          return { created: error instanceof PicoHttpError ? error.created : 0 };
        },
      );
      if (!cancelled && created > 0) {
        await queryClient.cancelQueries([QueryKeys.allConversations]);
        if (!cancelled) {
          await queryClient.invalidateQueries([QueryKeys.allConversations]);
        }
      }
    };
    void sync();
    window.addEventListener('focus', sync);
    return () => {
      cancelled = true;
      window.removeEventListener('focus', sync);
    };
  }, [queryClient]);
}
