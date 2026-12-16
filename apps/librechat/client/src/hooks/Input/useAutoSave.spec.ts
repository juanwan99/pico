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
  getDraft: jest.fn(),
  setDraft: jest.fn(),
}));

import React from 'react';
import { useForm } from 'react-hook-form';
import { TextDecoder, TextEncoder } from 'util';
import { renderHook, act } from '@testing-library/react';
import { useRecoilValue } from 'recoil';
import { Constants, LocalStorageKeys } from 'librechat-data-provider';
import { useChatFormContext } from '~/Providers';
import { useGetFiles } from '~/data-provider';
import { encodeBase64, getAskAnswerDraftId, getDraft, setDraft } from '~/utils';
import store from '~/store';
import { ContinueDraftContext, useAutoSave } from './useAutoSave';

let mockStreamStatus: { data?: { active: boolean }; isFetching: boolean };
let mockSubmittedFiles: { file_id: string }[] | undefined;
let mockResumeId: string | undefined;
let mockRunEnd: { conversationId: string } | null;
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
    sessionStorage.setItem('pico:pendingConvo', 'pending_first');
    mockGetDraft.mockImplementation(drafts.getDraft);
    mockSetDraft.mockImplementation(drafts.setDraft);
    (useGetFiles as jest.Mock).mockReturnValue({ data: uploads });
  });
  afterEach(() => { localStorage.clear(); sessionStorage.clear(); });

  function openTab(id: string) {
    const continued = { current: null as string | null };
    const textAreaRef = { current: document.createElement('textarea') };
    const textarea = textAreaRef.current;
    const form = {
      setValue: (_: string, value: string) => { textarea.value = value; },
      getValues: () => textarea.value,
    };
    const tab = renderHook(
      ({ conversationId, isSubmitting }) => {
        const methods = useForm({ defaultValues: { text: '' } });
        (useChatFormContext as jest.Mock).mockReturnValue({ ...methods, ...form });
        const [files, setFiles] = React.useState(new Map());
        useAutoSave({ conversationId, isSubmitting, textAreaRef, files, setFiles });
        return { files, setFiles, reset: methods.reset, setValue: methods.setValue };
      },
      {
        initialProps: { conversationId: id, isSubmitting: false },
        wrapper: ({ children }) =>
          React.createElement(ContinueDraftContext.Provider, { value: continued }, children),
      },
    );
    return {
      type: (text: string, file: typeof uploads[number]) => {
        textarea.value = text;
        act(() => tab.result.current.setFiles(new Map([[file.file_id, file]])));
      },
      continue: () => {
        continued.current = id;
        tab.rerender({ conversationId: id, isSubmitting: true });
      },
      show: (conversationId: string, isSubmitting: boolean) =>
        tab.rerender({ conversationId, isSubmitting }),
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
      current: () => [textarea.value, ...tab.result.current.files.keys()],
    };
  }

  it.each([true, false])('restores continue on reload and completion (cached files=%s)', (cached) => {
    const first = openTab('chat-a');
    first.type('留给下一轮', uploads[0]);
    first.continue();
    first.unmount();
    if (!cached) (useGetFiles as jest.Mock).mockReturnValue({ data: undefined });
    const resumed = openTab('chat-a');
    resumed.show('chat-a', true);
    if (!cached) {
      (useGetFiles as jest.Mock).mockReturnValue({ data: uploads });
      resumed.show('chat-a', true);
    }
    expect(resumed.current()).toEqual(['留给下一轮', 'alpha']);
    resumed.finish();
    expect(resumed.current()).toEqual(['留给下一轮', 'alpha']);
    expect(drafts.getDraft('chat-a')).toBe('留给下一轮');
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-a')).toBe('["alpha"]');
  });

  it('keeps the running draft on SSE navigation cleanup and resumes it on return', () => {
    const tab = openTab('chat-a');
    tab.type('留在甲', uploads[0]);
    tab.continue();
    tab.show('chat-a', false); // navigation closed the stream before B loaded
    const pending = `${Constants.PENDING_CONVO}:chat-a`;
    expect(drafts.getDraft(pending)).toBe('留在甲');
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(['']);
    tab.show('chat-a', false);
    mockStreamStatus = { data: { active: true }, isFetching: false };
    tab.show('chat-a', true);
    expect(tab.current()).toEqual(['留在甲', 'alpha']);
    tab.finish();
    expect(tab.current()).toEqual(['留在甲', 'alpha']);
    expect(drafts.getDraft(pending)).toBe('');
  });

  it('switches directly between two running drafts before resuming the destination', () => {
    const second = openTab('chat-b');
    second.type('乙的原稿', uploads[1]);
    second.continue();
    second.unmount();
    const tab = openTab('chat-a');
    tab.type('甲的原稿', uploads[0]);
    tab.continue();
    tab.show('chat-a', false);
    tab.show('chat-b', false);
    mockResumeId = 'chat-b';
    mockStreamStatus = { data: { active: true }, isFetching: false };
    tab.show('chat-b', true);
    expect(tab.current()).toEqual(['乙的原稿', 'beta']);
    expect(drafts.getDraft(`${Constants.PENDING_CONVO}:chat-b`)).toBe('乙的原稿');
    expect(drafts.getDraft(`${Constants.PENDING_CONVO}:chat-a`)).toBe('甲的原稿');
  });

  it('recovers edits after offline completion and retires the pending draft before a new send', () => {
    drafts.setDraft({ id: 'chat-a', value: '原稿' });
    const first = openTab('chat-a');
    first.type('原稿', uploads[0]);
    first.continue();
    first.type('修改后', uploads[1]);
    first.unmount();
    const pending = `${Constants.PENDING_CONVO}:chat-a`;
    expect(drafts.getDraft(pending)).toBe('修改后');
    const reopened = openTab('chat-a');
    mockStreamStatus = { data: { active: false }, isFetching: false };
    reopened.show('chat-a', false);
    expect(reopened.current()).toEqual(['修改后', 'beta']);
    expect(drafts.getDraft('chat-a')).toBe('修改后');
    expect(drafts.getDraft(pending)).toBe('');
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + pending)).toBeNull();
    reopened.show('chat-a', true);
    expect(reopened.current()).toEqual(['']);
  });

  it('does not restore a consumed attachment on return before the ordinary send ends', () => {
    const tab = openTab('chat-a');
    tab.type('发给甲', uploads[0]);
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-a')).toBe('["alpha"]');
    mockSubmittedFiles = [uploads[0]];
    tab.show('chat-a', true);
    expect(tab.current()).toEqual(['']);
    mockSubmittedFiles = undefined;
    tab.show('chat-a', false);
    tab.show('chat-b', false);
    tab.show('chat-a', false);
    mockResumeId = 'chat-a';
    tab.show('chat-a', true);
    expect(tab.current()).toEqual(['']);
    tab.finish();
    expect(tab.current()).toEqual(['']);
  });

  it('keeps the current draft when attaching to a running stream with no scoped draft', () => {
    drafts.setDraft({ id: 'chat-a', value: '保留原稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-a', '["alpha"]');
    const tab = openTab('chat-a');
    mockResumeId = 'chat-a';
    tab.show('chat-a', true);
    expect(tab.current()).toEqual(['保留原稿', 'alpha']);
    tab.finish();
    expect(tab.current()).toEqual(['保留原稿', 'alpha']);
  });

  it('does not revive the original draft after all its text and files were consumed', () => {
    jest.useFakeTimers();
    try {
      drafts.setDraft({ id: 'chat-a', value: '排队前原稿' });
      const first = openTab('chat-a');
      first.continue();
      first.queue('排队前原稿');
      first.unmount();
      mockStreamStatus = { data: { active: false }, isFetching: false };
      const reopened = openTab('chat-a');
      expect(reopened.current()).toEqual(['']);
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
      expect(resumed.current()).toEqual(['']);
    } finally {
      jest.useRealTimers();
    }
  });

  it('keeps drafts in their own tabs during concurrent continues and SSE cleanup', () => {
    const first = openTab('chat-a');
    first.type('甲的下条消息', uploads[0]);
    first.continue();
    const second = openTab('chat-b');
    second.type('乙的下条消息', uploads[1]);
    second.continue();
    second.finish();
    first.finish();
    expect(first.current()).toEqual(['甲的下条消息', 'alpha']);
    expect(second.current()).toEqual(['乙的下条消息', 'beta']);
    expect(drafts.getDraft('chat-a')).toBe('甲的下条消息');
    expect(drafts.getDraft('chat-b')).toBe('乙的下条消息');
  });

  it('switches away from the unassigned first turn even before isSubmitting clears', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('甲的草稿', uploads[0]);
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    tab.show('chat-b', true);
    expect(tab.current()).toEqual(['乙原稿', 'beta']);
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(['乙原稿', 'beta']);
  });

  it('restores B even if saving the outgoing first draft fails', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('不能带到乙', uploads[0]);
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    const failure = new DOMException('quota', 'QuotaExceededError');
    mockSetDraft.mockImplementationOnce(() => { throw failure; });
    const report = jest.spyOn(console, 'error').mockImplementation(() => {});
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(['乙原稿', 'beta']);
    expect(report).toHaveBeenCalledWith(failure);
    expect(mockToast).toHaveBeenCalledWith(expect.objectContaining({ status: 'error' }));
  });

  it('keeps the previous continue out of B before the submit flag resets', () => {
    const tab = openTab('chat-a');
    tab.type('甲的草稿', uploads[0]);
    tab.continue();
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    tab.show('chat-b', true);
    expect(tab.current()).toEqual(['乙原稿', 'beta']);
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(['乙原稿', 'beta']);
  });

  it.each(['', '乙原稿'])('never moves an unassigned first turn to B (draft=%s)', (draft) => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('甲的草稿', uploads[0]);
    if (draft) {
      drafts.setDraft({ id: 'chat-b', value: draft });
      localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    }
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(draft ? [draft, 'beta'] : ['']);
    expect(drafts.getDraft('chat-b')).toBe(draft);
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-b')).toBe(
      draft ? '["beta"]' : null,
    );
  });

  it.each([true, false])('isolates a normal B send after unfinished A (same tab=%s)', (sameTab) => {
    const first = openTab(Constants.NEW_CONVO);
    first.show(Constants.NEW_CONVO, true);
    first.type('甲的草稿', uploads[0]);
    const other = sameTab ? first : openTab('chat-b');
    if (sameTab) first.show('chat-b', false);
    other.show('chat-b', true);
    expect(other.current()).toEqual(['']);
    other.show('chat-b', false);
    expect(other.current()).toEqual(['']);
    expect(drafts.getDraft('chat-b')).toBe('');
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'chat-b')).toBeNull();
    if (!sameTab) {
      mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
      first.show('chat-a', false);
      expect(first.current()).toEqual(['甲的草稿', 'alpha']);
    }
  });

  it('does not restore an unowned legacy pending draft into a new send', () => {
    drafts.setDraft({ id: Constants.PENDING_CONVO, value: '甲的草稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + Constants.PENDING_CONVO, '["alpha"]');
    const other = openTab('chat-b');
    other.show('chat-b', true);
    expect(other.current()).toEqual(['']);
    other.show('chat-b', false);
    expect(other.current()).toEqual(['']);
  });

  it('keeps the first draft when the new chat really receives its id', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('甲的草稿', uploads[0]);
    mockGetMessages.mockReturnValue([{ conversationId: 'chat-a' }]);
    tab.show('chat-a', false);
    expect(tab.current()).toEqual(['甲的草稿', 'alpha']);
  });
});
