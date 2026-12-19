import { useEffect } from 'react';
import { QueryKeys } from 'librechat-data-provider';
import { useQueryClient } from '@tanstack/react-query';
import { PicoHttpError, syncPicoTaskConversations } from '~/data-provider/pico/api';
import { getPicoModelMode } from '~/utils/picoModelPref';

export function useSyncPicoTaskConversations() {
  const queryClient = useQueryClient();
  useEffect(() => {
    let cancelled = false;
    // Leaving the page cancels these requests; that is not a failed sync (#1819).
    const inFlight = new Set<AbortController>();
    const sync = async () => {
      const call = new AbortController();
      inFlight.add(call);
      const { created } = await syncPicoTaskConversations(getPicoModelMode(), call.signal)
        .catch((error: unknown) => {
          if (call.signal.aborted) {
            return { created: 0 };
          }
          console.error('Pico task conversation sync failed', error);
          window.__lcRumPush?.('pico-task-conversation-sync-error');
          return { created: error instanceof PicoHttpError ? error.created : 0 };
        })
        .finally(() => inFlight.delete(call));
      if (!cancelled && created > 0) {
        await queryClient.cancelQueries([QueryKeys.allConversations]);
        if (!cancelled) {
          await queryClient.invalidateQueries([QueryKeys.allConversations]);
        }
      }
    };
    const leave = () => inFlight.forEach((call) => call.abort());
    void sync();
    window.addEventListener('focus', sync);
    window.addEventListener('pagehide', leave);
    return () => {
      cancelled = true;
      window.removeEventListener('focus', sync);
      window.removeEventListener('pagehide', leave);
    };
  }, [queryClient]);
}
