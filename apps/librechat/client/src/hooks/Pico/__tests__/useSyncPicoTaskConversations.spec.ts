import React from 'react';
import { act, renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { QueryKeys } from 'librechat-data-provider';
import { PicoHttpError, syncPicoTaskConversations } from '~/data-provider/pico/api';
import { useSyncPicoTaskConversations } from '../useSyncPicoTaskConversations';

jest.mock('~/data-provider/pico/api', () => ({
  ...jest.requireActual('~/data-provider/pico/api'),
  syncPicoTaskConversations: jest.fn(),
}));
jest.mock('~/utils/picoModelPref', () => ({
  getPicoModelMode: () => 'deep',
}));

const mockSync = jest.mocked(syncPicoTaskConversations);
const queryKey = [QueryKeys.allConversations, { isArchived: false }];

describe('useSyncPicoTaskConversations', () => {
  let client: QueryClient;

  beforeEach(() => {
    client = new QueryClient();
    client.setQueryData(queryKey, { pages: [], pageParams: [] });
    jest.spyOn(client, 'cancelQueries');
    jest.spyOn(client, 'invalidateQueries');
    mockSync.mockReset().mockResolvedValue({ created: 0 });
  });

  afterEach(() => {
    delete window.__lcRumPush;
    client.clear();
  });

  function mount() {
    return renderHook(useSyncPicoTaskConversations, {
      wrapper: ({ children }) => React.createElement(QueryClientProvider, { client }, children),
    });
  }

  function expectUnchanged() {
    expect(client.getQueryState(queryKey)?.isInvalidated).toBe(false);
    expect(client.cancelQueries).not.toHaveBeenCalled();
    expect(client.invalidateQueries).not.toHaveBeenCalled();
  }

  function expectInvalidated() {
    expect(client.cancelQueries).toHaveBeenCalledWith([QueryKeys.allConversations]);
    expect(client.invalidateQueries).toHaveBeenCalledWith([QueryKeys.allConversations]);
    expect(client.getQueryState(queryKey)?.isInvalidated).toBe(true);
  }

  it('invalidates conversations created on mount', async () => {
    mockSync.mockResolvedValueOnce({ created: 2 });
    await act(async () => {
      mount();
    });
    expect(mockSync).toHaveBeenCalledWith('deep', expect.any(AbortSignal));
    expectInvalidated();
  });

  it('only invalidates when focus creates conversations and stops listening on unmount', async () => {
    const { unmount } = mount();
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expectUnchanged();

    mockSync.mockResolvedValueOnce({ created: 2 });
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(mockSync).toHaveBeenCalledTimes(3);
    expectInvalidated();

    unmount();
    window.dispatchEvent(new Event('focus'));
    expect(mockSync).toHaveBeenCalledTimes(3);
  });

  it.each([
    { created: 0, checkList: expectUnchanged },
    { created: 2, checkList: expectInvalidated },
  ])('reports HTTP 500 on focus with created=$created (#1819)', async ({ created, checkList }) => {
    const error = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    const rum = jest.fn();
    window.__lcRumPush = rum;
    const failure = new PicoHttpError('sync failed', created, 500);
    mount();
    mockSync.mockRejectedValueOnce(failure);
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(error).toHaveBeenCalledWith('Pico task conversation sync failed', failure);
    expect(rum).toHaveBeenCalledTimes(1);
    expect(rum).toHaveBeenCalledWith('pico-task-conversation-sync-error');
    checkList();
  });

  it('reports an ordinary focus failure without invalidating or leaking a rejection', async () => {
    const error = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    const offline = new Error('offline');
    mount();
    mockSync.mockRejectedValueOnce(offline);
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(error).toHaveBeenCalledWith('Pico task conversation sync failed', offline);
    expectUnchanged();
  });

  it('cancels the request when the page is left and does not report it as a failure (#1819)', async () => {
    const error = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    const rum = jest.fn();
    window.__lcRumPush = rum;
    let signal: AbortSignal | undefined;
    mockSync.mockImplementationOnce(
      (_model, sent) =>
        new Promise<{ created: number }>((_resolve, reject) => {
          signal = sent;
          sent?.addEventListener('abort', () => reject(new TypeError('Failed to fetch')));
        }),
    );
    mount();
    await act(async () => {
      window.dispatchEvent(new Event('pagehide'));
    });
    expect(signal?.aborted).toBe(true);
    expect(error).not.toHaveBeenCalled();
    expect(rum).not.toHaveBeenCalled();
    expectUnchanged();
  });

  it('still reports a failure that is not caused by leaving the page', async () => {
    const error = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    const rum = jest.fn();
    window.__lcRumPush = rum;
    const offline = new TypeError('Failed to fetch');
    mockSync.mockRejectedValueOnce(offline);
    await act(async () => {
      mount();
    });
    window.dispatchEvent(new Event('pagehide'));
    expect(error).toHaveBeenCalledWith('Pico task conversation sync failed', offline);
    expect(rum).toHaveBeenCalledWith('pico-task-conversation-sync-error');
  });

  it('syncs again after the page comes back from the back-forward cache', async () => {
    mount();
    await act(async () => {
      window.dispatchEvent(new Event('pagehide'));
    });
    mockSync.mockResolvedValueOnce({ created: 1 });
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    const [, sent] = mockSync.mock.calls[1];
    expect(sent?.aborted).toBe(false);
    expectInvalidated();
  });

  it.each([
    { outcome: 'success', error: undefined },
    { outcome: 'failure', error: new Error('offline') },
    { outcome: 'partial failure', error: new PicoHttpError('partial', 2) },
  ])('ignores focus $outcome after unmount', async ({ error }) => {
    jest.spyOn(console, 'error').mockImplementation(() => undefined);
    const { unmount } = mount();
    const pending = Promise.withResolvers<{ created: number }>();
    mockSync.mockReturnValueOnce(pending.promise);
    window.dispatchEvent(new Event('focus'));
    expect(mockSync).toHaveBeenCalledTimes(2);
    expectUnchanged();
    unmount();

    await act(async () => {
      if (error) {
        pending.reject(error);
      } else {
        pending.resolve({ created: 2 });
      }
    });
    expectUnchanged();
  });

  it('skips invalidation if unmounted while cancellation is pending', async () => {
    const pending = Promise.withResolvers<void>();
    jest.mocked(client.cancelQueries).mockReturnValueOnce(pending.promise);
    const { unmount } = mount();
    mockSync.mockResolvedValueOnce({ created: 1 });
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(client.cancelQueries).toHaveBeenCalledWith([QueryKeys.allConversations]);
    unmount();
    await act(async () => pending.resolve());
    expect(client.getQueryState(queryKey)?.isInvalidated).toBe(false);
    expect(client.invalidateQueries).not.toHaveBeenCalled();
  });
});
