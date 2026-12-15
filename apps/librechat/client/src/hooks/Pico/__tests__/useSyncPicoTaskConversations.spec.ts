import React from 'react';
import { act, render } from '@testing-library/react';
import '@testing-library/jest-dom';
import { useSyncPicoTaskConversations } from '../useSyncPicoTaskConversations';

const mockSync = jest.fn();
const mockCancelQueries = jest.fn();
const mockInvalidateQueries = jest.fn();
const mockQueryClient = {
  cancelQueries: mockCancelQueries,
  invalidateQueries: mockInvalidateQueries,
};

jest.mock('~/data-provider/pico/api', () => ({
  syncPicoTaskConversations: (...args: unknown[]) => mockSync(...args),
  PicoHttpError: class extends Error { created = 2; },
}));
jest.mock('@tanstack/react-query', () => ({
  useQueryClient: () => mockQueryClient,
}));
jest.mock('~/utils/picoModelPref', () => ({
  getPicoModelMode: () => 'deep',
}));

function Harness() {
  useSyncPicoTaskConversations();
  return React.createElement('div');
}

describe('useSyncPicoTaskConversations', () => {
  beforeEach(() => {
    mockSync.mockReset();
    mockCancelQueries.mockReset();
    mockInvalidateQueries.mockReset();
  });

  it('syncs on mount and focus, invalidating conversations only when created', async () => {
    mockSync.mockResolvedValue({ created: 2 });
    const { unmount } = render(React.createElement(Harness));
    await act(async () => {
      await Promise.resolve();
    });
    expect(mockSync).toHaveBeenCalledWith('deep');
    expect(mockCancelQueries).toHaveBeenCalledWith(['allConversations']);
    expect(mockInvalidateQueries).toHaveBeenCalledWith(['allConversations']);
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
    });
    expect(mockSync).toHaveBeenCalledTimes(2);
    const before = mockSync.mock.calls.length;
    unmount();
    window.dispatchEvent(new Event('focus'));
    expect(mockSync).toHaveBeenCalledTimes(before);
  });

  it('swallows sync failures without invalidating or leaking a rejection on unmount', async () => {
    const error = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    mockSync.mockRejectedValue(new Error('offline'));
    const { unmount } = render(React.createElement(Harness));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(error).toHaveBeenCalled();
    expect(mockInvalidateQueries).not.toHaveBeenCalled();
    unmount();
    error.mockRestore();
  });
});
