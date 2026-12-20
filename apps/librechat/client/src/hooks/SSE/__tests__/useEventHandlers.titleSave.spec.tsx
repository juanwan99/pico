import { RecoilRoot } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { act, fireEvent, renderHook, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Constants, QueryKeys, request } from 'librechat-data-provider';
import type { EventSubmission, TConversation } from 'librechat-data-provider';
import { findConversationInInfinite } from '~/utils';
import ChatTitleEditor from '~/components/Chat/ChatTitleEditor';
import Convo from '~/components/Conversations/Convo';
import { usePicoChatViewState } from '~/hooks/Pico/usePicoChatViewState';
import useEventHandlers from '../useEventHandlers';

jest.mock('~/components/Conversations/ConvoOptions', () => ({ ConvoOptions: () => null }));
jest.mock('~/components/Conversations/ConversationEndpointIcon', () => () => null);
jest.mock('~/hooks', () => ({
  useNavigateToConvo: () => ({}),
  useLocalize: () => (key: string) => key,
  useShiftKey: () => false,
}));
jest.mock('~/hooks/Pico/usePicoTaskLedger', () => ({
  usePicoTaskLedger: () => ({ task: { title: '课时计划原名' }, events: [], artifacts: [] }),
  processStepLines: () => [],
}));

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
    let displayed: TConversation | undefined;
    const { result, rerender } = renderHook(() => useEventHandlers(helpers), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>
          <RecoilRoot>
            <MemoryRouter>
              {children}
              {displayed && (
                <>
                  <ChatTitleEditor conversationId={displayed.conversationId} title={displayed.title} />
                  <Convo conversation={displayed} retainView={jest.fn()} toggleNav={jest.fn()} />
                </>
              )}
            </MemoryRouter>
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
    const show = (conversation: TConversation) => {
      displayed = conversation;
      rerender();
    };
    return { state, sidebarTitle, cachedTitle, client, show };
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

  it('keeps the task name in the result panel after a failed title write', async () => {
    jest.spyOn(request, 'post').mockRejectedValue(new Error('502 Bad Gateway'));
    const { state } = await runCreated();
    const { result } = renderHook(() =>
      usePicoChatViewState({ conversationId, isSubmitting: false, chatHelpers: state }),
    );
    const { taskTitle, ledger } = result.current;
    expect(taskTitle || ledger.task?.title).toBe('课时计划原名');
  });

  it('shows the placeholder only for the failed chat after switching away and back', async () => {
    jest.spyOn(request, 'post').mockRejectedValue(new Error('502 Bad Gateway'));
    const { state, show } = await runCreated();
    show(state.conversation);
    expect(screen.getByTestId('chat-title')).toHaveTextContent('未命名');
    expect(screen.getByTestId('convo-title')).toHaveTextContent('未命名');
    show({ ...state.conversation, conversationId: 'other', title: 'New Chat' });
    expect(screen.getByTestId('chat-title')).toHaveTextContent('新对话');
    expect(screen.getByTestId('convo-title')).toHaveTextContent('New Chat');
    show({ ...state.conversation, title: 'New Chat' });
    expect(screen.getByTestId('chat-title')).toHaveTextContent('未命名');
    expect(screen.getByTestId('convo-title')).toHaveTextContent('未命名');
  });

  it.each(['chat-title', 'convo-title'])('edits the real title from %s', async (id) => {
    jest.spyOn(request, 'post').mockRejectedValue(new Error('502 Bad Gateway'));
    const { state, show } = await runCreated();
    const edit = id === 'chat-title' ? fireEvent.click : fireEvent.doubleClick;
    show(state.conversation);
    edit(screen.getByTestId(id));
    expect(screen.getByRole('textbox')).toHaveValue('');
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' });
    show({ ...state.conversation, title: '未命名' });
    edit(screen.getByTestId(id));
    expect(screen.getByRole('textbox')).toHaveValue('未命名');
  });

  it('discards the header draft of a failed chat when another chat loads', async () => {
    const post = jest
      .spyOn(request, 'post')
      .mockRejectedValueOnce(new Error('502 Bad Gateway'))
      .mockResolvedValue({});
    const { state, show } = await runCreated();
    show(state.conversation);
    expect(screen.getByTestId('chat-title')).toHaveTextContent('未命名');
    fireEvent.click(screen.getByTestId('chat-title'));
    const input = screen.getByTestId('chat-title-input');
    fireEvent.change(input, { target: { value: '三班新草稿' } });
    expect(input).toHaveFocus();

    show({ ...state.conversation, conversationId: 'other', title: '四班作业' });
    await act(async () => input.blur());
    expect(updates(post)).toHaveLength(1);
    expect(screen.getByTestId('chat-title')).toHaveTextContent('四班作业');
    fireEvent.click(screen.getByTestId('chat-title'));
    expect(screen.getByTestId('chat-title-input')).toHaveValue('四班作业');
  });

  it.each(['', '三班新草稿'])(
    'submits only a manual header draft "%s" on blur after the first write fails',
    async (draft) => {
      let fail!: (error: Error) => void;
      const post = jest
        .spyOn(request, 'post')
        .mockImplementationOnce(() => new Promise((_resolve, reject) => (fail = reject)))
        .mockResolvedValue({ conversationId, title: draft });
      const { state, show } = await runCreated();
      show(state.conversation);
      fireEvent.click(screen.getByTestId('chat-title'));
      const input = screen.getByTestId('chat-title-input');
      expect(input).toHaveValue('写课时计划');
      if (draft) {
        fireEvent.change(input, { target: { value: draft } });
      }
      await act(async () => fail(new Error('502 Bad Gateway')));
      show(state.conversation);
      expect(input).toHaveFocus();
      const valueBeforeBlur = (input as HTMLInputElement).value;
      await act(async () => input.blur());
      expect(updates(post)).toHaveLength(draft ? 2 : 1);
      expect(valueBeforeBlur).toBe(draft);
      if (draft) {
        expect(updates(post)[1][1]).toEqual({ arg: { conversationId, title: draft } });
      }
    },
  );

  it.each(['写课时计划', '四班作业'])(
    'discards the sidebar draft when the same row switches to another chat titled %s',
    async (title) => {
      const post = jest.spyOn(request, 'post').mockResolvedValue({});
      const { state, show } = await runCreated();
      post.mockClear();
      show(state.conversation);
      fireEvent.doubleClick(screen.getByTestId('convo-title'));
      fireEvent.change(screen.getByRole('textbox'), { target: { value: '三班新草稿' } });
      expect(screen.getByRole('textbox')).toHaveValue('三班新草稿');

      // Archiving the row above moves the next chat into this virtualized row.
      show({ ...state.conversation, conversationId: 'other', title });
      expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'com_ui_save' })).not.toBeInTheDocument();
      const nextTitle = screen.getByTestId('convo-title');
      expect(nextTitle).toHaveTextContent(title);
      fireEvent.doubleClick(nextTitle);
      expect(screen.getByRole('textbox')).toHaveValue(title);
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'com_ui_save' }));
      });
      expect(updates(post)).toHaveLength(0);
    },
  );

  it.each([
    ['三班新草稿', '三班新草稿'],
    ['写课时计划', ''],
  ])('syncs a failed first title only if the sidebar draft %s is untouched', async (draft, expected) => {
    let fail!: (error: Error) => void;
    jest.spyOn(request, 'post').mockImplementation(
      () => new Promise((_resolve, reject) => (fail = reject)),
    );
    const { state, show } = await runCreated();
    show(state.conversation);
    fireEvent.doubleClick(screen.getByTestId('convo-title'));
    const input = screen.getByRole('textbox');
    expect(input).toHaveValue('写课时计划');
    fireEvent.change(input, { target: { value: draft } });
    await act(async () => fail(new Error('502 Bad Gateway')));
    show(state.conversation);
    expect(screen.getByTestId('chat-title')).toHaveTextContent('未命名');
    expect(screen.getByRole('textbox')).toHaveValue(expected);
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

  it.each(['三班课时计划', '未命名'])('keeps the manual name %s when a pending write fails', async (title) => {
    let fail: (error: Error) => void = () => undefined;
    const post = jest
      .spyOn(request, 'post')
      .mockImplementation(() => new Promise((_resolve, reject) => (fail = reject)));
    const { state, sidebarTitle, cachedTitle, client } = await runCreated();
    await waitFor(() => expect(updates(post)).toHaveLength(1));
    const renamed = <C extends object>(c: C) => ({ ...c, title });
    client.setQueryData(cached, renamed);
    client.setQueryData(sidebar, (data: { pages: { conversations: TConversation[] }[] }) => ({
      ...data,
      pages: data.pages.map((page) => ({ ...page, conversations: page.conversations.map(renamed) })),
    }));
    state.conversation = renamed(state.conversation);
    await act(async () => fail(new Error('502 Bad Gateway')));
    expect(sidebarTitle()).toBe(title);
    expect(cachedTitle()).toBe(title);
    expect(state.conversation.title).toBe(title);
    expect(mockShowToast).not.toHaveBeenCalled();
  });
});
