import { act, renderHook } from '@testing-library/react';
import { useRecoilValue, useSetRecoilState } from 'recoil';
import { useChatContext, useChatFormContext, useAddedChatContext } from '~/Providers';
import { useGetLatestMessage } from '~/hooks/Messages/useLatestMessage';
import { useAuthContext } from '~/hooks/AuthContext';
import useSubmitMessage from '../useSubmitMessage';

const mockSetActivePrompt = jest.fn();

jest.mock('~/components/Chat/Input/WorkspaceSelector', () => ({
  workspaceContextPrefix: jest.fn(() => ''),
}));

jest.mock('recoil', () => ({
  useRecoilValue: jest.fn(),
  useSetRecoilState: jest.fn(),
}));

jest.mock('librechat-data-provider', () => ({
  replaceSpecialVars: jest.fn(({ text }) => text),
}));

jest.mock('~/Providers', () => ({
  useChatContext: jest.fn(),
  useChatFormContext: jest.fn(),
  useAddedChatContext: jest.fn(),
}));

jest.mock('~/hooks/AuthContext', () => ({
  useAuthContext: jest.fn(),
}));

jest.mock('~/hooks/Messages/useLatestMessage', () => ({
  useGetLatestMessage: jest.fn(),
}));

jest.mock('~/store', () => ({
  __esModule: true,
  default: {
    autoSendPrompts: 'autoSendPrompts',
    activePromptByIndex: jest.fn(() => 'activePromptByIndex'),
  },
}));

const mockUseRecoilValue = useRecoilValue as jest.Mock;
const mockUseSetRecoilState = useSetRecoilState as jest.Mock;
const mockUseChatContext = useChatContext as jest.Mock;
const mockUseChatFormContext = useChatFormContext as jest.Mock;
const mockUseAddedChatContext = useAddedChatContext as jest.Mock;
const mockUseAuthContext = useAuthContext as jest.Mock;
const mockUseGetLatestMessage = useGetLatestMessage as jest.Mock;

describe('useSubmitMessage', () => {
  const ask = jest.fn();
  const reset = jest.fn();
  const setMessages = jest.fn();
  const getMessages = jest.fn();

  beforeEach(() => {
    jest.clearAllMocks();
    mockUseRecoilValue.mockReturnValue(false);
    mockUseSetRecoilState.mockReturnValue(mockSetActivePrompt);
    mockUseAuthContext.mockReturnValue({ user: { id: 'user-1' } });
    mockUseAddedChatContext.mockReturnValue({ conversation: null });
    mockUseChatFormContext.mockReturnValue({ reset, getValues: jest.fn(() => '') });
    mockUseGetLatestMessage.mockReturnValue(() => ({ messageId: 'assistant-message' }));
    getMessages.mockReturnValue([{ messageId: 'assistant-message' }]);
    mockUseChatContext.mockReturnValue({
      ask,
      index: 0,
      getMessages,
      setMessages,
    });
  });

  it.each(['继续', '普通消息'])('never rebinds an unfinished new chat to an existing chat (%s)', (text) => {
    sessionStorage.setItem('pico:pendingConvo', 'pending_first');
    mockUseChatContext.mockReturnValue({
      ask, index: 0, getMessages, setMessages, conversation: { conversationId: 'mobile-b' },
    });
    ask.mockReturnValue(true);
    const { result } = renderHook(() => useSubmitMessage());
    act(() => { result.current.submitMessage({ text }); });
    expect(ask).toHaveBeenCalled();
    expect(sessionStorage.getItem('pico:rebindTo')).toBeNull();
    expect(sessionStorage.getItem('pico:rebindFrom')).toBeNull();
    expect(sessionStorage.getItem('pico:pendingConvo')).toBe('pending_first');
  });

  it('propagates blocked submits so direct callers can preserve their text', () => {
    ask.mockReturnValue(false);

    const { result } = renderHook(() => useSubmitMessage());

    let submitted: false | void = undefined;
    act(() => {
      submitted = result.current.submitMessage({ text: 'dictated follow-up' });
    });

    expect(submitted).toBe(false);
    expect(reset).not.toHaveBeenCalled();
  });

  it('reports an over-limit message as not sent so callers keep the text (#1798)', () => {
    const alert = jest.spyOn(window, 'alert').mockImplementation(() => {});
    const { result } = renderHook(() => useSubmitMessage());

    let submitted: false | void = undefined;
    act(() => {
      submitted = result.current.submitMessage({ text: '材'.repeat(100001) });
    });

    expect(alert).toHaveBeenCalledTimes(1);
    expect(submitted).toBe(false);
    expect(ask).not.toHaveBeenCalled();
    expect(reset).not.toHaveBeenCalled();
    alert.mockRestore();
  });

  it('reads the tail at call time and appends it to root when missing', () => {
    const rootMessages = [{ messageId: 'root-user' }];
    const latest = { messageId: 'assistant-tail', text: 'tail' };
    const reader = jest.fn(() => latest);
    mockUseGetLatestMessage.mockReturnValue(reader);
    getMessages.mockReturnValue(rootMessages);
    ask.mockReturnValue(true);

    const { result } = renderHook(() => useSubmitMessage());
    act(() => {
      result.current.submitMessage({ text: 'hello' });
    });

    expect(reader).toHaveBeenCalled();
    expect(setMessages).toHaveBeenCalledWith([...rootMessages, latest]);
    expect(ask).toHaveBeenCalled();
    expect(reset).toHaveBeenCalled();
  });

  it('says browser storage could not be read and keeps the text (#1799)', () => {
    mockUseChatContext.mockReturnValue({
      ask, index: 0, getMessages, setMessages, conversation: { chatProjectId: 'p-1' },
    });
    const getItem = jest.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('denied', 'SecurityError');
    });
    const alert = jest.spyOn(window, 'alert').mockImplementation(() => undefined);
    try {
      const { result } = renderHook(() => useSubmitMessage());
      let submitted: false | void = undefined;
      act(() => {
        submitted = result.current.submitMessage({ text: '整理本周作业' });
      });
      expect(submitted).toBe(false);
      expect(alert).toHaveBeenCalledWith(
        '浏览器存储读不出来，项目指令等上下文拼不上，这条没发出去，可调整浏览器设置后重发。',
      );
      expect(ask).not.toHaveBeenCalled();
      expect(reset).not.toHaveBeenCalled();
    } finally {
      getItem.mockRestore();
      alert.mockRestore();
    }
  });

  it('lets an error that is not a storage refusal through instead of calling it one (#1799)', () => {
    mockUseChatContext.mockReturnValue({
      ask, index: 0, getMessages, setMessages, conversation: { chatProjectId: 'p-1' },
    });
    const getItem = jest.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new TypeError('bad read');
    });
    const alert = jest.spyOn(window, 'alert').mockImplementation(() => undefined);
    try {
      const { result } = renderHook(() => useSubmitMessage());
      expect(() => result.current.submitMessage({ text: '整理本周作业' })).toThrow('bad read');
      expect(alert).not.toHaveBeenCalled();
      expect(ask).not.toHaveBeenCalled();
    } finally {
      getItem.mockRestore();
      alert.mockRestore();
    }
  });

  it('does not append when the latest message is already in root', () => {
    const latest = { messageId: 'assistant-tail' };
    mockUseGetLatestMessage.mockReturnValue(() => latest);
    getMessages.mockReturnValue([latest]);
    ask.mockReturnValue(true);

    const { result } = renderHook(() => useSubmitMessage());
    act(() => {
      result.current.submitMessage({ text: 'hello' });
    });

    expect(setMessages).not.toHaveBeenCalled();
    expect(ask).toHaveBeenCalled();
  });

  it('does not append when there is no latest message', () => {
    mockUseGetLatestMessage.mockReturnValue(() => null);
    getMessages.mockReturnValue([{ messageId: 'root-user' }]);
    ask.mockReturnValue(true);

    const { result } = renderHook(() => useSubmitMessage());
    act(() => {
      result.current.submitMessage({ text: 'hello' });
    });

    expect(setMessages).not.toHaveBeenCalled();
    expect(ask).toHaveBeenCalled();
  });
});
