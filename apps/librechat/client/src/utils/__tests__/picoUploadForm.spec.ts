import { renderHook, act } from '@testing-library/react';
import { Constants, EModelEndpoint, EToolResources, QueryKeys } from 'librechat-data-provider';

beforeAll(() => {
  global.URL.createObjectURL = jest.fn(() => 'blob:mock-url');
  global.URL.revokeObjectURL = jest.fn();
});

const mockShowToast = jest.fn();
const mockSetFilesLoading = jest.fn();
const mockMutate = jest.fn();
const mockRefetchQueries = jest.fn();
const mockAddFile = jest.fn();
const mockReplaceFile = jest.fn();
const mockUpdateFileById = jest.fn();
const mockDeleteFileById = jest.fn();
const mockClearUploadTimer = jest.fn();

let capturedMutationOpts: {
  onSuccess?: (data: Record<string, unknown>, formData: FormData) => void;
  onError?: (error: unknown, formData: FormData) => void;
} = {};
let mockConversation: Record<string, string | null | undefined> = {};
let mockIsTemporary = false;

jest.mock('~/Providers/ChatContext', () => ({
  useChatContext: jest.fn(() => ({
    files: new Map(),
    setFiles: jest.fn(),
    setFilesLoading: mockSetFilesLoading,
    conversation: mockConversation,
  })),
}));

jest.mock('@librechat/client', () => ({
  useToastContext: jest.fn(() => ({
    showToast: mockShowToast,
  })),
}));

jest.mock('recoil', () => ({
  ...jest.requireActual('recoil'),
  useSetRecoilState: jest.fn(() => jest.fn()),
  useRecoilValue: jest.fn(() => mockIsTemporary),
}));

jest.mock('~/store', () => ({
  __esModule: true,
  default: { isTemporary: { key: 'isTemporary' } },
  ephemeralAgentByConvoId: jest.fn(() => ({ key: 'mock' })),
}));

jest.mock('@tanstack/react-query', () => ({
  useQueryClient: jest.fn(() => ({
    getQueryData: jest.fn(),
    refetchQueries: mockRefetchQueries,
  })),
}));

jest.mock('~/data-provider', () => ({
  useGetFileConfig: jest.fn(() => ({ data: null })),
  useUploadFileMutation: jest.fn((opts: typeof capturedMutationOpts) => {
    capturedMutationOpts = opts;
    return { mutate: mockMutate };
  }),
}));

jest.mock('~/hooks/useLocalize', () => {
  const fn = jest.fn(() => (key: string) => key) as jest.Mock & {
    TranslationKeys: Record<string, never>;
  };
  fn.TranslationKeys = {};
  return { __esModule: true, default: fn, TranslationKeys: {} };
});

jest.mock('~/hooks/Files/useDelayedUploadToast', () => ({
  useDelayedUploadToast: jest.fn(() => ({
    startUploadTimer: jest.fn(),
    clearUploadTimer: mockClearUploadTimer,
  })),
}));

jest.mock('~/hooks/Files/useClientResize', () => ({
  __esModule: true,
  default: jest.fn(() => ({
    resizeImageIfNeeded: jest.fn(async (file: File) => ({ file, resized: false })),
  })),
}));

jest.mock('~/hooks/Files/useUpdateFiles', () => ({
  __esModule: true,
  default: jest.fn(() => ({
    addFile: mockAddFile,
    replaceFile: mockReplaceFile,
    updateFileById: mockUpdateFileById,
    deleteFileById: mockDeleteFileById,
  })),
}));

jest.mock('~/utils', () => ({
  logger: { log: jest.fn() },
  validateFiles: jest.fn(() => true),
  cachePreview: jest.fn(),
  getCachedPreview: jest.fn(() => undefined),
  removePreviewEntry: jest.fn(),
}));

import useFileHandling from '~/hooks/Files/useFileHandling';
import { applyPicoUploadForm, shouldShortCircuitAgentUpload } from '~/utils/picoUploadForm';

describe('picoUploadForm helpers', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it('appends pending_ conversationId for both regular and temporary NEW_CONVO uploads', () => {
    const newChatForm = new FormData();
    applyPicoUploadForm(newChatForm, {
      isConversationUpload: true,
      conversationId: Constants.NEW_CONVO,
      isTemporary: false,
      isAssistants: false,
    });
    expect(String(newChatForm.get('conversationId') || '')).toMatch(/^pending_/);
    expect(newChatForm.get('message_file')).toBe('true');

    sessionStorage.clear();
    const tempForm = new FormData();
    applyPicoUploadForm(tempForm, {
      isConversationUpload: true,
      conversationId: Constants.NEW_CONVO,
      isTemporary: true,
      isAssistants: false,
    });
    expect(tempForm.get('conversationId')).toMatch(/^pending_/);
    expect(tempForm.get('conversationId')).toBe(sessionStorage.getItem('pico:pendingConvo'));
  });

  it('skips message_file when toolResource is provided or on assistants endpoints', () => {
    const toolForm = new FormData();
    applyPicoUploadForm(toolForm, {
      isConversationUpload: false,
      conversationId: 'convo-1',
      isTemporary: false,
      isAssistants: false,
      toolResource: EToolResources.file_search,
    });
    expect(toolForm.get('message_file')).toBeNull();

    const asstForm = new FormData();
    applyPicoUploadForm(asstForm, {
      isConversationUpload: true,
      conversationId: 'convo-1',
      isTemporary: false,
      isAssistants: true,
    });
    expect(asstForm.get('message_file')).toBeNull();
  });

  it('short-circuits agent uploads only when agentId is set and message_file is not true', () => {
    const msgForm = new FormData();
    msgForm.append('message_file', 'true');
    const toolForm = new FormData();

    expect(shouldShortCircuitAgentUpload('', toolForm)).toBe(false);
    expect(shouldShortCircuitAgentUpload('agent-1', msgForm)).toBe(false);
    expect(shouldShortCircuitAgentUpload('agent-1', toolForm)).toBe(true);
  });
});

describe('Pico upload form behavior in useFileHandling', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    sessionStorage.clear();
    capturedMutationOpts = {};
    mockConversation = {};
    mockIsTemporary = false;
  });

  it('generates pending_ conversationId lazily on first /c/new upload and reuses it', async () => {
    mockConversation = {
      conversationId: Constants.NEW_CONVO,
      endpoint: 'openAI',
    };

    const { result } = renderHook(() => useFileHandling());
    // Must not pre-populate sessionStorage before an actual upload
    expect(sessionStorage.getItem('pico:pendingConvo')).toBeNull();

    const first = new File(['a'], 'notes.txt', { type: 'text/plain' });
    const second = new File(['b'], 'plan.txt', { type: 'text/plain' });

    await act(async () => {
      await result.current.handleFiles([first]);
    });
    await act(async () => {
      await result.current.handleFiles([second]);
    });

    expect(mockMutate).toHaveBeenCalledTimes(2);
    const form1: FormData = mockMutate.mock.calls[0][0];
    const form2: FormData = mockMutate.mock.calls[1][0];
    const pendingId = String(form1.get('conversationId') || '');
    expect(pendingId).toMatch(/^pending_/);
    expect(form2.get('conversationId')).toBe(pendingId);
    expect(form1.get('message_file')).toBe('true');
    expect(mockAddFile).toHaveBeenCalledWith(expect.objectContaining({ filename: 'notes.txt' }));
  });

  it('shares the first submission id for temporary chat uploads', async () => {
    mockIsTemporary = true;
    mockConversation = {
      conversationId: Constants.NEW_CONVO,
      endpoint: 'openAI',
    };

    const { result } = renderHook(() => useFileHandling());
    await act(async () => {
      await result.current.handleFiles([new File(['tmp'], 'tmp.txt', { type: 'text/plain' })]);
    });

    expect(mockMutate).toHaveBeenCalledTimes(1);
    const formData: FormData = mockMutate.mock.calls[0][0];
    expect(formData.get('isTemporary')).toBe('true');
    expect(formData.get('conversationId')).toMatch(/^pending_/);
    expect(formData.get('conversationId')).toBe(sessionStorage.getItem('pico:pendingConvo'));
  });

  it('marks message_file=true when tool_resource is absent even with agent_id, and omits it when tool_resource is set', async () => {
    mockConversation = {
      conversationId: 'convo-1',
      endpoint: 'openAI',
    };

    const { result } = renderHook(() =>
      useFileHandling({
        endpointOverride: EModelEndpoint.agents,
        additionalMetadata: { agent_id: 'agent-123' },
      }),
    );

    await act(async () => {
      await result.current.handleFiles([new File(['msg'], 'doc.txt', { type: 'text/plain' })]);
    });
    const msgForm: FormData = mockMutate.mock.calls[0][0];
    expect(msgForm.get('message_file')).toBe('true');
    expect(msgForm.get('tool_resource')).toBeNull();

    await act(async () => {
      await result.current.handleFiles(
        [new File(['code'], 'sheet.csv', { type: 'text/csv' })],
        EToolResources.execute_code,
      );
    });
    const toolForm: FormData = mockMutate.mock.calls[1][0];
    expect(toolForm.get('tool_resource')).toBe(EToolResources.execute_code);
    expect(toolForm.get('message_file')).toBeNull();
  });

  it('keeps the pending attachment identity on the completed upload chip', () => {
    jest.useFakeTimers();
    try {
      renderHook(() => useFileHandling());
      const picoDraft = { conversationId: 'pending_first', artifactId: 'original-id' };
      act(() => {
        capturedMutationOpts.onSuccess?.(
          { file_id: 'lc-id', temp_file_id: 'temp', picoDraft }, new FormData(),
        );
        jest.runOnlyPendingTimers();
      });
      expect(mockUpdateFileById).toHaveBeenLastCalledWith(
        'temp', expect.objectContaining({ progress: 1, file_id: 'lc-id', picoDraft }), false,
      );
    } finally {
      jest.useRealTimers();
    }
  });

  it('updates chip progress in onSuccess for agent message_file uploads and short-circuits non-message agent uploads', () => {
    mockConversation = { conversationId: 'convo-1', endpoint: EModelEndpoint.agents };
    renderHook(() =>
      useFileHandling({
        endpointOverride: EModelEndpoint.agents,
        additionalMetadata: { agent_id: 'agent-123' },
      }),
    );

    const msgForm = new FormData();
    msgForm.append('message_file', 'true');
    capturedMutationOpts.onSuccess?.(
      { temp_file_id: 'tmp-1', file_id: 'file-1', filepath: '/f/1' },
      msgForm,
    );
    expect(mockUpdateFileById).toHaveBeenCalledWith(
      'tmp-1',
      expect.objectContaining({ progress: 0.9, filepath: '/f/1' }),
      false,
    );
    expect(mockRefetchQueries).toHaveBeenCalledWith([QueryKeys.agent, 'agent-123']);

    jest.clearAllMocks();
    const agentToolForm = new FormData();
    agentToolForm.append('tool_resource', EToolResources.file_search);
    capturedMutationOpts.onSuccess?.(
      { temp_file_id: 'tmp-2', file_id: 'file-2', filepath: '/f/2' },
      agentToolForm,
    );
    expect(mockUpdateFileById).not.toHaveBeenCalled();
    expect(mockRefetchQueries).toHaveBeenCalledWith([QueryKeys.agent, 'agent-123']);
  });

  it('does not swallow upload failures: removes chip and surfaces error toast', async () => {
    jest.useFakeTimers();
    try {
      mockConversation = { conversationId: Constants.NEW_CONVO, endpoint: 'openAI' };
      renderHook(() => useFileHandling());

      const body = new FormData();
      body.append('file_id', 'failed-file-id');

      act(() => {
        capturedMutationOpts.onError?.(
          { response: { data: { message: '上传失败：网络断开' } } },
          body,
        );
      });

      expect(mockClearUploadTimer).toHaveBeenCalledWith('failed-file-id');
      expect(mockDeleteFileById).toHaveBeenCalledWith('failed-file-id');

      act(() => {
        jest.advanceTimersByTime(300);
      });
      expect(mockShowToast).toHaveBeenCalledWith(
        expect.objectContaining({
          message: '上传失败：网络断开',
          status: 'error',
        }),
      );
    } finally {
      jest.useRealTimers();
    }
  });
});
