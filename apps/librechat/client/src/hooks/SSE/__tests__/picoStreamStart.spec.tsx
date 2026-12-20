import { RecoilRoot, useRecoilValue } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { act, render, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Constants, ErrorTypes, QueryKeys, ViolationTypes, request } from 'librechat-data-provider';
import type { EventSubmission, TMessage } from 'librechat-data-provider';
import type { TResData } from '~/common';
import ChatError from '~/components/Messages/Content/Error';
import translation from '~/locales/zh-Hans/translation.json';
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
  const concurrent = { type: ViolationTypes.CONCURRENT, limit: 2, pendingRequests: 2, score: 1 };

  it.each([
    {
      denial: concurrent,
      copy: 'Only 2 messages at a time. Please allow any other responses to complete before sending another message, or wait one minute.',
    },
    {
      denial: { type: ViolationTypes.TOKEN_BALANCE, balance: 1, promptTokens: 30, tokenCost: 3 },
      copy: '余额不足。余额：1。提示词用量：30。费用：3。',
    },
    {
      denial: { type: ViolationTypes.MESSAGE_LIMIT, max: 12, windowInMinutes: 5, limiter: 'user' },
      copy: 'You hit the message limit. You have a cap of 12 messages per 5 minutes.',
    },
    {
      denial: { type: ViolationTypes.BAN },
      copy: 'Your account has been temporarily banned due to violations of our service.',
    },
    { denial: { type: ErrorTypes.MODERATION }, copy: translation.com_error_moderation },
    { denial: { type: 'unrecognized' }, copy: STREAM_START_FAILURE_TEXT },
  ])('renders the denial from SSE text for $denial.type', async ({ denial, copy }) => {
    const { submission, helpers, wrapper, checkMessages } = setup();
    const text = JSON.stringify(denial);
    const error = { error: true, final: true, text };
    jest.spyOn(request, 'post').mockResolvedValue(
      'event: message\ndata: {"created":true}\n\n' +
        `event: error\ndata: ${JSON.stringify(error)}\n\n`,
    );
    renderHook(() => useResumableSSE(submission, helpers), { wrapper });
    await waitFor(() => expect(helpers.setMessages).toHaveBeenCalled());
    const response = helpers.setMessages.mock.calls[0][0].at(-1);
    const { container } = render(<ChatError text={response.text} />);
    expect(container.textContent).toBe(copy);
    checkMessages(copy === STREAM_START_FAILURE_TEXT ? copy : text, markStreamStartFailedMetadata());
  });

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
    { data: concurrent, status: 429, expected: STREAM_START_FAILURE_TEXT },
    { data: { message: '请求被拒绝' }, expected: '请求被拒绝' },
    { data: { code: 503 }, expected: STREAM_START_FAILURE_TEXT },
    { data: 'event: error\ndata: {"text":"无法启动"}\n\n', expected: '无法启动' },
    { data: 'event: error\ndata: {"code":503}\n\n', expected: STREAM_START_FAILURE_TEXT },
    { data: '请稍后再试', expected: '请稍后再试' },
    { data: undefined, expected: STREAM_START_FAILURE_TEXT },
  ])(
    'writes the same start failure to messages and cache for $data',
    async ({ data, status, expected }) => {
      jest.useFakeTimers();
      const { submission, helpers, wrapper, checkMessages } = setup();
      const network = data === undefined;
      const failure = network
        ? Object.assign(new Error('No response'), { code: 'ERR_NETWORK' })
        : { response: { data, status } };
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
      const response = helpers.setMessages.mock.calls[0][0].at(-1);
      const { container } = render(<ChatError text={response.text} />);
      expect(container.textContent).toBe(expected);
      checkMessages(expected, markStreamStartFailedMetadata());
      expect(result.current).toBe(false);
    },
  );
});
