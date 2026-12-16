import { act, renderHook } from '@testing-library/react';
import { applyPicoUploadForm } from '~/utils/picoUploadForm';
import { ensurePendingConvoId, peekPendingConvoId } from '~/utils/picoPendingConvo';
import useNewConvo from './useNewConvo';

const mockSetFiles = jest.fn();
jest.mock('react-router-dom', () => ({
  useNavigate: () => jest.fn(),
  useSearchParams: () => [new URLSearchParams()],
}));
jest.mock('librechat-data-provider/react-query', () => ({ useGetModelsQuery: () => ({}) }));
jest.mock('recoil', () => ({
  useRecoilState: () => [new Map([['a', { file_id: 'a' }]]), mockSetFiles],
  useRecoilValue: () => false,
  useSetRecoilState: () => jest.fn(),
  useRecoilCallback: () => jest.fn(),
}));
jest.mock('~/store', () => ({
  useClearConvoState: () => jest.fn(),
  useSetConversationAtom: () => ({ setConversation: jest.fn() }),
  filesByIndex: jest.fn(),
  submissionByIndex: jest.fn(),
}));
jest.mock('~/utils', () => ({ getDefaultModelSpec: jest.fn() }));
jest.mock('~/data-provider', () => ({
  useGetStartupConfig: () => ({}),
  useGetEndpointsQuery: () => ({}),
  useDeleteFilesMutation: () => ({ mutateAsync: jest.fn() }),
}));
jest.mock('./Conversations/useGetConversation', () => () => () => ({ conversationId: 'new' }));
jest.mock('./Assistants/useAssistantListMap', () => () => ({}));
jest.mock('./useChatBadges', () => ({ useResetChatBadges: () => jest.fn() }));
jest.mock('./Agents', () => ({ useApplyModelSpecEffects: () => jest.fn() }));
jest.mock('./Audio', () => ({ usePauseGlobalAudio: () => ({ pauseGlobalAudio: jest.fn() }) }));
jest.mock('~/hooks', () => ({ useHasAccess: () => true }));

it.each([true, false])('drops an unsent upload on explicit new chat (temporary=%s)', (isTemporary) => {
  sessionStorage.clear();
  const form = new FormData();
  applyPicoUploadForm(form, {
    isTemporary, isConversationUpload: true, conversationId: 'new', isAssistants: false,
  });
  const { result } = renderHook(() => useNewConvo());
  act(() => result.current.newConversation({ modelsData: {} }));
  expect(peekPendingConvoId()).toBe(form.get('conversationId'));
  act(() => result.current.newConversation());
  expect(mockSetFiles).toHaveBeenCalledWith(new Map());
  expect(peekPendingConvoId()).toBeNull();
  expect(ensurePendingConvoId()).not.toBe(form.get('conversationId'));
});
