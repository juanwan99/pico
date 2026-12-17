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
import { useForm } from 'react-hook-form';
import { TextDecoder, TextEncoder } from 'util';
import { renderHook, act } from '@testing-library/react';
import { RecoilRoot, useRecoilState, useRecoilValue } from 'recoil';
import { Constants, EndpointURLs, LocalStorageKeys, request } from 'librechat-data-provider';
import { useChatFormContext } from '~/Providers';
import { useGetFiles } from '~/data-provider';
import { encodeBase64, getAskAnswerDraftId, getDraft, setDraft } from '~/utils';
import store from '~/store';
import families from '~/store/families';
import useFileDeletion from '~/hooks/Files/useFileDeletion';
import useUpdateFiles from '~/hooks/Files/useUpdateFiles';
import { useAutoSave } from './useAutoSave';

let mockStreamStatus: { data?: { active: boolean }; isFetching: boolean };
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
  afterEach(() => { localStorage.clear(); sessionStorage.clear(); });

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
      ({ conversationId, isSubmitting, draftId }) => {
        const methods = useForm({ defaultValues: { text: '' } });
        (useChatFormContext as jest.Mock).mockReturnValue({ ...methods, ...form });
        const [files, setFiles] = React.useState(new Map());
        useAutoSave({ conversationId, isSubmitting, draftId, textAreaRef, files, setFiles });
        const updates = useUpdateFiles(setFiles);
        return { files, setFiles, ...updates, reset: methods.reset, setValue: methods.setValue };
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
      finish: () => {
        mockRunEnd = { conversationId: id };
        drafts.clearAllDrafts(id);
        tab.rerender({ conversationId: id, isSubmitting: false });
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
      send: () => {
        textarea.value = '';
        act(() => {
          tab.result.current.reset();
          tab.result.current.setFiles(new Map());
          tab.rerender({ conversationId: id, isSubmitting: true });
        });
      },
      current: () => textarea.value,
      fileIds: () => Array.from(tab.result.current.files.keys()),
      setFiles: tab.result.current.setFiles,
      addFile: tab.result.current.addFile,
      updateFileById: tab.result.current.updateFileById,
      file: (key: string) => tab.result.current.files.get(key),
    };
  }

  const fileKey = (id: string) => LocalStorageKeys.FILES_DRAFT + id;
  const pendingFiles = fileKey(`${Constants.PENDING_CONVO}:request-a`);
  const pendingA = fileKey(`${Constants.PENDING_CONVO}:chat-a`);

  it('opens and switches existing chats with the composer’s Recoil files atom', () => {
    localStorage.setItem(fileKey('chat-a'), JSON.stringify(['alpha']));
    const tab = renderHook(
      (conversationId: string) => {
        const [files, setFiles] = useRecoilState(families.filesByIndex(0));
        useAutoSave({ conversationId, files, setFiles });
        return Array.from(files.keys());
      },
      { initialProps: 'chat-a', wrapper: RecoilRoot },
    );
    expect(tab.result.current).toEqual(['alpha']);
    tab.rerender('chat-b');
    expect(tab.result.current).toEqual([]);
    tab.rerender('chat-a');
    expect(tab.result.current).toEqual(['alpha']);
  });

  function startFirstTurn(clientRequestId: string, conversationId: string) {
    const adapter = jest.replaceProperty(axios.defaults, 'adapter', async (config) => ({
      config, status: 200, statusText: 'OK', headers: {},
      data: { conversationId, streamId: conversationId, status: 'started' },
    }));
    const started = request.post(`${EndpointURLs.agents}/agents`, { clientRequestId });
    adapter.restore();
    return started;
  }

  it.each([false, true])('keeps first-turn files apart from B (still submitting=%s)', async (busy) => {
    localStorage.setItem(fileKey('chat-b'), JSON.stringify(['beta']));
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    const started = startFirstTurn('request-a', 'chat-a');
    tab.type('', uploads[0]);
    mockRequestId = undefined;
    mockGetMessages.mockReturnValue([]);
    tab.show('chat-b', busy);
    expect(tab.fileIds()).toEqual(['beta']);
    tab.show('chat-b', false);
    await started;
    expect(localStorage.getItem(fileKey('chat-b'))).toBe(JSON.stringify(['beta']));
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual(['alpha']);
    mockResumeId = 'chat-a';
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha']);
    expect(localStorage.getItem(pendingFiles)).toBeNull();
  });

  it('saves later file edits under the returned id before the composer switches', async () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    await startFirstTurn('request-a', 'chat-a');
    tab.type('', uploads[0]);
    tab.unmount();
    mockRequestId = undefined;
    expect(openTab('chat-a').fileIds()).toEqual(['alpha']);
    expect(localStorage.getItem(pendingFiles)).toBeNull();
  });

  it.each([false, true])('reads B’s pending files on delayed reconnect (new upload=%s)', (add) => {
    const pendingB = fileKey(`${Constants.PENDING_CONVO}:chat-b`);
    localStorage.setItem(pendingB, JSON.stringify(['beta']));
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockRequestId = undefined;
    tab.show('chat-b', true); // A's submitting flag has not reset yet.
    tab.show('chat-b', false);
    const uploading = { file_id: 'tmp', size: 3, progress: 0.4 };
    if (add) act(() => tab.addFile(uploading));
    mockResumeId = 'chat-b';
    mockStreamStatus = { data: { active: true }, isFetching: false };
    tab.show('chat-b', true);
    const expected = add ? ['beta', 'tmp'] : ['beta'];
    expect(tab.fileIds()).toEqual(expected);
    if (add) expect(tab.file('tmp')).toBe(uploading);
    expect(localStorage.getItem(pendingB)).toBe(JSON.stringify(expected));
    expect(localStorage.getItem(pendingFiles)).toBe(JSON.stringify(['alpha']));
  });

  it('opens B’s pending attachments while A is submitting and settles them after offline completion', () => {
    const pendingB = fileKey(`${Constants.PENDING_CONVO}:chat-b`);
    localStorage.setItem(pendingB, JSON.stringify(['beta']));
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockRequestId = undefined;
    tab.show('chat-b', true);
    expect(tab.fileIds()).toEqual(['beta']);
    tab.show('chat-b', false);
    expect(localStorage.getItem(pendingB)).toBe(JSON.stringify(['beta']));
    mockStreamStatus = { data: { active: false }, isFetching: false };
    tab.show('chat-b', false);
    expect(tab.fileIds()).toEqual(['beta']);
    expect(localStorage.getItem(fileKey('chat-b'))).toBe(JSON.stringify(['beta']));
    expect(localStorage.getItem(pendingB)).toBeNull();
    expect(localStorage.getItem(pendingFiles)).toBe(JSON.stringify(['alpha']));
  });

  it('saves edits and finishes from the open draft without rereading the source key', () => {
    const tab = openTab('chat-a');
    const read = jest.spyOn(Storage.prototype, 'getItem');
    tab.type('', uploads[0]);
    tab.continue();
    tab.type('', uploads[1]);
    tab.finish();
    expect(read).not.toHaveBeenCalledWith(fileKey('chat-a'));
    expect(read).not.toHaveBeenCalledWith(pendingA);
    expect(tab.fileIds()).toEqual(['beta']);
    expect(localStorage.getItem(fileKey('chat-a'))).toBe(JSON.stringify(['beta']));
    expect(localStorage.getItem(pendingA)).toBeNull();
  });

  it.each(['before assignment', 'before finish', 'after finish'])(
    'removes a migrated upload without deleting the file (progress reaches 1 %s)',
    async (completion) => {
      const tab = openTab(Constants.NEW_CONVO);
      tab.send();
      const started = startFirstTurn('request-a', 'chat-a');
      act(() => tab.addFile({ file_id: 'tmp', size: 1, progress: 0.4 }));
      const complete = () =>
        act(() => tab.updateFileById('tmp', { file_id: 'alpha', temp_file_id: 'tmp', progress: 1 }));
      if (completion === 'before assignment') complete();
      await started;
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
      tab.show('chat-a', true);
      if (completion === 'before finish') complete();
      if (completion === 'after finish') {
        // The upload succeeds 300 ms before useFileHandling applies its final ID.
        const uploaded = { ...uploads[0], temp_file_id: 'tmp', filepath: '/uploads/alpha' };
        (useGetFiles as jest.Mock).mockReturnValue({ data: [uploaded] });
        act(() => tab.updateFileById('tmp', { progress: 0.9, filepath: uploaded.filepath }));
      }
      mockRunEnd = { conversationId: 'chat-a' };
      drafts.clearAllDrafts('chat-a');
      tab.show('chat-a', false);
      if (completion === 'after finish') complete();
      expect(tab.file('tmp')).toMatchObject({ file_id: 'alpha', progress: 1 });
      const mutateAsync = jest.fn();
      const removal = renderHook(() => useFileDeletion({ mutateAsync }));
      act(() => removal.result.current.deleteFile({ file: tab.file('tmp'), setFiles: tab.setFiles }));
      removal.unmount(); // Removing the last file flushes the debounced batch.
      expect(tab.fileIds()).toEqual([]);
      expect(localStorage.getItem(fileKey('chat-a'))).toBeNull();
      expect(mutateAsync).not.toHaveBeenCalled();
    },
  );

  it('only binds a first-turn response to its own request after both tabs close', async () => {
    const first = openTab(Constants.NEW_CONVO);
    first.send();
    first.type('', uploads[0]);
    mockRequestId = 'request-b';
    const second = openTab(Constants.NEW_CONVO);
    second.send();
    second.type('', uploads[1]);
    const b = startFirstTurn('request-b', 'chat-b');
    const a = startFirstTurn('request-a', 'chat-a');
    first.unmount();
    second.unmount();
    mockRequestId = undefined;
    await Promise.all([b, a]);
    expect(openTab('chat-a').fileIds()).toEqual(['alpha']);
    expect(openTab('chat-b').fileIds()).toEqual(['beta']);
  });

  it('keeps the in-flight upload entry when the first turn receives its id', async () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    const started = startFirstTurn('request-a', 'chat-a');
    const uploading = { file_id: 'tmp', bytes: 3, progress: 0.4 };
    tab.type('', uploading);
    await started;
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    tab.show('chat-a', true);
    expect(tab.file('tmp')).toBe(uploading);
    mockRunEnd = { conversationId: 'chat-a' };
    tab.show('chat-a', false);
    expect(tab.file('tmp')).toBe(uploading);
    expect(localStorage.getItem(fileKey('chat-a'))).toBe(JSON.stringify(['tmp']));
  });

  it('never stages files consumed by an ordinary send under the pending key', () => {
    const tab = openTab('chat-a');
    tab.type('发出这条', uploads[0]);
    const save = jest.spyOn(Storage.prototype, 'setItem');
    tab.send();
    expect(save).not.toHaveBeenCalledWith(pendingA, JSON.stringify(['alpha']));
    expect(localStorage.getItem(fileKey('chat-a'))).toBeNull();
    tab.finish();
    expect(tab.fileIds()).toEqual([]);
  });

  it('recovers a first-turn upload that completes after returning from B', async () => {
    (useGetFiles as jest.Mock).mockReturnValue({ data: [uploads[1]] });
    localStorage.setItem(fileKey('chat-b'), JSON.stringify(['beta']));
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    const started = startFirstTurn('request-a', 'chat-a');
    const uploading = { file_id: 'tmp', bytes: 1, progress: 0.4 };
    tab.type('', uploading);
    mockRequestId = undefined;
    mockGetMessages.mockReturnValue([]);
    tab.show('chat-b', false);
    await started;
    expect(tab.fileIds()).toEqual(['beta']);
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual([]);
    expect(localStorage.getItem(pendingA)).toBe(JSON.stringify(['tmp']));
    mockResumeId = 'chat-a';
    tab.show('chat-a', true);
    const completed = { ...uploads[0], temp_file_id: 'tmp' };
    (useGetFiles as jest.Mock).mockReturnValue({ data: [completed, uploads[1]] });
    tab.show('chat-a', true);
    expect(tab.file('tmp')).toMatchObject({ ...completed, progress: 1 });
    tab.show('chat-b', false);
    expect(tab.fileIds()).toEqual(['beta']);
  });

  it('keeps attachment order when the second upload finishes after the first is restored', () => {
    localStorage.setItem(pendingA, JSON.stringify(['alpha', 'tmp']));
    const tab = openTab('chat-a');
    expect(tab.fileIds()).toEqual(['alpha']);
    (useGetFiles as jest.Mock).mockReturnValue({
      data: [{ ...uploads[1], temp_file_id: 'tmp' }, uploads[0]],
    });
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha', 'tmp']);
    expect(localStorage.getItem(pendingA)).toBe(JSON.stringify(['alpha', 'tmp']));
  });

  it('retains an unresolved id without reviving a removed attachment after run end', () => {
    localStorage.setItem(pendingA, JSON.stringify(['alpha', 'tmp']));
    const tab = openTab('chat-a');
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha']);
    tab.type('', uploads[1]);
    tab.finish();
    expect(localStorage.getItem(pendingA)).toBeNull();
    expect(localStorage.getItem(fileKey('chat-a'))).toBe(JSON.stringify(['tmp', 'beta']));
    (useGetFiles as jest.Mock).mockReturnValue({ data: [...uploads, { file_id: 'tmp', bytes: 2 }] });
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual(['tmp', 'beta']);
  });

  it('merges a running draft with an upload started while waiting for the file list', () => {
    localStorage.setItem(pendingA, JSON.stringify(['alpha']));
    (useGetFiles as jest.Mock).mockReturnValue({ data: undefined });
    const tab = openTab('chat-a');
    const uploading = { file_id: 'beta', bytes: 1, progress: 0.4 };
    tab.type('', uploading);
    expect(tab.file('beta')).toBe(uploading);
    expect(localStorage.getItem(pendingA)).toBe(JSON.stringify(['alpha', 'beta']));
    (useGetFiles as jest.Mock).mockReturnValue({ data: uploads });
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha', 'beta']);
    expect(tab.file('beta')).toBe(uploading);
  });

  it('waits for the file list on reload before writing the running draft', () => {
    localStorage.setItem(pendingA, JSON.stringify(['alpha']));
    mockRequestId = undefined;
    (useGetFiles as jest.Mock).mockReturnValue({ data: undefined });
    const tab = openTab('chat-a');
    mockResumeId = 'chat-a';
    tab.show('chat-a', true);
    expect(localStorage.getItem(pendingA)).toBe(JSON.stringify(['alpha']));
    (useGetFiles as jest.Mock).mockReturnValue({ data: uploads });
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha']);
    expect(localStorage.getItem(pendingA)).toBe(JSON.stringify(['alpha']));
  });

  it('restores files alone when returning to a running chat before reconnect', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    tab.show('chat-a', true);
    tab.show('chat-b', false);
    expect(tab.fileIds()).toEqual([]);
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual(['alpha']);
    tab.show('chat-a', true);
    expect(tab.fileIds()).toEqual(['alpha']);
  });

  it.each([false, true])('moves files to the confirmed first chat (assigned mid-run=%s)', (busy) => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    if (busy) tab.show('chat-a', true);
    mockRunEnd = { conversationId: 'chat-a' };
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual(['alpha']);
    expect(localStorage.getItem(fileKey('chat-a'))).toBe(JSON.stringify(['alpha']));
    expect(localStorage.getItem(pendingFiles)).toBeNull();
    tab.type('', uploads[1]);
    tab.show('chat-b', false);
    tab.show('chat-a', false);
    expect(tab.fileIds()).toEqual(['beta']);
  });

  it('keeps two running first turns separate on /c/new', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    mockRequestId = 'request-b';
    tab.send();
    expect(tab.fileIds()).toEqual([]);
    tab.type('', uploads[1]);
    mockRequestId = 'request-a';
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual(['alpha']);
    expect(localStorage.getItem(fileKey(`${Constants.PENDING_CONVO}:request-b`))).toBe(
      JSON.stringify(['beta']),
    );
  });

  it('does not adopt another new tab’s unsent file when starting a first turn', () => {
    const first = openTab(Constants.NEW_CONVO);
    const second = openTab(Constants.NEW_CONVO);
    first.type('', uploads[0]);
    mockRequestId = 'request-b';
    second.send();
    expect(second.fileIds()).toEqual([]);
    expect(localStorage.getItem(fileKey(`${Constants.PENDING_CONVO}:request-b`))).toBeNull();
    mockRequestId = 'request-a';
    first.send();
    expect(first.fileIds()).toEqual([]);
  });

  it('keeps existing attachments when the first turn has no pending files', () => {
    localStorage.setItem(fileKey('chat-b'), JSON.stringify(['alpha', 'beta']));
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.show('chat-b', false);
    expect(tab.fileIds()).toEqual(['alpha', 'beta']);
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual([]);
    expect(localStorage.getItem(fileKey('chat-b'))).toBe(JSON.stringify(['alpha', 'beta']));
  });

  it('swaps ask-answer files without moving the pending attachments', () => {
    const askId = getAskAnswerDraftId('action-1');
    const tab = openTab(Constants.NEW_CONVO);
    tab.send();
    tab.type('', uploads[0]);
    tab.show(Constants.NEW_CONVO, true, askId);
    expect(tab.fileIds()).toEqual([]);
    tab.type('', uploads[1]);
    tab.show(Constants.NEW_CONVO, true);
    expect(tab.fileIds()).toEqual(['alpha']);
    expect(localStorage.getItem(fileKey(askId))).toBe(JSON.stringify(['beta']));
  });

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
    mockStreamStatus = { data: { active: false }, isFetching: false };
    reopened.show('chat-a', false);
    expect(reopened.current()).toBe('修改后');
    expect(drafts.getDraft('chat-a')).toBe('修改后');
    expect(drafts.getDraft(pending)).toBe('');
    reopened.send();
    expect(reopened.current()).toBe('');
  });

  it.each([true, false])(
    'keeps the next text and attachment through queue drain and reconnect (queued files=%s)',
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
      expect(tab.file('beta')).toMatchObject({ ...uploads[1], attached: true });
      expect(localStorage.getItem(pendingA)).toBe(JSON.stringify(['beta']));
      expect(localStorage.getItem(fileKey('chat-a'))).toBeNull();
      const pending = `${Constants.PENDING_CONVO}:chat-a`;
      expect(drafts.getDraft(pending)).toBe('留给下一条的文字');
      tab.show('chat-a', false);
      tab.show('chat-b', false);
      expect(tab.current()).toBe('');
      tab.show('chat-a', false);
      mockResumeId = 'chat-a';
      tab.show('chat-a', true);
      expect(tab.current()).toBe('留给下一条的文字');
      expect(tab.fileIds()).toEqual(['beta']);
      tab.finish();
      expect(localStorage.getItem(fileKey('chat-a'))).toBe(JSON.stringify(['beta']));
      expect(localStorage.getItem(pendingA)).toBeNull();
      expect(drafts.getDraft('chat-a')).toBe('留给下一条的文字');
      expect(drafts.getDraft(pending)).toBe('');
    },
  );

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
      mockStreamStatus = { data: { active: false }, isFetching: false };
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
