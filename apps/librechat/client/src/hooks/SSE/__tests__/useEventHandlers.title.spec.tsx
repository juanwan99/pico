import { RecoilRoot } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Constants, QueryKeys, request } from 'librechat-data-provider';
import type { EventSubmission, TConversation } from 'librechat-data-provider';
import { startupConfigKey, useTitleGeneration } from '~/data-provider';
import { findConversationInInfinite } from '~/utils';
import useEventHandlers from '../useEventHandlers';
import useResumableSSE from '../useResumableSSE';

jest.mock('~/hooks/AuthContext', () => ({ useAuthContext: () => ({ isAuthenticated: true }) }));
jest.mock('~/Providers', () => ({ useLiveAnnouncer: () => ({ announcePolite: jest.fn() }) }));
let mockStream: EventTarget;
jest.mock('sse.js', () => ({
  SSE: jest.fn(() => Object.assign(mockStream, { stream: jest.fn(), close: jest.fn() })),
}));

describe.each(['final', 'resumable'])('%s first turn', (mode) => {
  it.each([
    { titleConvo: false, isTemporary: false, requests: 0 },
    { titleConvo: true, isTemporary: false, requests: 1 },
    { titleConvo: true, isTemporary: true, requests: 0 },
  ])(
    'titleConvo=$titleConvo, temporary=$isTemporary',
    async ({ titleConvo, isTemporary, requests }) => {
      const conversationId = `${mode}-${titleConvo}-${isTemporary}`;
      const endpoint = mode === 'resumable' ? 'openAI' : 'assistants';
      mockStream = new EventTarget();
      const client = new QueryClient();
      client.setQueryData([QueryKeys.endpoints], { [endpoint]: { titleConvo } });
      client.setQueryData(startupConfigKey(false), { balance: { enabled: false } });
      client.setQueryData([QueryKeys.activeJobs], { activeJobIds: [] });
      const sidebar = [QueryKeys.allConversations];
      client.setQueryData(sidebar, { pages: [{ conversations: [] }], pageParams: [] });
      const get = jest.spyOn(request, 'get').mockResolvedValue({ title: '生成的标题' });
      jest.spyOn(request, 'post').mockResolvedValue({ streamId: conversationId });
      const submission = {
        conversation: { conversationId: null, endpoint },
        endpointOption: { endpoint },
        userMessage: { messageId: 'u', parentMessageId: Constants.NO_PARENT, text: '写课时计划' },
        initialResponse: { messageId: 'a', text: '' },
        messages: [],
        isTemporary,
      } as EventSubmission;
      let conversation = submission.conversation as TConversation;
      const helpers = {
        setConversation: jest.fn((update) => {
          conversation = update(conversation);
        }),
        getMessages: () => [submission.userMessage],
        setMessages: jest.fn(),
        setIsSubmitting: jest.fn(),
        setCompleted: jest.fn(),
        setShowStopButton: jest.fn(),
      };
      const { result } = renderHook(
        () => {
          useTitleGeneration();
          const handlers = useEventHandlers(helpers);
          const stream = useResumableSSE(mode === 'resumable' ? submission : null, helpers);
          return { ...handlers, ...stream };
        },
        {
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>
              <RecoilRoot>
                <MemoryRouter>{children}</MemoryRouter>
              </RecoilRoot>
            </QueryClientProvider>
          ),
        },
      );

      if (mode === 'resumable') {
        await waitFor(() => expect(result.current.streamId).toBe(conversationId));
        const data = JSON.stringify({ final: true, conversation: { conversationId } });
        await act(async () => {
          mockStream.dispatchEvent(new MessageEvent('message', { data }));
        });
        expect(result.current.streamId).toBeNull();
      } else {
        const requestMessage = { ...submission.userMessage, conversationId };
        const data = {
          conversation: { ...conversation, conversationId },
          requestMessage,
          responseMessage: submission.initialResponse,
        };
        await act(async () => {
          result.current.createdHandler(data, { ...submission, userMessage: requestMessage });
          result.current.finalHandler(data, submission);
        });
      }

      const url = `/api/convos/gen_title/${conversationId}`;
      expect(get.mock.calls.filter(([path]) => path === url)).toHaveLength(requests);
      if (!isTemporary) {
        await waitFor(() =>
          expect(
            findConversationInInfinite(client.getQueryData(sidebar), conversationId)?.title,
          ).toBe(requests ? '生成的标题' : '写课时计划'),
        );
      }
    },
  );
});
