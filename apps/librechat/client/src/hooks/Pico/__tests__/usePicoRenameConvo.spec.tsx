import React from 'react';
import { RecoilRoot, useRecoilValue } from 'recoil';
import { act, renderHook } from '@testing-library/react';
import type { TConversation } from 'librechat-data-provider';
import usePicoRenameConvo from '../usePicoRenameConvo';
import store from '~/store';

const mockMutateAsync = jest.fn();

jest.mock('~/data-provider', () => ({
  useUpdateConversationMutation: () => ({ mutateAsync: mockMutateAsync }),
}));

function mount(open: Partial<TConversation>) {
  return renderHook(
    () => ({
      rename: usePicoRenameConvo(),
      open: useRecoilValue(store.conversationByIndex(0)),
    }),
    {
      wrapper: ({ children }) => (
        <RecoilRoot
          initializeState={({ set }) => set(store.conversationByIndex(0), open as TConversation)}
        >
          {children}
        </RecoilRoot>
      ),
    },
  );
}

describe('usePicoRenameConvo', () => {
  beforeEach(() => {
    mockMutateAsync.mockReset();
    mockMutateAsync.mockImplementation(
      async (payload: { conversationId: string; title: string }) => payload,
    );
  });

  it('renames the open conversation in place', async () => {
    const { result } = mount({
      conversationId: 'c1',
      title: '旧名',
      endpoint: 'pico',
    } as Partial<TConversation>);
    await act(() => result.current.rename('c1', '新名'));
    expect(mockMutateAsync).toHaveBeenCalledWith({ conversationId: 'c1', title: '新名' });
    expect(result.current.open).toEqual({ conversationId: 'c1', title: '新名', endpoint: 'pico' });
  });

  it('leaves the open conversation alone when another one is renamed', async () => {
    const { result } = mount({ conversationId: 'c1', title: '旧名' });
    await act(() => result.current.rename('c2', '别的'));
    expect(result.current.open).toEqual({ conversationId: 'c1', title: '旧名' });
  });

  it('rejects and changes nothing when the save fails', async () => {
    mockMutateAsync.mockRejectedValueOnce(new Error('500'));
    const { result } = mount({ conversationId: 'c1', title: '旧名' });
    await expect(act(() => result.current.rename('c1', '新名'))).rejects.toThrow('500');
    expect(result.current.open).toEqual({ conversationId: 'c1', title: '旧名' });
  });
});
