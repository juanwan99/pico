import { RecoilRoot } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Constants, QueryKeys, request } from 'librechat-data-provider';
import type { EventSubmission, TConversation } from 'librechat-data-provider';
import { findConversationInInfinite } from '~/utils';
import useEventHandlers from '../useEventHandlers';

const mockShowToast = jest.fn();
jest.mock('@librechat/client', () => ({
  ...jest.requireActual('@librechat/client'),
  useToastContext: () => ({ showToast: mockShowToast }),
}));
jest.mock('~/hooks/AuthContext', () => ({ useAuthContext: () => ({ isAuthenticated: true }) }));
jest.mock('~/Providers', () => ({ useLiveAnnouncer: () => ({ announcePolite: jest.fn() }) }));

/** First-turn title write-back (#1799): written once per chat (the resumable stream may
 *  write it before created); a failed write rolls the local name back and says so, unless
 *  the chat got another name meanwhile. */
describe('first-turn title write-back', () => {
  const conversationId = 'c-title';
  const sidebar = [QueryKeys.allConversations];
  const cached = [QueryKeys.conversation, conversationId];

  const runCreated = async ({ early = false } = {}) => {
    const client = new QueryClient();
    client.setQueryData(sidebar, { pages: [{ conversations: [] }], pageParams: [] });
    // The resumable stream caches the chat with the snippet title as soon as it exists.
    client.setQueryData(cached, { conversationId, title: '写课时计划' });
    const submission = {
      conversation: { conversationId: null, endpoint: 'openAI' },
      endpointOption: { endpoint: 'openAI' },
      userMessage: { messageId: 'u', parentMessageId: Constants.NO_PARENT, text: '写课时计划' },
      initialResponse: { messageId: 'a', text: '' },
      messages: [],
      isTemporary: false,
    } as unknown as EventSubmission;
    // The resumable stream also names the open chat before created (it writes early).
    const state = {
      conversation: (early
        ? { ...submission.conversation, conversationId, title: '写课时计划' }
        : submission.conversation) as TConversation,
    };
    const helpers = {
      setConversation: jest.fn((update) => {
        state.conversation = update(state.conversation);
      }),
      getMessages: () => [submission.userMessage],
      setMessages: jest.fn(),
      setIsSubmitting: jest.fn(),
      setCompleted: jest.fn(),
      setShowStopButton: jest.fn(),
    };
    const { result } = renderHook(() => useEventHandlers(helpers), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>
          <RecoilRoot>
            <MemoryRouter>{children}</MemoryRouter>
          </RecoilRoot>
        </QueryClientProvider>
      ),
    });
    if (early) {
      await act(async () => result.current.saveFirstTurnTitle(conversationId, '写课时计划'));
    }
    const requestMessage = { ...submission.userMessage, conversationId };
    await act(async () => {
      result.current.createdHandler(
        {
          conversation: { ...state.conversation, conversationId },
          requestMessage,
          responseMessage: submission.initialResponse,
        } as never,
        { ...submission, userMessage: requestMessage },
      );
    });
    const sidebarTitle = () =>
      findConversationInInfinite(client.getQueryData(sidebar), conversationId)?.title;
    const cachedTitle = () => client.getQueryData<TConversation>(cached)?.title;
    return { state, sidebarTitle, cachedTitle, client };
  };

  const updates = (post: jest.SpyInstance) =>
    post.mock.calls.filter(([path]) => path === '/api/convos/update');

  beforeEach(() => {
    mockShowToast.mockReset();
    jest.restoreAllMocks();
  });

  it('keeps the snippet title and writes it once when the write succeeds', async () => {
    const post = jest.spyOn(request, 'post').mockResolvedValue({});
    const { state, sidebarTitle } = await runCreated();
    await waitFor(() => expect(updates(post)).toHaveLength(1));
    expect(updates(post)[0][1]).toEqual({ arg: { conversationId, title: '写课时计划' } });
    expect(sidebarTitle()).toBe('写课时计划');
    expect(state.conversation.title).toBe('写课时计划');
    expect(mockShowToast).not.toHaveBeenCalled();
  });

  it('does not write again on created when the stream already wrote the title', async () => {
    const post = jest.spyOn(request, 'post').mockResolvedValue({});
    const { state } = await runCreated({ early: true });
    await waitFor(() => expect(state.conversation.title).toBe('写课时计划'));
    expect(updates(post)).toHaveLength(1);
    expect(mockShowToast).not.toHaveBeenCalled();
  });

  it('rolls the local title back to unnamed and says so when the write fails', async () => {
    const post = jest.spyOn(request, 'post').mockRejectedValue(new Error('502 Bad Gateway'));
    const { state, sidebarTitle, cachedTitle } = await runCreated();
    await waitFor(() =>
      expect(mockShowToast).toHaveBeenCalledWith({
        message: '对话标题没存上，已改回未命名，可点标题重新命名',
        status: 'error',
      }),
    );
    expect(updates(post)).toHaveLength(1);
    expect(sidebarTitle()).toBe('New Chat');
    expect(state.conversation.title).toBe('New Chat');
    // The next turn reads its title from this cache: it must not bring the snippet back.
    expect(cachedTitle()).toBe('New Chat');
  });

  it('stays unnamed when the early write fails before created', async () => {
    const post = jest.spyOn(request, 'post').mockRejectedValue(new Error('502 Bad Gateway'));
    const { state, sidebarTitle, cachedTitle } = await runCreated({ early: true });
    expect(mockShowToast).toHaveBeenCalledWith({
      message: '对话标题没存上，已改回未命名，可点标题重新命名',
      status: 'error',
    });
    // created comes after the failure: it must not bring the unsaved snippet back.
    expect(state.conversation.title).toBe('New Chat');
    expect(sidebarTitle()).toBe('New Chat');
    expect(cachedTitle()).toBe('New Chat');
    expect(updates(post)).toHaveLength(1);
  });

  it('keeps a name given while the write was pending and says nothing when it then fails', async () => {
    let fail: (error: Error) => void = () => undefined;
    const post = jest
      .spyOn(request, 'post')
      .mockImplementation(() => new Promise((_resolve, reject) => (fail = reject)));
    const { state, sidebarTitle, cachedTitle, client } = await runCreated();
    await waitFor(() => expect(updates(post)).toHaveLength(1));
    const renamed = <C extends object>(c: C) => ({ ...c, title: '三班课时计划' });
    client.setQueryData(cached, renamed);
    client.setQueryData(sidebar, (data: { pages: { conversations: TConversation[] }[] }) => ({
      ...data,
      pages: data.pages.map((page) => ({ ...page, conversations: page.conversations.map(renamed) })),
    }));
    state.conversation = renamed(state.conversation);
    await act(async () => fail(new Error('502 Bad Gateway')));
    expect(sidebarTitle()).toBe('三班课时计划');
    expect(cachedTitle()).toBe('三班课时计划');
    expect(state.conversation.title).toBe('三班课时计划');
    expect(mockShowToast).not.toHaveBeenCalled();
  });
});
