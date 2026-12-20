jest.mock('recoil', () => ({
  ...jest.requireActual('recoil'),
  useRecoilValue: jest.fn(),
}));

const mockToast = jest.fn();
jest.mock('@librechat/client', () => ({ useToastContext: () => ({ showToast: mockToast }) }));

jest.mock('~/store', () => ({
  saveDrafts: { key: 'saveDrafts', default: true },
  runEndByIndex: () => 'runEnd',
  submissionByIndex: () => 'submission',
}));

jest.mock('~/Providers', () => ({
  useChatFormContext: jest.fn(),
  useChatContext: () => ({ getMessages: mockGetMessages, index: 0 }),
}));

jest.mock('~/data-provider', () => ({
  useGetFiles: jest.fn(),
  useStreamStatus: () => mockStreamStatus,
}));

jest.mock('~/utils', () => ({
  ...jest.requireActual('~/utils/drafts'),
  deletePreview: jest.fn(),
  getDraft: jest.fn(),
  setDraft: jest.fn(),
}));

import React from 'react';
import axios from 'axios';
import { QueryClient } from '@tanstack/react-query';
import { useForm } from 'react-hook-form';
import { TextDecoder, TextEncoder } from 'util';
import { renderHook, act } from '@testing-library/react';
import { useRecoilValue } from 'recoil';
import { Constants, EndpointURLs, LocalStorageKeys, QueryKeys, request } from 'librechat-data-provider';
import { markStreamStartFailedMetadata } from '~/utils/messages';
import useFileDeletion from '~/hooks/Files/useFileDeletion';
import useUpdateFiles from '~/hooks/Files/useUpdateFiles';
import { useChatFormContext } from '~/Providers';
import { useGetFiles } from '~/data-provider';
import { encodeBase64, getAskAnswerDraftId, getDraft, setDraft } from '~/utils';
import store from '~/store';
import { useAutoSave } from './useAutoSave';

const mockQueryClient = new QueryClient();
jest.mock('@tanstack/react-query', () => ({
  ...jest.requireActual('@tanstack/react-query'),
  useQueryClient: () => mockQueryClient,
}));

let mockStreamStatus: {
  data?: { active: boolean };
  isFetching: boolean;
  isFetchedAfterMount?: boolean;
  isSuccess?: boolean;
};
let mockSubmittedFiles: { file_id: string }[] | undefined;
let mockResumeId: string | undefined;
let mockRequestId: string | undefined;
let mockRunEnd: { conversationId: string; outcome?: string } | null;
const mockGetMessages = jest.fn();
const mockSetValue = jest.fn();
const mockGetDraft = getDraft as jest.Mock;
const mockSetDraft = setDraft as jest.Mock;

const makeTextAreaRef = (value = '') =>
  ({
    current: { value, addEventListener: jest.fn(), removeEventListener: jest.fn() },
  }) as unknown as React.RefObject<HTMLTextAreaElement>;

beforeEach(() => {
  mockStreamStatus = { isFetching: true };
  mockRunEnd = null;
  mockRequestId = undefined;
  mockResumeId = undefined;
  mockSubmittedFiles = undefined;
  (useRecoilValue as jest.Mock).mockImplementation((atom) => {
    if (atom === 'runEnd') return mockRunEnd;
    if (atom === 'submission' && mockResumeId) {
      return { conversation: { conversationId: mockResumeId }, resumeStreamId: mockResumeId };
    }
    if (atom === 'submission' && mockSubmittedFiles) {
      return { conversation: { conversationId: 'chat-a' }, userMessage: { files: mockSubmittedFiles } };
    }
    if (atom === 'submission' && mockRequestId) return { clientRequestId: mockRequestId };
    if (atom === store.saveDrafts) return true;
    return undefined;
  });
  (useChatFormContext as jest.Mock).mockImplementation(function useTestForm() {
    return { ...useForm({ defaultValues: { text: '' } }), setValue: mockSetValue };
  });
  (useGetFiles as jest.Mock).mockReturnValue({ data: [] });
  mockGetDraft.mockReturnValue('');
});

describe('useAutoSave — conversation switching', () => {
  it('clears the textarea when switching to a conversation with no draft', () => {
    const { rerender } = renderHook(
      ({ conversationId }: { conversationId: string }) =>
        useAutoSave({
          conversationId,
          textAreaRef: makeTextAreaRef(),
          files: new Map(),
          setFiles: jest.fn(),
        }),
      { initialProps: { conversationId: 'convo-1' } },
    );

    act(() => {
      rerender({ conversationId: 'convo-2' });
    });

    expect(mockSetValue).toHaveBeenLastCalledWith('text', '');
  });

  it('restores the saved draft when switching to a conversation with one', () => {
    mockGetDraft.mockImplementation((id: string) => (id === 'convo-2' ? 'Hello, world!' : ''));

    const { rerender } = renderHook(
      ({ conversationId }: { conversationId: string }) =>
        useAutoSave({
          conversationId,
          textAreaRef: makeTextAreaRef(),
          files: new Map(),
          setFiles: jest.fn(),
        }),
      { initialProps: { conversationId: 'convo-1' } },
    );

    act(() => {
      rerender({ conversationId: 'convo-2' });
    });

    expect(mockSetValue).toHaveBeenLastCalledWith('text', 'Hello, world!');
  });

  it('saves the current textarea content before switching away', () => {
    const textAreaRef = makeTextAreaRef('draft in progress');

    const { rerender } = renderHook(
      ({ conversationId }: { conversationId: string }) =>
        useAutoSave({ conversationId, textAreaRef, files: new Map(), setFiles: jest.fn() }),
      { initialProps: { conversationId: 'convo-1' } },
    );

    act(() => {
      rerender({ conversationId: 'convo-2' });
    });

    expect(mockSetDraft).toHaveBeenCalledWith({ id: 'convo-1', value: 'draft in progress' });
  });
});

describe('useAutoSave — ask-answer draft swap', () => {
  const askDraftId = getAskAnswerDraftId('action-1');
  const pendingTextKey = `${LocalStorageKeys.TEXT_DRAFT}${Constants.PENDING_CONVO}:convo-1`;

  afterEach(() => {
    localStorage.clear();
  });

  it('stashes the conversation draft and empties the box when answer mode takes the key', () => {
    const textAreaRef = makeTextAreaRef('half-typed message');

    const { rerender } = renderHook(
      ({ draftId }: { draftId: string | null }) =>
        useAutoSave({
          conversationId: 'convo-1',
          draftId,
          textAreaRef,
          files: new Map(),
          setFiles: jest.fn(),
        }),
      { initialProps: { draftId: null as string | null } },
    );

    act(() => {
      rerender({ draftId: askDraftId });
    });

    expect(mockSetDraft).toHaveBeenCalledWith({ id: 'convo-1', value: 'half-typed message' });
    expect(mockSetValue).toHaveBeenLastCalledWith('text', '');
  });

  it('wins over the PENDING_CONVO redirect without migrating the pending draft', () => {
    // A question pause happens mid-run (isSubmitting), where drafts normally
    // go to PENDING_CONVO. The ask key must take over AND be exempt from the
    // PENDING → new-id migration, which would move-and-delete the very draft
    // the swap-back is supposed to restore.
    localStorage.setItem(pendingTextKey, encodeBase64('pre-pause draft'));
    const textAreaRef = makeTextAreaRef('mid-run typing');

    const { rerender } = renderHook(
      ({ draftId }: { draftId: string | null }) =>
        useAutoSave({
          conversationId: 'convo-1',
          isSubmitting: true,
          draftId,
          textAreaRef,
          files: new Map(),
          setFiles: jest.fn(),
        }),
      { initialProps: { draftId: null as string | null } },
    );

    act(() => {
      rerender({ draftId: askDraftId });
    });

    expect(mockSetDraft).toHaveBeenCalledWith({
      id: `${Constants.PENDING_CONVO}:convo-1`,
      value: 'mid-run typing',
    });
    expect(localStorage.getItem(pendingTextKey)).toBe(encodeBase64('pre-pause draft'));
    expect(localStorage.getItem(`${LocalStorageKeys.TEXT_DRAFT}${askDraftId}`)).toBeNull();
  });

  it('restores the stashed draft when the question resolves', () => {
    mockGetDraft.mockImplementation((id: string) =>
      id === `${Constants.PENDING_CONVO}:convo-1` ? 'pre-pause draft' : '',
    );

    const { rerender } = renderHook(
      ({ draftId }: { draftId: string | null }) =>
        useAutoSave({
          conversationId: 'convo-1',
          isSubmitting: true,
          draftId,
          textAreaRef: makeTextAreaRef(),
          files: new Map(),
          setFiles: jest.fn(),
        }),
      { initialProps: { draftId: askDraftId as string | null } },
    );

    act(() => {
      rerender({ draftId: null });
    });

    expect(mockSetValue).toHaveBeenLastCalledWith('text', 'pre-pause draft');
  });

  it('restores a half-typed answer for the same question (reload while paused)', () => {
    mockGetDraft.mockImplementation((id: string) => (id === askDraftId ? 'half-typed answer' : ''));

    renderHook(() =>
      useAutoSave({
        conversationId: 'convo-1',
        draftId: askDraftId,
        textAreaRef: makeTextAreaRef(),
        files: new Map(),
        setFiles: jest.fn(),
      }),
    );

    expect(mockSetValue).toHaveBeenLastCalledWith('text', 'half-typed answer');
  });
});

describe('useAutoSave — debounced autosave', () => {
  /** Grabs the `input` listener the hook registered on the textarea. */
  const getInputListener = (textAreaRef: React.RefObject<HTMLTextAreaElement>) =>
    (textAreaRef.current!.addEventListener as unknown as jest.Mock).mock.calls.find(
      ([event]) => event === 'input',
    )![1] as (e: unknown) => void;

  afterEach(() => {
    jest.useRealTimers();
  });

  it('flushes the live composer value, not the value captured when typing', () => {
    jest.useFakeTimers();
    // A run is active, so the draft is keyed under PENDING_CONVO.
    const textAreaRef = makeTextAreaRef('queued follow up');
    renderHook(() =>
      useAutoSave({
        isSubmitting: true,
        conversationId: 'convo-1',
        textAreaRef,
        files: new Map(),
        setFiles: jest.fn(),
      }),
    );

    act(() => {
      getInputListener(textAreaRef)({ target: { value: 'queued follow up' } });
    });

    // A during-run steer/queue took the text and cleared the composer inside
    // the 25ms debounce window. The in-flight write must not resurrect it:
    // run end migrates a surviving pending draft back into the textarea.
    textAreaRef.current!.value = '';
    act(() => {
      jest.advanceTimersByTime(50);
    });

    expect(mockSetDraft).toHaveBeenLastCalledWith({
      id: `${Constants.PENDING_CONVO}:convo-1`,
      value: '',
    });
  });

  it('still saves typed text when the composer is untouched', () => {
    jest.useFakeTimers();
    const textAreaRef = makeTextAreaRef('still typing');
    renderHook(() =>
      useAutoSave({
        conversationId: 'convo-1',
        textAreaRef,
        files: new Map(),
        setFiles: jest.fn(),
      }),
    );

    act(() => {
      getInputListener(textAreaRef)({ target: { value: 'still typing' } });
      jest.advanceTimersByTime(50);
    });

    expect(mockSetDraft).toHaveBeenLastCalledWith({ id: 'convo-1', value: 'still typing' });
  });
});

describe('useAutoSave — concurrent conversations (#1607)', () => {
  const idleStatus = {
    data: { active: false }, isFetching: false, isFetchedAfterMount: true, isSuccess: true,
  };
  const uploads = ['alpha', 'beta'].map((file_id) => ({ file_id, bytes: 1 }));
  const drafts = jest.requireActual<typeof import('~/utils/drafts')>('~/utils/drafts');

  beforeEach(() => {
    Object.assign(global, { TextEncoder, TextDecoder });
    mockGetMessages.mockReset();
    mockRequestId = 'request-a';
    sessionStorage.setItem('pico:pendingConvo', 'pending_first');
    mockGetDraft.mockImplementation(drafts.getDraft);
    mockSetDraft.mockImplementation(drafts.setDraft);
    (useGetFiles as jest.Mock).mockReturnValue({ data: uploads });
  });
  afterEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  function openTab(id: string) {
    const textAreaRef = { current: document.createElement('textarea') };
    const textarea = textAreaRef.current;
    const form = {
      setValue: (_: string, value: string) => { textarea.value = value; },
      getValues: () => textarea.value,
    };
    const initialProps: { conversationId: string; isSubmitting: boolean; draftId?: string } = {
      conversationId: id,
      isSubmitting: false,
    };
    const tab = renderHook(
      (props) => {
        const methods = useForm({ defaultValues: { text: '' } });
        (useChatFormContext as jest.Mock).mockReturnValue({ ...methods, ...form });
        const [files, setFiles] = React.useState(new Map());
        useAutoSave({ ...props, textAreaRef, files, setFiles });
        const { addFile, updateFileById, deleteFileById } = useUpdateFiles(setFiles);
        return {
          files, setFiles, addFile, updateFileById, deleteFileById,
          reset: methods.reset, setValue: methods.setValue,
        };
      },
      { initialProps },
    );
    return {
      type: (text: string, file?: typeof uploads[number]) => {
        textarea.value = text;
        act(() => {
          tab.result.current.setValue('text', text);
          if (file) tab.result.current.setFiles(new Map([[file.file_id, file]]));
        });
        textarea.dispatchEvent(new Event('input'));
      },
      continue: () => {
        tab.rerender({ conversationId: id, isSubmitting: true });
      },
      show: (conversationId: string, isSubmitting: boolean, draftId?: string) =>
        tab.rerender({ conversationId, isSubmitting, draftId }),
      deleteFile: (id: string, mutateAsync: jest.Mock) => {
        const deletion = renderHook(() => useFileDeletion({ mutateAsync }));
        act(() => deletion.result.current.deleteFile({
          file: tab.result.current.files.get(id), setFiles: tab.result.current.setFiles,
        }));
        deletion.unmount(); // Flush the same debounced batch as removing the last FileRow.
      },
      removeFile: (id: string) => act(() => tab.result.current.deleteFileById(id)),
      fileIds: () => Array.from(tab.result.current.files.keys()),
      file: (key: string) => tab.result.current.files.get(key),
      startUpload: (id: string) => act(() => tab.result.current.addFile({
        file_id: id, progress: 0.3, size: 1,
      })),
      completeUpload: (tempId: string, fileId: string) =>
        act(() => tab.result.current.updateFileById(tempId, {
          file_id: fileId, temp_file_id: tempId, progress: 1,
        })),
      finish: (conversationId = id) => {
        mockRunEnd = { conversationId };
        drafts.clearAllDrafts(conversationId);
        tab.rerender({ conversationId, isSubmitting: false });
        mockRunEnd = null;
      },
      unmount: tab.unmount,
      queue: (text: string) => {
        textarea.value = text;
        act(() => tab.result.current.setValue('text', text));
        textarea.dispatchEvent(new Event('input'));
        act(() => jest.advanceTimersByTime(30));
        expect(drafts.getDraft(`${Constants.PENDING_CONVO}:${id}`)).toBe(text);
        act(() => {
          drafts.clearAllDrafts(Constants.PENDING_CONVO);
          textarea.value = '';
          tab.result.current.reset();
        });
      },
      send: () => act(() => {
        textarea.value = '';
        tab.result.current.setFiles(new Map());
        tab.result.current.reset();
        tab.rerender({ conversationId: id, isSubmitting: true });
      }),
      current: () => textarea.value,
    };
  }

  it.each(['', '留给下一条'])('respects the SSE early abort draft (next=%s)', (next) => {
    const tab = openTab('chat-a');
    const question = '这条提问还没收到回复';
    tab.type(question);
    tab.send();
    if (next) tab.type(next);
    drafts.clearAllDrafts('chat-a');
    drafts.setDraft({ id: 'chat-a', value: question });
    mockRunEnd = { conversationId: 'chat-a', outcome: 'aborted' };
    tab.show('chat-a', false);
    expect(tab.current()).toBe(next || question);
    expect(drafts.getDraft('chat-a')).toBe(next || question);
  });

  it('does not carry a submitted first draft through a reload of /c/new into B', () => {
    jest.useFakeTimers();
    try {
      const first = openTab(Constants.NEW_CONVO);
      first.send();
      first.type('只属于甲的下一条');
      act(() => jest.advanceTimersByTime(30));
      first.unmount();

      mockRequestId = undefined;
      const second = openTab(Constants.NEW_CONVO);
      expect(second.current()).toBe('');
      mockRequestId = 'request-b';
      second.send();
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-b' }]);
      second.show('chat-b', false);
      expect(second.current()).toBe('');
      expect(drafts.getDraft('chat-b')).toBe('');
    } finally {
      jest.useRealTimers();
    }
  });

  it('does not move A into a new first submission on the same /c/new page', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('只属于甲的下一条');
    mockRequestId = undefined;
    tab.show(Constants.NEW_CONVO, false);
    expect(tab.current()).toBe('');
    mockRequestId = 'request-b';
    tab.send();
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-b' }]);
    tab.show('chat-b', false);
    expect(drafts.getDraft('chat-b')).toBe('');
  });

  it('does not persist a slash typed during an ordinary send on completion', () => {
    const tab = openTab('chat-a');
    tab.send();
    tab.type('/');
    tab.finish();
    expect(drafts.getDraft('chat-a')).toBe('');
  });

  it('keeps a protected single character when navigating away from a continued run', () => {
    const tab = openTab('chat-a');
    tab.type('问');
    tab.continue();
    tab.show('chat-b', false);
    tab.show('chat-a', false);
    expect(tab.current()).toBe('问');
  });

  it('drops a lone slash when switching idle conversations', () => {
    const tab = openTab('chat-a');
    tab.type('/');
    tab.show('chat-b', false);
    tab.show('chat-a', false);
    expect(tab.current()).toBe('');
  });

  it('preserves a single character across continue and reconnect', () => {
    const tab = openTab('chat-a');
    tab.type('问');
    tab.continue();
    tab.unmount();
    const resumed = openTab('chat-a');
    resumed.show('chat-a', true);
    resumed.finish();
    expect(resumed.current()).toBe('问');
    expect(drafts.getDraft('chat-a')).toBe('问');
  });

  it('restores continue text on reload and completion', () => {
    const first = openTab('chat-a');
    first.type('留给下一轮');
    first.continue();
    first.unmount();
    const resumed = openTab('chat-a');
    resumed.show('chat-a', true);
    expect(resumed.current()).toBe('留给下一轮');
    resumed.finish();
    expect(resumed.current()).toBe('留给下一轮');
    expect(drafts.getDraft('chat-a')).toBe('留给下一轮');
  });

  it('keeps the running draft on SSE navigation cleanup and resumes it on return', () => {
    const tab = openTab('chat-a');
    tab.type('留在甲');
    tab.continue();
    tab.show('chat-a', false); // navigation closed the stream before B loaded
    const pending = `${Constants.PENDING_CONVO}:chat-a`;
    expect(drafts.getDraft(pending)).toBe('留在甲');
    tab.show('chat-b', false);
    expect(tab.current()).toBe('');
    tab.show('chat-a', false);
    mockStreamStatus = { data: { active: true }, isFetching: false };
    tab.show('chat-a', true);
    expect(tab.current()).toBe('留在甲');
    tab.finish();
    expect(tab.current()).toBe('留在甲');
    expect(drafts.getDraft(pending)).toBe('');
  });

  it('switches directly between two running drafts before resuming the destination', () => {
    const second = openTab('chat-b');
    second.type('乙的原稿');
    second.continue();
    second.unmount();
    const tab = openTab('chat-a');
    tab.type('甲的原稿');
    tab.continue();
    tab.show('chat-a', false);
    tab.show('chat-b', false);
    mockResumeId = 'chat-b';
    mockStreamStatus = { data: { active: true }, isFetching: false };
    tab.show('chat-b', true);
    expect(tab.current()).toBe('乙的原稿');
    expect(drafts.getDraft(`${Constants.PENDING_CONVO}:chat-b`)).toBe('乙的原稿');
    expect(drafts.getDraft(`${Constants.PENDING_CONVO}:chat-a`)).toBe('甲的原稿');
  });

  it('recovers edits after offline completion and retires the pending draft before a new send', () => {
    drafts.setDraft({ id: 'chat-a', value: '原稿' });
    const first = openTab('chat-a');
    first.type('原稿');
    first.continue();
    jest.useFakeTimers();
    try {
      first.type('修改后');
      act(() => jest.advanceTimersByTime(30));
    } finally {
      jest.useRealTimers();
    }
    first.unmount();
    const pending = `${Constants.PENDING_CONVO}:chat-a`;
    expect(drafts.getDraft(pending)).toBe('修改后');
    const reopened = openTab('chat-a');
    mockStreamStatus = idleStatus;
    reopened.show('chat-a', false);
    expect(reopened.current()).toBe('修改后');
    expect(drafts.getDraft('chat-a')).toBe('修改后');
    expect(drafts.getDraft(pending)).toBe('');
    reopened.send();
    expect(reopened.current()).toBe('');
  });

  it.each([true, false])(
    'keeps the next text through queue drain and reconnect (queued files=%s)',
    (withFiles) => {
      const tab = openTab('chat-a');
      tab.show('chat-a', true);
      jest.useFakeTimers();
      try {
        tab.queue('先发这条');
      } finally {
        jest.useRealTimers();
      }
      tab.type('留给下一条的文字', uploads[1]);
      tab.finish();
      // useQueueDrain calls ask directly with the queued item's own overrides.
      mockSubmittedFiles = withFiles ? [uploads[0]] : [];
      tab.show('chat-a', true);
      expect(tab.current()).toBe('留给下一条的文字');
      expect(tab.fileIds()).toEqual(['beta']);
      const pending = `${Constants.PENDING_CONVO}:chat-a`;
      expect(drafts.getDraft(pending)).toBe('留给下一条的文字');
      tab.show('chat-a', false);
      tab.show('chat-b', false);
      expect(tab.current()).toBe('');
      tab.show('chat-a', false);
      mockResumeId = 'chat-a';
      tab.show('chat-a', true);
      expect(tab.current()).toBe('留给下一条的文字');
      tab.finish();
      expect(drafts.getDraft('chat-a')).toBe('留给下一条的文字');
      expect(drafts.getDraft(pending)).toBe('');
    },
  );

  it.each([false, true])(
    'keeps B’s files and restores the unfinished first turn’s files on return (submitting=%s)',
    (submitting) => {
      const tab = openTab('chat-b');
      tab.type('', uploads[1]);
      tab.show(Constants.NEW_CONVO, true);
      tab.type('', uploads[0]);
      tab.show('chat-b', submitting);
      expect(tab.fileIds()).toEqual(['beta']);
      if (submitting) tab.show('chat-b', false);
      expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-b')).toBe('["beta"]');
      tab.show(Constants.NEW_CONVO, true);
      expect(tab.fileIds()).toEqual(['alpha']);
    },
  );

  const pendingFiles = LocalStorageKeys.FILES_DRAFT + Constants.PENDING_CONVO;
  const filesA = LocalStorageKeys.FILES_DRAFT + 'chat-a';

  describe('first file list after reload (#1756)', () => {
    const pendingA = pendingFiles + ':chat-a';
    const queryKey = [QueryKeys.files];
    const beta = { ...uploads[1], temp_file_id: 'tmp-b' };
    const gamma = { file_id: 'gamma', temp_file_id: 'tmp-c', bytes: 1 };
    type FileRow = typeof uploads[number] & { temp_file_id?: string };
    let respond: (rows: FileRow[]) => Promise<void>;

    beforeEach(() => {
      let resolve: (rows: FileRow[]) => void;
      const response = new Promise<FileRow[]>((done) => { resolve = done; });
      const request = mockQueryClient.fetchQuery(queryKey, () => response);
      respond = async (rows) => {
        resolve(rows);
        await request;
      };
      (useGetFiles as jest.Mock).mockImplementation(() => {
        const state = mockQueryClient.getQueryState(queryKey);
        return { data: state?.data, isFetching: state?.fetchStatus === 'fetching' };
      });
    });
    afterEach(() => mockQueryClient.clear());

    function upload(tab: ReturnType<typeof openTab>, row = beta) {
      tab.startUpload(row.temp_file_id);
      mockQueryClient.setQueryData<FileRow[]>(queryKey, (old) => [row, ...(old ?? [])]);
      tab.completeUpload(row.temp_file_id, row.file_id);
    }

    it('keeps uploads before and after leaving the landing page during the first fetch', async () => {
      mockQueryClient.setQueryData(queryKey, [gamma]);
      const tab = openTab('chat-a');
      upload(tab);
      await respond([uploads[0]]);
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['tmp-b']);
      expect(localStorage.getItem(filesA)).toBe('["tmp-b"]');
      expect(mockQueryClient.getQueryData(queryKey)).toEqual([beta, gamma, uploads[0]]);
    });

    it.each(['sent', 'new', 'both'])('resumes only unsent uploads after reload (%s)', async (when) => {
      if (when !== 'new') {
        const first = openTab('chat-a');
        first.type('带附件发送', uploads[0]);
        mockSubmittedFiles = [uploads[0]];
        first.send();
        first.unmount();
        mockSubmittedFiles = undefined;
      }
      const tab = openTab('chat-a');
      if (when !== 'sent') upload(tab);
      const draft = when === 'sent' ? null : '["tmp-b"]';
      expect(localStorage.getItem(filesA)).toBe(draft);
      reconnectA(tab);
      expect(tab.fileIds()).toEqual(when === 'sent' ? [] : ['tmp-b']);
      expect(localStorage.getItem(pendingA)).toBe(draft);
      expect(localStorage.getItem(filesA)).toBeNull();
      await respond(when === 'new' ? [] : [uploads[0]]);
      tab.show('chat-a', true);
      expect(tab.fileIds()).toEqual(when === 'sent' ? [] : ['tmp-b']);
      tab.finish();
      expect(localStorage.getItem(filesA)).toBe(draft);
      expect(localStorage.getItem(pendingA)).toBeNull();
    });

    it.each([filesA, pendingA])('waits for the list before pruning %s', async (key) => {
      localStorage.setItem(key, '["alpha","expired","beta"]');
      const tab = openTab('chat-a');
      expect(localStorage.getItem(key)).toBe('["alpha","expired","beta"]');
      await respond(uploads);
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['alpha', 'beta']);
      expect(tab.file('alpha')).toMatchObject({ attached: true });
      expect(localStorage.getItem(key)).toBe('["alpha","beta"]');
    });

    it.each(['offline', 'before list', 'with list'])('settles a run ending %s', async (when) => {
      localStorage.setItem(pendingA, '["alpha"]');
      const tab = openTab('chat-a');
      if (when === 'offline') {
        mockStreamStatus = idleStatus;
        tab.show('chat-a', false);
      } else {
        reconnectA(tab);
      }
      upload(tab);
      if (when === 'before list') tab.finish();
      await respond([uploads[0]]);
      if (when === 'with list') tab.finish();
      else tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['alpha', 'tmp-b']);
      expect(localStorage.getItem(pendingA)).toBeNull();
      expect(localStorage.getItem(filesA)).toBe('["alpha","tmp-b"]');
      tab.show('chat-b', false);
      tab.show('chat-a', false);
      expect(tab.file('tmp-b')).toMatchObject({ file_id: 'beta', attached: true });
    });

    it.each([filesA, pendingA])('merges uploads into %s once when only one is listed', async (key) => {
      localStorage.setItem(key, '["alpha"]');
      const tab = openTab('chat-a');
      upload(tab);
      upload(tab, gamma);
      expect(localStorage.getItem(key)).toBe('["alpha","tmp-b","tmp-c"]');
      await respond([uploads[0], beta]);
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['alpha', 'tmp-b', 'tmp-c']);
      tab.show('chat-b', false);
      expect(tab.fileIds()).toEqual([]);
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['alpha', 'tmp-b', 'tmp-c']);
      const rows = mockQueryClient.getQueryData<FileRow[]>(queryKey)!;
      expect(rows.map((row) => row.file_id).sort()).toEqual(['alpha', 'beta', 'gamma']);
    });

    it('keeps the upload key when the list identifies the same file by server id', async () => {
      const tab = openTab('chat-a');
      upload(tab);
      await respond([uploads[1]]);
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['tmp-b']);
      tab.unmount();
      const reopened = openTab('chat-a');
      expect(reopened.fileIds()).toEqual(['tmp-b']);
      expect(reopened.file('tmp-b')).toMatchObject({ file_id: 'beta', attached: true });
      expect(mockQueryClient.getQueryData(queryKey)).toHaveLength(1);
    });

    it.each(['switch', 'return', 'unmounted', 'remounted'])('survives %s', async (when) => {
      localStorage.setItem(filesA, '["alpha"]');
      localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["gamma"]');
      let tab = openTab('chat-a');
      upload(tab);
      if (when === 'switch' || when === 'return') {
        tab.show('chat-b', false);
        expect(tab.fileIds()).toEqual([]);
        if (when === 'return') tab.show('chat-a', false);
      } else {
        tab.unmount();
        if (when === 'remounted') tab = openTab('chat-a');
      }
      await respond([uploads[0], gamma]);
      if (when === 'unmounted') tab = openTab('chat-a');
      if (when === 'switch') {
        tab.show('chat-b', false);
        expect(tab.fileIds()).toEqual(['gamma']);
      }
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['alpha', 'tmp-b']);
      expect(localStorage.getItem(filesA)).toBe('["alpha","tmp-b"]');
    });

    it.each([
      'composer', 'composer before switch', 'My Files during fetch', 'My Files after fetch',
      'My Files after return',
    ])(
      'does not revive an upload removed from %s',
      async (where) => {
        localStorage.setItem(filesA, '["alpha"]');
        const tab = openTab('chat-a');
        upload(tab);
        const removeFromCache = () => mockQueryClient.setQueryData<FileRow[]>(
          queryKey, (old) => old?.filter((file) => file.file_id !== beta.file_id),
        );
        if (where.startsWith('composer')) tab.removeFile('tmp-b');
        if (where !== 'composer') tab.show('chat-b', false);
        if (where === 'My Files during fetch') removeFromCache();
        if (where === 'My Files after return') tab.show('chat-a', false);
        await respond([uploads[0], beta]);
        if (where === 'My Files after return') {
          tab.show('chat-a', false);
          expect(tab.fileIds()).toEqual(['alpha', 'tmp-b']);
          removeFromCache();
        }
        if (where === 'My Files after fetch') removeFromCache();
        tab.show('chat-a', false);
        expect(tab.fileIds()).toEqual(['alpha']);
        expect(localStorage.getItem(filesA)).toBe('["alpha"]');
      },
    );

    it('preserves a live upload in place while restoring an older attachment', async () => {
      localStorage.setItem(filesA, '["alpha"]');
      const tab = openTab('chat-a');
      tab.startUpload('tmp-b');
      const uploading = tab.file('tmp-b');
      await respond([uploads[0]]);
      tab.show('chat-a', false);
      expect(tab.fileIds()).toEqual(['alpha', 'tmp-b']);
      expect(tab.file('tmp-b')).toBe(uploading);
      tab.removeFile('tmp-b');
      expect(localStorage.getItem(filesA)).toBe('["alpha"]');
    });
  });

  it.each(['before', 'after', 'batched'])(
    'reopens C’s own pending files when switching B → running A → C (A cleanup=%s)',
    (cleanup) => {
      const gamma = { file_id: 'gamma', bytes: 1 };
      (useGetFiles as jest.Mock).mockReturnValue({ data: [...uploads, gamma] });
      const tab = openTab('chat-b');
      tab.type('', uploads[1]);
      for (const [id, file] of [['chat-a', uploads[0]], ['chat-c', gamma]] as const) {
        mockRequestId = undefined;
        tab.show(Constants.NEW_CONVO, false);
        mockRequestId = 'request-' + id;
        tab.show(Constants.NEW_CONVO, true);
        mockGetMessages.mockReturnValue([{ conversationId: id }]);
        tab.show(id, true);
        tab.type('', file);
      }
      mockRequestId = undefined;
      tab.show('chat-b', false);
      expect(tab.fileIds()).toEqual(['beta']);
      reconnectA(tab);
      expect(tab.fileIds()).toEqual(['alpha']);

      mockResumeId = undefined;
      mockStreamStatus = { isFetching: true };
      if (cleanup === 'before') tab.show('chat-a', false);
      tab.show('chat-c', cleanup !== 'before');
      if (cleanup === 'after') tab.show('chat-c', false);
      expect(tab.fileIds()).toEqual(['gamma']);
      mockStreamStatus = { data: { active: true }, isFetching: false };
      mockResumeId = 'chat-c';
      tab.show('chat-c', true);
      expect(tab.fileIds()).toEqual(['gamma']);
      expect(localStorage.getItem(pendingFiles + ':chat-c')).toBe('["gamma"]');
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
      expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-c')).toBeNull();
      mockResumeId = 'chat-a';
      tab.show('chat-a', true);
      expect(tab.fileIds()).toEqual(['alpha']);
      mockResumeId = 'chat-c';
      tab.show('chat-c', true);
      expect(tab.fileIds()).toEqual(['gamma']);
      tab.finish('chat-c');
      expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-c')).toBe('["gamma"]');
      expect(localStorage.getItem(pendingFiles + ':chat-c')).toBeNull();
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
    },
  );

  it.each([false, true])(
    'keeps the first file added after a batched A → C reconnect (navigation first=%s)',
    (navigationFirst) => {
      const gamma = { file_id: 'gamma', bytes: 1 };
      (useGetFiles as jest.Mock).mockReturnValue({ data: [...uploads, gamma] });
      const tab = openTab(Constants.NEW_CONVO);
      mockRequestId = 'request-c';
      tab.send();
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-c' }]);
      tab.show('chat-c', true);
      mockRequestId = undefined;
      reconnectA(tab);
      tab.type('', uploads[0]);

      // A's cleanup and C's resume never render an idle frame.
      if (navigationFirst) tab.show('chat-c', true);
      mockResumeId = 'chat-c';
      tab.show('chat-c', true);
      expect(tab.fileIds()).toEqual([]);
      tab.type('', gamma);
      const pending = localStorage.getItem(pendingFiles + ':chat-c');
      tab.finish('chat-c');
      mockResumeId = undefined;
      tab.show('chat-b', false);
      tab.show('chat-c', false);
      expect(tab.fileIds()).toEqual(['gamma']);
      expect(pending).toBe('["gamma"]');
      expect(localStorage.getItem(pendingFiles + ':chat-c')).toBeNull();
      expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-c')).toBe('["gamma"]');
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
    },
  );

  async function leaveFirstTurn(lateReply = true) {
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    jest.replaceProperty(axios.defaults, 'adapter', async (config) => ({
      config,
      status: 200,
      statusText: 'OK',
      headers: {},
      data: { streamId: 'chat-a', conversationId: 'chat-a', status: 'started' },
    }));
    const started = request.post(`${EndpointURLs.agents}/agents`, {
      clientRequestId: mockRequestId,
    });
    tab.type('', uploads[0]);
    if (!lateReply) await started;
    mockRequestId = undefined;
    mockGetMessages.mockReturnValue([]);
    tab.unmount();
    const sidebar = openTab('chat-b');
    await started;
    expect(sidebar.fileIds()).toEqual(['beta']);
    return sidebar;
  }

  function reconnectA(sidebar: ReturnType<typeof openTab>) {
    mockStreamStatus = { isFetching: true };
    sidebar.show('chat-a', false);
    mockResumeId = 'chat-a';
    mockStreamStatus = { data: { active: true }, isFetching: false };
    sidebar.show('chat-a', true);
  }

  it.each([false, true])(
    'restores A by its stream id after sidebar navigation clears submission (late reply=%s)',
    async (lateReply) => {
      const sidebar = await leaveFirstTurn(lateReply);
      reconnectA(sidebar);
      expect(sidebar.fileIds()).toEqual(['alpha']);
      expect(localStorage.getItem(pendingFiles + ':request-a')).toBeNull();
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
      sidebar.finish('chat-a');
      expect(localStorage.getItem(filesA)).toBe('["alpha"]');
      sidebar.show('chat-b', false);
      expect(sidebar.fileIds()).toEqual(['beta']);
    },
  );

  it.each([false, true])(
    'stores A under its confirmed pending key before returning or reloading (late reply=%s)',
    async (lateReply) => {
      const sidebar = await leaveFirstTurn(lateReply);
      sidebar.unmount();
      expect(localStorage.getItem(pendingFiles + ':request-a')).toBeNull();
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
      const reopened = openTab('chat-a');
      mockStreamStatus = idleStatus;
      reopened.show('chat-a', false);
      expect(reopened.fileIds()).toEqual(['alpha']);
      expect(localStorage.getItem(filesA)).toBe('["alpha"]');
    },
  );

  it.each([
    { reconnectFirst: false, expired: false },
    { reconnectFirst: true, expired: false },
    { reconnectFirst: false, expired: true },
  ])(
    'restores completed files on reload (reconnectFirst=$reconnectFirst, expired=$expired)',
    ({ reconnectFirst, expired }) => {
      const first = openTab(Constants.NEW_CONVO);
      first.send();
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
      first.show('chat-a', true);
      first.type('', uploads[0]);
      first.unmount();

      mockRequestId = undefined;
      (useGetFiles as jest.Mock).mockReturnValue({ isLoading: true });
      const tab = openTab('chat-a');
      if (reconnectFirst) reconnectA(tab);
      (useGetFiles as jest.Mock).mockReturnValue({ data: expired ? [] : uploads });
      tab.show('chat-a', reconnectFirst);
      if (!reconnectFirst) reconnectA(tab);
      expect(tab.fileIds()).toEqual(expired ? [] : ['alpha']);
      if (!expired) expect(tab.file('alpha')).toMatchObject({ attached: true });
      tab.finish();
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBeNull();
      expect(localStorage.getItem(filesA)).toBe(expired ? null : '["alpha"]');
    },
  );

  it.each([false, true])(
    'restores A after it finished while B was open (cached status=%s)',
    async (cached) => {
      const sidebar = await leaveFirstTurn();
      if (cached) mockStreamStatus = { ...idleStatus, isFetchedAfterMount: false };
      sidebar.show('chat-a', false);
      mockStreamStatus = idleStatus;
      sidebar.show('chat-a', false);
      expect(sidebar.fileIds()).toEqual(['alpha']);
      expect(localStorage.getItem(filesA)).toBe('["alpha"]');
      expect(localStorage.getItem(pendingFiles + ':request-a')).toBeNull();
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBeNull();
      sidebar.show('chat-b', false);
      expect(sidebar.fileIds()).toEqual(['beta']);
    },
  );

  it.each([false, true])(
    'waits for a fresh status before settling A on return (refetch failed=%s)',
    (failed) => {
      mockStreamStatus = idleStatus;
      const tab = openTab('chat-a');
      tab.send();
      tab.type('', uploads[0]);
      mockRequestId = undefined;
      tab.show('chat-a', false);
      tab.show('chat-b', false);
      // A's messages are revalidating. The status observer still sees the previous idle run.
      mockStreamStatus = { ...idleStatus, isFetchedAfterMount: false };
      tab.show('chat-a', false);
      if (failed) {
        mockStreamStatus = { ...idleStatus, isSuccess: false };
        tab.show('chat-a', false);
      }
      expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
      expect(localStorage.getItem(filesA)).toBeNull();
      reconnectA(tab);
      expect(tab.fileIds()).toEqual(['alpha']);
      tab.finish('chat-a');
      expect(localStorage.getItem(filesA)).toBe('["alpha"]');
    },
  );

  it('removes a completed upload locally after startup retries fail without runEnd', () => {
    const tab = openTab('chat-a');
    tab.send();
    tab.type('', { file_id: 'temp-a', bytes: 1 });
    (useGetFiles as jest.Mock).mockReturnValue({ data: [{ ...uploads[0], temp_file_id: 'temp-a' }] });
    tab.completeUpload('temp-a', 'alpha');
    mockGetMessages.mockReturnValue([
      { conversationId: 'chat-a', metadata: markStreamStartFailedMetadata() },
    ]);
    mockRequestId = undefined;
    tab.show('chat-a', false);
    const restored = tab.file('temp-a');
    const saved = localStorage.getItem(filesA);
    const deleteOnServer = jest.fn();
    tab.deleteFile('temp-a', deleteOnServer);
    expect(deleteOnServer).not.toHaveBeenCalled();
    expect(restored).toMatchObject({ file_id: 'alpha', attached: true });
    expect(saved).toBe('["temp-a"]');
    expect(tab.fileIds()).toEqual([]);
    expect(localStorage.getItem(filesA)).toBeNull();
    expect(localStorage.getItem(pendingFiles + ':chat-a')).toBeNull();
  });

  it.each(['chat-a', getAskAnswerDraftId('action-1'), Constants.PENDING_CONVO + ':chat-a'])(
    'drops expired ids when restoring %s',
    (id) => {
      const key = LocalStorageKeys.FILES_DRAFT + id;
      localStorage.setItem(key, '["expired","alpha"]');
      const tab = openTab('chat-b');
      tab.show('chat-a', false, id === getAskAnswerDraftId('action-1') ? id : undefined);
      expect(tab.fileIds()).toEqual(['alpha']);
      tab.removeFile('alpha');
      expect(localStorage.getItem(key)).toBeNull();
    },
  );

  it('keeps the first draft pending when id assignment coincides with navigation cleanup', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    mockRequestId = undefined;
    tab.show('chat-a', false);
    expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
    tab.show('chat-b', false);
    reconnectA(tab);
    expect(tab.fileIds()).toEqual(['alpha']);
    tab.finish('chat-a');
    expect(localStorage.getItem(filesA)).toBe('["alpha"]');
  });

  it('keeps A pending through navigation cleanup and a second reconnect until the final event', async () => {
    const sidebar = await leaveFirstTurn();
    reconnectA(sidebar);
    expect(sidebar.fileIds()).toEqual(['alpha']);
    mockResumeId = undefined;
    sidebar.show('chat-a', false);
    expect(localStorage.getItem(pendingFiles + ':chat-a')).toBe('["alpha"]');
    expect(localStorage.getItem(filesA)).toBeNull();
    sidebar.show('chat-b', false);
    expect(sidebar.fileIds()).toEqual(['beta']);
    reconnectA(sidebar);
    expect(sidebar.fileIds()).toEqual(['alpha']);
    sidebar.finish('chat-a');
    expect(localStorage.getItem(filesA)).toBe('["alpha"]');
    expect(localStorage.getItem(pendingFiles + ':chat-a')).toBeNull();
  });

  it('keeps the live upload through assignment and restores the completed file at run end', () => {
    (useGetFiles as jest.Mock).mockReturnValue({ data: [] });
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    const uploading = { file_id: 'temp-a', bytes: 1, progress: 0.3 };
    tab.type('', uploading);
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    tab.show('chat-a', true);
    expect(tab.file('temp-a')).toBe(uploading);
    const pending = LocalStorageKeys.FILES_DRAFT + Constants.PENDING_CONVO;
    expect(localStorage.getItem(pending + ':request-a')).toBeNull();
    expect(localStorage.getItem(pending + ':chat-a')).toBe('["temp-a"]');
    (useGetFiles as jest.Mock).mockReturnValue({ data: [{ ...uploads[0], temp_file_id: 'temp-a' }] });
    tab.completeUpload('temp-a', 'alpha');
    expect(tab.file('temp-a')).toMatchObject({ file_id: 'alpha', progress: 1 });
    tab.finish('chat-a');
    expect(tab.file('temp-a')).toMatchObject({ file_id: 'alpha', attached: true });
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-a')).toBe('["temp-a"]');
  });

  it.each([false, true])(
    'moves the first turn’s files to its confirmed id (id received while submitting=%s)',
    (submitting) => {
      const tab = openTab(Constants.NEW_CONVO);
      tab.send();
      tab.type('', uploads[0]);
      const pending = `${LocalStorageKeys.FILES_DRAFT}${Constants.PENDING_CONVO}:request-a`;
      expect(localStorage.getItem(pending)).toBe('["alpha"]');
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
      if (submitting) {
        tab.show('chat-a', true);
        expect(tab.fileIds()).toEqual(['alpha']);
      }
      tab.finish('chat-a');
      expect(tab.fileIds()).toEqual(['alpha']);
      expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-a')).toBe('["alpha"]');
      expect(localStorage.getItem(pending)).toBeNull();
    },
  );

  it('keeps two unfinished first turns’ files separate on /c/new', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockRequestId = 'request-b';
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual([]);
    tab.type('', uploads[1]);
    mockRequestId = 'request-a';
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual(['alpha']);
    mockRequestId = 'request-b';
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual(['beta']);
  });

  it('keeps existing files when leaving a first turn without pending files', () => {
    const tab = openTab('chat-a');
    tab.type('', uploads[0]);
    tab.show('chat-b', false);
    tab.type('', uploads[1]);
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual([]);
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual(['alpha']);
    tab.show('chat-b', false);
    expect(tab.fileIds()).toEqual(['beta']);
  });

  it('does not move pending files into the temporary ask-answer draft', () => {
    const tab = openTab('chat-a');
    tab.send();
    tab.type('', uploads[0]);
    const answer = getAskAnswerDraftId('action-1');
    tab.show('chat-a', true, answer);
    expect(tab.fileIds()).toEqual([]);
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + answer)).toBeNull();
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha']);
  });

  it('keeps the current draft when attaching to a running stream with no scoped draft', () => {
    drafts.setDraft({ id: 'chat-a', value: '保留原稿' });
    const tab = openTab('chat-a');
    mockResumeId = 'chat-a';
    tab.show('chat-a', true);
    expect(tab.current()).toBe('保留原稿');
    tab.finish();
    expect(tab.current()).toBe('保留原稿');
  });

  it('does not revive the original draft after its text was consumed', () => {
    jest.useFakeTimers();
    try {
      drafts.setDraft({ id: 'chat-a', value: '排队前原稿' });
      const first = openTab('chat-a');
      first.continue();
      first.queue('排队前原稿');
      first.unmount();
      mockStreamStatus = idleStatus;
      const reopened = openTab('chat-a');
      expect(reopened.current()).toBe('');
    } finally {
      jest.useRealTimers();
    }
  });

  it('does not restore an autosaved queue item on reconnect after a form reset', () => {
    jest.useFakeTimers();
    try {
      const first = openTab('chat-a');
      first.show('chat-a', true);
      first.queue('已经排队');
      first.unmount();
      const resumed = openTab('chat-a');
      resumed.show('chat-a', true);
      expect(resumed.current()).toBe('');
    } finally {
      jest.useRealTimers();
    }
  });

  it('keeps drafts in their own tabs during concurrent continues and SSE cleanup', () => {
    const first = openTab('chat-a');
    first.type('甲的下条消息');
    first.continue();
    const second = openTab('chat-b');
    second.type('乙的下条消息');
    second.continue();
    second.finish();
    first.finish();
    expect(first.current()).toBe('甲的下条消息');
    expect(second.current()).toBe('乙的下条消息');
    expect(drafts.getDraft('chat-a')).toBe('甲的下条消息');
    expect(drafts.getDraft('chat-b')).toBe('乙的下条消息');
  });

  it('switches away from the unassigned first turn even before isSubmitting clears', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('甲的草稿');
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    tab.show('chat-b', true);
    expect(tab.current()).toBe('乙原稿');
    tab.show('chat-b', false);
    expect(tab.current()).toBe('乙原稿');
  });

  it('restores B even if saving the outgoing first draft fails', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('不能带到乙');
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    const failure = new DOMException('quota', 'QuotaExceededError');
    mockSetDraft.mockImplementationOnce(() => { throw failure; });
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    tab.show('chat-b', false);
    expect(tab.current()).toBe('乙原稿');
    expect(report).toHaveBeenCalledWith(failure);
    expect(mockToast).toHaveBeenCalledWith(expect.objectContaining({ status: 'error' }));
  });

  it('keeps the previous continue out of B before the submit flag resets', () => {
    const tab = openTab('chat-a');
    tab.type('甲的草稿');
    tab.continue();
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    tab.show('chat-b', true);
    expect(tab.current()).toBe('乙原稿');
    tab.show('chat-b', false);
    expect(tab.current()).toBe('乙原稿');
  });

  it.each(['', '乙原稿'])('never moves an unassigned first turn to B (draft=%s)', (draft) => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('甲的草稿');
    if (draft) {
      drafts.setDraft({ id: 'chat-b', value: draft });
    }
    tab.show('chat-b', false);
    expect(tab.current()).toBe(draft);
    expect(drafts.getDraft('chat-b')).toBe(draft);
  });

  it.each([true, false])('isolates a normal B send after unfinished A (same tab=%s)', (sameTab) => {
    const first = openTab(Constants.NEW_CONVO);
    first.show(Constants.NEW_CONVO, true);
    first.type('甲的草稿');
    const other = sameTab ? first : openTab('chat-b');
    if (sameTab) first.show('chat-b', false);
    other.show('chat-b', true);
    expect(other.current()).toBe('');
    other.show('chat-b', false);
    expect(other.current()).toBe('');
    expect(drafts.getDraft('chat-b')).toBe('');
    if (!sameTab) {
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
      first.show('chat-a', false);
      expect(first.current()).toBe('甲的草稿');
    }
  });

  it('does not restore an unowned legacy pending draft into a new send', () => {
    drafts.setDraft({ id: Constants.PENDING_CONVO, value: '甲的草稿' });
    const other = openTab('chat-b');
    other.show('chat-b', true);
    expect(other.current()).toBe('');
    other.show('chat-b', false);
    expect(other.current()).toBe('');
  });

  it('keeps the first draft when the new chat really receives its id', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('甲的草稿');
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    tab.show('chat-a', false);
    expect(tab.current()).toBe('甲的草稿');
  });
});
