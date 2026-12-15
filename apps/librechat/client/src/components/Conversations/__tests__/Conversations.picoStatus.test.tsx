import React, { createRef } from 'react';
import { act, render } from '@testing-library/react';
import '@testing-library/jest-dom';
import { RecoilRoot, useSetRecoilState } from 'recoil';
import type { List } from 'react-virtualized';
import Conversations from '../Conversations';
import store from '~/store';

const mockStatusMapHook = jest.fn((..._args: unknown[]) => ({
  statusByConversationId: {},
}));

jest.mock('react-virtualized', () => {
  const actual = jest.requireActual('react-virtualized');
  return {
    ...actual,
    CellMeasurer: ({
      children,
    }: {
      children: (opts: { registerChild: () => void }) => React.ReactNode;
    }) => children({ registerChild: () => {} }),
    List: () => <div data-testid="virtual-list" />,
  };
});

jest.mock('~/store', () => {
  const { atom, atomFamily } = jest.requireActual('recoil');
  return {
    __esModule: true,
    default: {
      search: atom({ key: 'test-pico-status-search', default: { query: '' } }),
      conversationByIndex: atomFamily({
        key: 'test-pico-status-convo-by-index',
        default: null,
      }),
      anySubmittingSelector: atom({ key: 'test-pico-status-submitting', default: false }),
    },
  };
});

jest.mock('~/hooks', () => ({
  useFavorites: () => ({ favorites: [], isLoading: false }),
  useLocalize: () => (key: string) => key,
  useShowMarketplace: () => false,
  useNewConvo: () => ({ newConversation: jest.fn() }),
  useElementSize: () => ({ ref: jest.fn(), width: 300, height: 600 }),
  TranslationKeys: {},
}));

jest.mock('~/hooks/Pico/usePicoConversationStatusMap', () => ({
  usePicoConversationStatusMap: (...args: unknown[]) => mockStatusMapHook(...args),
}));

jest.mock('@tanstack/react-query', () => ({
  useQueryClient: () => ({ invalidateQueries: jest.fn() }),
}));

jest.mock('@librechat/client', () => ({
  Spinner: () => <div data-testid="spinner" />,
  useMediaQuery: () => false,
  TooltipAnchor: ({ render }: { render: React.ReactNode }) => render,
  NewChatIcon: () => <svg />,
}));

jest.mock('~/data-provider', () => ({
  useActiveJobs: () => ({ data: undefined }),
}));

jest.mock('~/utils', () => ({
  groupConversationsByDate: () => [],
  clearMessagesCache: jest.fn(),
  cn: (...args: unknown[]) => args.filter(Boolean).join(' '),
}));

jest.mock('~/components/Nav/Favorites/FavoritesList', () => () => null);

jest.mock('../Convo', () => ({
  __esModule: true,
  default: () => <div data-testid="convo" />,
}));

describe('Conversations – sidebar status follows a stream in this window (pico#1328)', () => {
  it('hands the submitting flag to the Pico status map as it flips', () => {
    let setSubmitting: (value: boolean) => void = () => undefined;
    const Setter = () => {
      setSubmitting = useSetRecoilState(store.anySubmittingSelector);
      return null;
    };
    mockStatusMapHook.mockClear();
    render(
      <RecoilRoot>
        <Setter />
        <Conversations
          conversations={[]}
          moveToTop={jest.fn()}
          toggleNav={jest.fn()}
          containerRef={createRef<List>()}
          loadMoreConversations={jest.fn()}
          isLoading={false}
          isSearchLoading={false}
          isChatsExpanded={true}
          setIsChatsExpanded={jest.fn()}
        />
      </RecoilRoot>,
    );
    expect(mockStatusMapHook).toHaveBeenLastCalledWith(true, false);
    act(() => setSubmitting(true));
    expect(mockStatusMapHook).toHaveBeenLastCalledWith(true, true);
    act(() => setSubmitting(false));
    expect(mockStatusMapHook).toHaveBeenLastCalledWith(true, false);
  });
});
