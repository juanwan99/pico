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

// The client maps the API's ~/ imports to client/src. Supply the unused server
// dependencies here so the cache receives the real getEndpointsConfig result.
jest.mock('../../../app/service', () => ({}), { virtual: true });
jest.mock('../../../app/config', () => ({}), { virtual: true });
jest.mock('../../../endpoints/custom', () => ({}), { virtual: true });
const { createEndpointsConfigService } = jest.requireActual(
  '../../../../../packages/api/src/endpoints/config/endpoints',
);

jest.mock('~/hooks/AuthContext', () => ({ useAuthContext: () => ({ isAuthenticated: true }) }));
jest.mock('~/Providers', () => ({ useLiveAnnouncer: () => ({ announcePolite: jest.fn() }) }));
let mockStream: EventTarget;
jest.mock('sse.js', () => ({
  SSE: jest.fn(() => Object.assign(mockStream, { stream: jest.fn(), close: jest.fn() })),
}));

describe.each([
  ['final', 'openAI'],
  ['final', 'assistants'],
  ['resumable', 'openAI'],
  ['resumable', 'agents'],
])('%s first turn on %s', (mode, endpoint) => {
  it.each([
    { titleConvo: false, isTemporary: false, requests: 0 },
    { titleConvo: true, isTemporary: false, requests: 1 },
    { titleConvo: undefined, isTemporary: false, requests: 1 },
    { titleConvo: true, isTemporary: true, requests: 0 },
  ])(
    'titleConvo=$titleConvo, temporary=$isTemporary',
    async ({ titleConvo, isTemporary, requests }) => {
      const conversationId = `${mode}-${endpoint}-${titleConvo}-${isTemporary}`;
      mockStream = new EventTarget();
      const client = new QueryClient();
      const agent = endpoint === 'agents' ? { id: 'agent_saved', provider: 'openAI' } : undefined;
      if (agent) {
        client.setQueryData([QueryKeys.agent, agent.id], agent);
      }
      const provider = agent?.provider ?? endpoint;
      const { getEndpointsConfig } = createEndpointsConfigService({
        getAppConfig: jest.fn(),
        loadDefaultEndpointsConfig: async () => ({
          [endpoint]: { userProvide: false },
          [provider]: { userProvide: false },
        }),
        loadCustomEndpointsConfig: jest.fn(),
      });
      const endpoints = { [provider]: titleConvo === undefined ? {} : { titleConvo } };
      const response = await getEndpointsConfig({ config: { endpoints } });
      client.setQueryData([QueryKeys.endpoints], response);
      client.setQueryData(startupConfigKey(false), { balance: { enabled: false } });
      client.setQueryData([QueryKeys.activeJobs], { activeJobIds: [] });
      const sidebar = [QueryKeys.allConversations];
      client.setQueryData(sidebar, { pages: [{ conversations: [] }], pageParams: [] });
      const get = jest.spyOn(request, 'get').mockResolvedValue({ title: '生成的标题' });
      jest.spyOn(request, 'post').mockResolvedValue({ streamId: conversationId });
      const submission = {
        conversation: { conversationId: null, endpoint, agent_id: agent?.id },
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
