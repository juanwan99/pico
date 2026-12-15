import React from 'react';
import { renderHook, act } from '@testing-library/react';
import { EToolResources } from 'librechat-data-provider';

const mockShowToast = jest.fn();
const mockRouteFiles = jest.fn();
const mockOpenModal = jest.fn();
const mockSetFilesLoading = jest.fn();
const mockGetUploadOptions = jest.fn();

let mockUploadsDisabled = false;
let mockConversation: { endpoint?: string; agent_id?: string; assistant_id?: string } = {
  endpoint: 'openAI',
};

jest.mock('@librechat/client', () => ({
  useToastContext: () => ({ showToast: mockShowToast }),
}));

jest.mock('recoil', () => ({
  ...jest.requireActual('recoil'),
  useRecoilValue: jest.fn(() => true),
  useRecoilState: jest.fn(() => [undefined, jest.fn()]),
}));

jest.mock('~/store', () => ({
  __esModule: true,
  default: {
    enterToSend: { key: 'enterToSend' },
    customShortcuts: { key: 'customShortcuts' },
    activePromptByIndex: jest.fn(() => ({ key: 'activePrompt' })),
  },
}));

jest.mock('~/Providers/ChatContext', () => ({
  useChatContext: () => ({
    index: 0,
    conversation: mockConversation,
    isSubmitting: false,
    filesLoading: false,
    setFilesLoading: mockSetFilesLoading,
  }),
}));

jest.mock('~/Providers/AgentsMapContext', () => ({
  useAgentsMapContext: () => ({}),
}));

jest.mock('~/Providers/AssistantsMapContext', () => ({
  useAssistantsMapContext: () => ({}),
}));

jest.mock('~/Providers', () => ({
  useUploadModalContext: () => ({ openModal: mockOpenModal }),
}));

jest.mock('~/hooks/Files/useUploadOptions', () => ({
  __esModule: true,
  default: () => ({
    getOptions: mockGetUploadOptions,
    uploadsDisabled: mockUploadsDisabled,
  }),
}));

jest.mock('~/hooks/Files/useFileUploadRouter', () => ({
  __esModule: true,
  default: () => mockRouteFiles,
}));

jest.mock('~/hooks/Messages/useLatestMessage', () => ({
  useLatestMessageMeta: () => null,
}));

jest.mock('~/hooks/Conversations/useGetSender', () => ({
  __esModule: true,
  default: () => () => 'Pico',
}));

jest.mock('~/data-provider', () => ({
  useInteractionHealthCheck: () => jest.fn(),
}));

jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
}));

import useTextarea from '~/hooks/Input/useTextarea';

function makeClipboardData(files: File[], text = '', types?: string[]): DataTransfer {
  return {
    files,
    types: types ?? (files.length ? ['Files', 'text/plain'] : text ? ['text/plain'] : []),
    items: files.map((file) => ({ kind: 'file', type: file.type, getAsFile: () => file })),
    getData: (type: string) => (type === 'text/plain' || type === 'text' ? text : ''),
  } as unknown as DataTransfer;
}

describe('useTextarea Pico paste behavior', () => {
  let textarea: HTMLTextAreaElement;
  let textAreaRef: React.RefObject<HTMLTextAreaElement>;
  let submitButtonRef: React.RefObject<HTMLButtonElement>;

  beforeEach(() => {
    jest.clearAllMocks();
    mockUploadsDisabled = false;
    mockConversation = { endpoint: 'openAI' };
    mockGetUploadOptions.mockReturnValue([undefined, EToolResources.context]);
    Object.defineProperty(document, 'queryCommandSupported', {
      configurable: true,
      value: () => false,
    });

    textarea = document.createElement('textarea');
    document.body.appendChild(textarea);
    textAreaRef = { current: textarea };
    submitButtonRef = { current: document.createElement('button') };
  });

  afterEach(() => {
    textarea.remove();
  });

  function mountHook() {
    return renderHook(() =>
      useTextarea({
        textAreaRef,
        submitButtonRef,
        setIsScrollable: jest.fn(),
      }),
    );
  }

  it('pastes a screenshot image as a timestamped attachment via routeFiles', () => {
    const { result } = mountHook();
    const shot = new File(['png-bytes'], 'screenshot.png', { type: 'image/png' });
    const preventDefault = jest.fn();
    const stopImmediatePropagation = jest.fn();
    const event = {
      defaultPrevented: false,
      clipboardData: makeClipboardData([shot], 'screenshot.png'),
      preventDefault,
      nativeEvent: { stopImmediatePropagation },
    } as unknown as React.ClipboardEvent<HTMLTextAreaElement>;

    act(() => {
      result.current.handlePaste(event);
    });

    expect(preventDefault).toHaveBeenCalledTimes(1);
    expect(stopImmediatePropagation).toHaveBeenCalledTimes(1);
    expect(mockSetFilesLoading).toHaveBeenCalledWith(true);
    expect(mockRouteFiles).toHaveBeenCalledTimes(1);
    const [routedFiles, toolResource] = mockRouteFiles.mock.calls[0];
    expect(routedFiles).toHaveLength(1);
    expect(routedFiles[0].name).toMatch(/^clipboard_\d+_screenshot\.png$/);
    expect(routedFiles[0].type).toBe('image/png');
    expect(toolResource).toBeUndefined();
    expect(textarea.value).toBe('');
  });

  it('captures native document paste event once without duplicating on defaultPrevented', () => {
    mountHook();
    const shot = new File(['png'], 'capture.png', { type: 'image/png' });
    const nativeEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(nativeEvent, 'clipboardData', {
      value: makeClipboardData([shot]),
    });

    act(() => {
      textarea.dispatchEvent(nativeEvent);
    });

    expect(nativeEvent.defaultPrevented).toBe(true);
    expect(mockRouteFiles).toHaveBeenCalledTimes(1);
  });

  it('inserts plain text at cursor position when clipboard has text only', () => {
    const { result } = mountHook();
    textarea.value = 'hello world';
    textarea.selectionStart = 6;
    textarea.selectionEnd = 6;

    const preventDefault = jest.fn();
    const event = {
      defaultPrevented: false,
      clipboardData: makeClipboardData([], 'Pico '),
      preventDefault,
      nativeEvent: { stopImmediatePropagation: jest.fn() },
    } as unknown as React.ClipboardEvent<HTMLTextAreaElement>;

    act(() => {
      result.current.handlePaste(event);
    });

    expect(mockRouteFiles).not.toHaveBeenCalled();
    expect(textarea.value).toBe('hello Pico world');
    expect(textarea.selectionStart).toBe(11);
  });

  it('handles empty clipboard without throwing or inserting blank lines', () => {
    const { result } = mountHook();
    textarea.value = 'keep me';

    const emptyEvent = {
      defaultPrevented: false,
      clipboardData: makeClipboardData([], ''),
      preventDefault: jest.fn(),
      nativeEvent: { stopImmediatePropagation: jest.fn() },
    } as unknown as React.ClipboardEvent<HTMLTextAreaElement>;

    const nullClipboardEvent = {
      defaultPrevented: false,
      clipboardData: undefined,
      preventDefault: jest.fn(),
      nativeEvent: { stopImmediatePropagation: jest.fn() },
    } as unknown as React.ClipboardEvent<HTMLTextAreaElement>;

    expect(() => {
      act(() => {
        result.current.handlePaste(emptyEvent);
        result.current.handlePaste(nullClipboardEvent);
      });
    }).not.toThrow();

    expect(mockRouteFiles).not.toHaveBeenCalled();
    expect(mockShowToast).not.toHaveBeenCalled();
    expect(textarea.value).toBe('keep me');
  });

  it('shows error toast and clears loading when uploads are disabled or unsupported', () => {
    const { result } = mountHook();
    const shot = new File(['png'], 'shot.png', { type: 'image/png' });

    mockUploadsDisabled = true;
    const { result: disabledResult } = mountHook();
    act(() => {
      disabledResult.current.handlePaste({
        defaultPrevented: false,
        clipboardData: makeClipboardData([shot]),
        preventDefault: jest.fn(),
        nativeEvent: { stopImmediatePropagation: jest.fn() },
      } as unknown as React.ClipboardEvent<HTMLTextAreaElement>);
    });
    expect(mockShowToast).toHaveBeenCalledWith({
      message: 'com_ui_attach_error_disabled',
      status: 'error',
    });
    expect(mockSetFilesLoading).toHaveBeenLastCalledWith(false);
    expect(mockRouteFiles).not.toHaveBeenCalled();

    jest.clearAllMocks();
    mockUploadsDisabled = false;
    mockGetUploadOptions.mockReturnValue([]);
    act(() => {
      result.current.handlePaste({
        defaultPrevented: false,
        clipboardData: makeClipboardData([shot]),
        preventDefault: jest.fn(),
        nativeEvent: { stopImmediatePropagation: jest.fn() },
      } as unknown as React.ClipboardEvent<HTMLTextAreaElement>);
    });
    expect(mockShowToast).toHaveBeenCalledWith({
      message: 'com_error_files_unsupported',
      status: 'error',
    });
    expect(mockSetFilesLoading).toHaveBeenLastCalledWith(false);
    expect(mockRouteFiles).not.toHaveBeenCalled();
  });
});
