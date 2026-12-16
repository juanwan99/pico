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

  afterEach(() => client.clear());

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
    expect(mockSync).toHaveBeenCalledWith('deep');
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

  it('invalidates conversations created before a focus sync failed while mounted', async () => {
    jest.spyOn(console, 'error').mockImplementation(() => undefined);
    mount();
    mockSync.mockRejectedValueOnce(new PicoHttpError('partial', 2));
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
    });
    expectInvalidated();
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
