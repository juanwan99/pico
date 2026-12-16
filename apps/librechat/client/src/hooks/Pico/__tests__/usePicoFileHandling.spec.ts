import { act, renderHook } from '@testing-library/react';
import { Constants, EModelEndpoint, EToolResources } from 'librechat-data-provider';
import { useFileHandlingNoChatContext } from '~/hooks/Files/useFileHandling';
import useFileUploadRouter from '~/hooks/Files/useFileUploadRouter';
import { peekPendingConvoId } from '~/utils/picoPendingConvo';

const mockMutate = jest.fn();
const mockState = {
  files: new Map(),
  setFiles: jest.fn(),
  conversation: {
    conversationId: Constants.NEW_CONVO,
    endpoint: null,
    title: 'New Chat',
    createdAt: '2026-12-15',
    updatedAt: '2026-12-15',
  },
};
let mockTemporary = false;

jest.mock('~/Providers/ChatContext', () => ({ useChatContext: () => mockState }));
jest.mock('@librechat/client', () => ({ useToastContext: () => ({ showToast: jest.fn() }) }));
jest.mock('@tanstack/react-query', () => ({ useQueryClient: () => ({}) }));
jest.mock('~/data-provider', () => ({
  useGetFileConfig: () => ({ data: null }),
  useUploadFileMutation: () => ({ mutate: mockMutate }),
}));
jest.mock('recoil', () => ({
  useRecoilValue: (key: string) => (key === 'temporary' ? mockTemporary : mockState.conversation),
  useSetRecoilState: () => jest.fn(),
}));
jest.mock('~/store', () => ({
  __esModule: true,
  default: { isTemporary: 'temporary', conversationByIndex: () => 'conversation' },
  ephemeralAgentByConvoId: jest.fn(),
}));
jest.mock('~/hooks/useLocalize', () => () => (key: string) => key);
jest.mock('~/hooks/Files/useDelayedUploadToast', () => ({
  useDelayedUploadToast: () => ({ startUploadTimer: jest.fn() }),
}));
jest.mock('~/hooks/Files/useClientResize', () => () => ({}));
jest.mock('~/utils', () => ({ validateFiles: () => true, cachePreview: jest.fn() }));

describe('Pico attachment uploads', () => {
  beforeEach(() => {
    sessionStorage.clear();
    mockTemporary = false;
    global.URL.createObjectURL = jest.fn(() => 'blob:preview');
  });

  const file = (name: string) => new File(['notes'], name, { type: 'text/plain' });
  const form = (index: number): FormData => mockMutate.mock.calls[index][0];

  it('shares the first pending id across paste/drop, the picker and a batch before endpoint selection', async () => {
    const { result } = renderHook(() => ({
      route: useFileUploadRouter(),
      picker: useFileHandlingNoChatContext(undefined, mockState),
    }));
    expect(peekPendingConvoId()).toBeNull();
    await act(async () => result.current.route([file('pasted.txt')]));
    const pending = form(0).get('conversationId');
    expect(pending).toMatch(/^pending_.+/);
    expect(peekPendingConvoId()).toBe(pending);

    await act(async () => result.current.picker.handleFiles([file('a.txt'), file('b.txt')]));
    expect(mockMutate).toHaveBeenCalledTimes(3);
    for (const [body] of mockMutate.mock.calls) {
      expect(body.getAll('conversationId')).toEqual([pending]);
      expect(body.getAll('message_file')).toEqual(['true']);
    }
  });

  it('keeps a temporary upload separate from an existing draft and uses the real id after send', async () => {
    const { result, rerender } = renderHook(
      (conversationId: string) =>
        useFileHandlingNoChatContext(undefined, {
          ...mockState,
          conversation: { ...mockState.conversation, conversationId },
        }),
      { initialProps: Constants.NEW_CONVO as string },
    );
    await act(async () => result.current.handleFiles([file('first.txt')]));
    const pending = peekPendingConvoId();
    expect(pending).toMatch(/^pending_.+/);
    mockTemporary = true;
    rerender(Constants.NEW_CONVO);
    await act(async () => result.current.handleFiles([file('private.txt')]));
    expect(form(1).get('isTemporary')).toBe('true');
    expect(form(1).has('conversationId')).toBe(false);
    expect(peekPendingConvoId()).toBe(pending);

    mockTemporary = false;
    rerender('saved-chat');
    await act(async () => result.current.handleFiles([file('next.txt')]));
    expect(form(2).getAll('conversationId')).toEqual(['saved-chat']);
  });

  it('marks agent message files even over an assistants conversation, excluding tool uploads', async () => {
    const { result } = renderHook(() =>
      useFileHandlingNoChatContext(
        { endpointOverride: EModelEndpoint.agents, additionalMetadata: { agent_id: 'agent-1' } },
        {
          ...mockState,
          conversation: { ...mockState.conversation, endpoint: EModelEndpoint.assistants },
        },
      ),
    );
    await act(async () => result.current.handleFiles([file('message.txt')]));
    expect(form(0).get('agent_id')).toBe('agent-1');
    expect(form(0).getAll('message_file')).toEqual(['true']);
    expect(form(0).has('conversationId')).toBe(false);
    await act(async () =>
      result.current.handleFiles([file('tool.txt')], EToolResources.file_search),
    );
    expect(form(1).has('message_file')).toBe(false);
    expect(form(1).get('tool_resource')).toBe(EToolResources.file_search);
  });
});
