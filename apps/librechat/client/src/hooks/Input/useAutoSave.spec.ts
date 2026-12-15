jest.mock('recoil', () => ({
  ...jest.requireActual('recoil'),
  useRecoilValue: jest.fn(),
}));

const mockToast = jest.fn();
jest.mock('@librechat/client', () => ({ useToastContext: () => ({ showToast: mockToast }) }));

jest.mock('~/store', () => ({
  saveDrafts: { key: 'saveDrafts', default: true },
}));

jest.mock('~/Providers', () => ({
  useChatFormContext: jest.fn(),
}));

jest.mock('~/data-provider', () => ({
  useGetFiles: jest.fn(),
}));

jest.mock('~/utils', () => ({
  ...jest.requireActual('~/utils/drafts'),
  getDraft: jest.fn(),
  setDraft: jest.fn(),
}));

import React from 'react';
import { TextDecoder, TextEncoder } from 'util';
import { renderHook, act } from '@testing-library/react';
import { useRecoilValue } from 'recoil';
import { Constants, LocalStorageKeys } from 'librechat-data-provider';
import { useChatFormContext } from '~/Providers';
import { useGetFiles } from '~/data-provider';
import { encodeBase64, getAskAnswerDraftId, getDraft, setDraft } from '~/utils';
import store from '~/store';
import { useAutoSave } from './useAutoSave';

const mockSetValue = jest.fn();
const mockGetDraft = getDraft as jest.Mock;
const mockSetDraft = setDraft as jest.Mock;

const makeTextAreaRef = (value = '') =>
  ({
    current: { value, addEventListener: jest.fn(), removeEventListener: jest.fn() },
  }) as unknown as React.RefObject<HTMLTextAreaElement>;

beforeEach(() => {
  (useRecoilValue as jest.Mock).mockImplementation((atom) => {
    if (atom === store.saveDrafts) return true;
    return undefined;
  });
  (useChatFormContext as jest.Mock).mockReturnValue({ setValue: mockSetValue });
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
  const pendingTextKey = `${LocalStorageKeys.TEXT_DRAFT}${Constants.PENDING_CONVO}`;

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

  it('keeps a live chat draft separate from pending while answering a question', () => {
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
      id: 'convo-1',
      value: 'mid-run typing',
    });
    expect(localStorage.getItem(pendingTextKey)).toBe(encodeBase64('pre-pause draft'));
    expect(localStorage.getItem(`${LocalStorageKeys.TEXT_DRAFT}${askDraftId}`)).toBeNull();
  });

  it('restores the stashed draft when the question resolves', () => {
    mockGetDraft.mockImplementation((id: string) =>
      id === 'convo-1' ? 'pre-pause draft' : '',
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
    // the 25ms debounce window. The in-flight write must not resurrect it.
    textAreaRef.current!.value = '';
    act(() => {
      jest.advanceTimersByTime(50);
    });

    expect(mockSetDraft).toHaveBeenLastCalledWith({
      id: 'convo-1',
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
    sessionStorage.setItem('pico:pendingConvo', 'pending_first');
    mockGetDraft.mockImplementation(drafts.getDraft);
    mockSetDraft.mockImplementation(drafts.setDraft);
    (useGetFiles as jest.Mock).mockReturnValue({ data: uploads });
  });
  afterEach(() => { localStorage.clear(); sessionStorage.clear(); });

  function openTab(id: string) {
    const textAreaRef = makeTextAreaRef();
    const textarea = textAreaRef.current!;
    const form = {
      setValue: (_: string, value: string) => { textarea.value = value; },
      getValues: () => textarea.value,
    };
    const tab = renderHook(
      ({ conversationId, isSubmitting }) => {
        (useChatFormContext as jest.Mock).mockReturnValue(form);
        const [files, setFiles] = React.useState(new Map());
        useAutoSave({ conversationId, isSubmitting, textAreaRef, files, setFiles });
        return { files, setFiles };
      },
      { initialProps: { conversationId: id, isSubmitting: false } },
    );
    return {
      type: (text: string, file: typeof uploads[number]) => {
        textarea.value = text;
        act(() => tab.result.current.setFiles(new Map([[file.file_id, file]])));
      },
      show: (conversationId: string, isSubmitting: boolean) =>
        tab.rerender({ conversationId, isSubmitting }),
      current: () => [textarea.value, ...tab.result.current.files.keys()],
    };
  }

  it('isolates two simultaneous first sends before either tab has an assigned id', () => {
    const a = openTab(Constants.NEW_CONVO);
    a.show(Constants.NEW_CONVO, true);
    a.type('甲的草稿', uploads[0]);
    sessionStorage.setItem('pico:pendingConvo', 'pending_second');
    const b = openTab(Constants.NEW_CONVO);
    b.show(Constants.NEW_CONVO, true);
    expect(b.current()).toEqual(['']);
    b.type('乙的草稿', uploads[1]);
    b.show('chat-b', false);
    sessionStorage.setItem('pico:pendingConvo', 'pending_first');
    a.show('chat-a', false);
    expect(a.current()).toEqual(['甲的草稿', 'alpha']);
    expect(b.current()).toEqual(['乙的草稿', 'beta']);
  });

  it('clears the last composer and restores the target even when saving throws', () => {
    const tab = openTab('chat-a');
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

  it('keeps two live tabs separate through simultaneous generation and SSE cleanup', () => {
    const first = openTab('chat-a');
    first.type('甲的下条消息', uploads[0]);
    first.show('chat-a', true);
    const second = openTab('chat-b');
    second.type('乙的下条消息', uploads[1]);
    second.show('chat-b', true);
    drafts.clearAllDrafts('chat-b');
    second.show('chat-b', false);
    drafts.clearAllDrafts('chat-a');
    first.show('chat-a', false);
    expect(first.current()).toEqual(['甲的下条消息', 'alpha']);
    expect(second.current()).toEqual(['乙的下条消息', 'beta']);
    expect(drafts.getDraft('chat-a')).toBe('甲的下条消息');
    expect(drafts.getDraft('chat-b')).toBe('乙的下条消息');
  });

  it('keeps live edits if another tab replaces pending before the first id arrives', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('正在输入', uploads[0]);
    drafts.setDraft({ id: Constants.PENDING_CONVO, value: '别页的文字' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + Constants.PENDING_CONVO, '["beta"]');
    tab.show('chat-a', false);
    expect(tab.current()).toEqual(['正在输入', 'alpha']);
    expect(drafts.getDraft('chat-a')).toBe('正在输入');
  });

  it('retires the matching pending draft when live edits move to the assigned id', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    tab.type('自己的草稿', uploads[0]);
    drafts.setDraft({ id: 'pending_first', value: '自己的草稿' });
    tab.show('chat-a', false);
    expect(tab.current()).toEqual(['自己的草稿', 'alpha']);
    expect(drafts.getDraft('pending_first')).toBe('');
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'pending_first')).toBeNull();
  });

  it('moves pending once when both the live composer and assigned id are empty', () => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    drafts.setDraft({ id: 'pending_first', value: '原稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'pending_first', '["alpha"]');
    tab.show('chat-a', false);
    expect(tab.current()).toEqual(['原稿', 'alpha']);
    expect(drafts.getDraft('pending_first')).toBe('');
    expect(localStorage.getItem(LocalStorageKeys.FILES_DRAFT + 'pending_first')).toBeNull();
  });

  it.each(['text', 'files'])('does not migrate shared pending over target %s', (staged) => {
    const tab = openTab(Constants.NEW_CONVO);
    tab.show(Constants.NEW_CONVO, true);
    drafts.setDraft({ id: Constants.PENDING_CONVO, value: '别页的文字' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + Constants.PENDING_CONVO, '["alpha"]');
    if (staged === 'text') drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    else localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(staged === 'text' ? ['乙原稿'] : ['', 'beta']);
  });

  it.each(['甲正在输入', '问'])('keeps staged text (%s) and files across navigation', (text) => {
    const tab = openTab('chat-a');
    tab.show('chat-a', true);
    tab.type(text, uploads[0]);
    drafts.setDraft({ id: 'chat-b', value: '乙原稿' });
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + 'chat-b', '["beta"]');
    tab.show('chat-b', false);
    expect(tab.current()).toEqual(['乙原稿', 'beta']);
    tab.show('chat-a', false);
    expect(tab.current()).toEqual([text, 'alpha']);
  });
});
