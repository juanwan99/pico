import { RecoilRoot, useRecoilValue } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { act, renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Constants, QueryKeys, request } from 'librechat-data-provider';
import type { EventSubmission, TMessage } from 'librechat-data-provider';
import type { TResData } from '~/common';
import { startupConfigKey } from '~/data-provider';
import { markStreamStartFailedMetadata } from '~/utils/messages';
import { STREAM_START_FAILURE_TEXT } from '~/utils/picoSse';
import store from '~/store';
import useEventHandlers from '../useEventHandlers';
import useResumableSSE from '../useResumableSSE';

jest.mock('~/hooks/AuthContext', () => ({ useAuthContext: () => ({ isAuthenticated: true }) }));
jest.mock('~/Providers', () => ({ useLiveAnnouncer: () => ({ announcePolite: jest.fn() }) }));

function setup() {
  const conversationId = 'chat-1';
  const client = new QueryClient();
  client.setQueryData(startupConfigKey(false), { balance: { enabled: false } });
  const submission = {
    conversation: { conversationId, endpoint: 'openAI' },
    endpointOption: { endpoint: 'openAI' },
    userMessage: {
      messageId: 'u',
      conversationId,
      parentMessageId: Constants.NO_PARENT,
      text: '写课时计划',
      isCreatedByUser: true,
    },
    initialResponse: {
      messageId: 'a',
      conversationId,
      parentMessageId: 'u',
      text: '',
      isCreatedByUser: false,
    },
    messages: [],
    isTemporary: false,
  } as EventSubmission;
  const helpers = {
    getMessages: () => [submission.userMessage],
    setMessages: jest.fn(),
    setIsSubmitting: jest.fn(),
    setCompleted: jest.fn(),
    setShowStopButton: jest.fn(),
  };
  const wrapper = ({ children }: React.PropsWithChildren) => (
    <QueryClientProvider client={client}>
      <RecoilRoot>
        <MemoryRouter>{children}</MemoryRouter>
      </RecoilRoot>
    </QueryClientProvider>
  );

  function checkMessages(text: string, metadata: TMessage['metadata']) {
    const response = expect.objectContaining({
      text,
      metadata,
      error: true,
      messageId: 'a',
      parentMessageId: 'u',
    });
    const messages = [submission.userMessage, response];
    expect(helpers.setMessages).toHaveBeenCalledTimes(1);
    expect(helpers.setMessages).toHaveBeenCalledWith(messages);
    expect(client.getQueryData([QueryKeys.messages, conversationId])).toEqual(messages);
    expect(helpers.setIsSubmitting).toHaveBeenLastCalledWith(false);
  }

  return { submission, helpers, wrapper, checkMessages };
}

describe('Pico stream start failures', () => {
  afterEach(() => {
    jest.useRealTimers();
  });

  const text = '{"message":"请求被拒绝"}';
  const marked = markStreamStartFailedMetadata({ source: 'server' });

  it.each([
    { metadata: marked, expected: '请求被拒绝' },
    { metadata: { source: 'server' }, expected: text },
  ])('errorHandler only converts marked errors ($metadata)', ({ metadata, expected }) => {
    const { submission, helpers, wrapper, checkMessages } = setup();
    const { result } = renderHook(() => useEventHandlers(helpers), { wrapper });
    const data = { text, metadata } as unknown as TResData;
    act(() => result.current.errorHandler({ data, submission }));
    checkMessages(expected, metadata);
  });

  it.each([
    { data: { message: '请求被拒绝' }, expected: '请求被拒绝' },
    { data: { code: 503 }, expected: STREAM_START_FAILURE_TEXT },
    { data: 'event: error\ndata: {"text":"无法启动"}\n\n', expected: '无法启动' },
    { data: 'event: error\ndata: {"code":503}\n\n', expected: STREAM_START_FAILURE_TEXT },
    { data: '请稍后再试', expected: '请稍后再试' },
    { data: undefined, expected: STREAM_START_FAILURE_TEXT },
  ])(
    'writes the same start failure to messages and cache for $data',
    async ({ data, expected }) => {
      jest.useFakeTimers();
      const { submission, helpers, wrapper, checkMessages } = setup();
      const network = data === undefined;
      const failure = network
        ? Object.assign(new Error('No response'), { code: 'ERR_NETWORK' })
        : { response: { data } };
      const post = jest.spyOn(request, 'post').mockRejectedValue(failure);
      const { result } = renderHook(
        () => {
          useResumableSSE(submission, helpers);
          return useRecoilValue(store.showStopButtonByIndex(0));
        },
        { wrapper },
      );
      expect(result.current).toBe(true);
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3000);
      });
      expect(post).toHaveBeenCalledTimes(network ? 3 : 1);
      checkMessages(expected, markStreamStartFailedMetadata());
      expect(result.current).toBe(false);
    },
  );
});
