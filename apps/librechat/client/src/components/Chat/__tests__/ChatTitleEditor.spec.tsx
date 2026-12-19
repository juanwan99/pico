import React from 'react';
import { RecoilRoot, useRecoilValue } from 'recoil';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { TConversation } from 'librechat-data-provider';
import ChatTitleEditor from '../ChatTitleEditor';
import store from '~/store';

const mockMutateAsync = jest.fn();
const mockShowToast = jest.fn();

jest.mock('~/data-provider', () => ({
  useUpdateConversationMutation: () => ({ mutateAsync: mockMutateAsync }),
}));

jest.mock('@librechat/client', () => ({
  useToastContext: () => ({ showToast: mockShowToast }),
}));

jest.mock('~/hooks', () => ({
  useLocalize: () => (key: string) => key,
}));

jest.mock('~/utils', () => {
  const actual = jest.requireActual('~/utils');
  return { ...actual, logger: { ...actual.logger, error: jest.fn() } };
});

/** Same wiring as PicoHeader: the title comes from the open conversation. */
function Header() {
  const conversation = useRecoilValue(store.conversationByIndex(0));
  return (
    <ChatTitleEditor conversationId={conversation?.conversationId} title={conversation?.title} />
  );
}

function renderHeader(conversation: Partial<TConversation>) {
  return render(
    <RecoilRoot
      initializeState={({ set }) =>
        set(store.conversationByIndex(0), conversation as TConversation)
      }
    >
      <Header />
    </RecoilRoot>,
  );
}

function rename(value: string) {
  fireEvent.click(screen.getByTestId('chat-title'));
  fireEvent.change(screen.getByTestId('chat-title-input'), { target: { value } });
  fireEvent.submit(screen.getByTestId('chat-title-form'));
}

describe('ChatTitleEditor', () => {
  beforeEach(() => {
    mockMutateAsync.mockReset();
    mockMutateAsync.mockImplementation(
      async (payload: { conversationId: string; title: string }) => payload,
    );
    mockShowToast.mockReset();
  });

  it('hides until the conversation has a real id', () => {
    render(
      <RecoilRoot>
        <ChatTitleEditor conversationId="new" title="New Chat" />
      </RecoilRoot>,
    );
    expect(screen.queryByTestId('chat-title')).not.toBeInTheDocument();
  });

  it('shows 新对话 for unnamed titles and saves a rename', async () => {
    renderHeader({ conversationId: 'c1', title: 'New Chat' });
    expect(screen.getByTestId('chat-title')).toHaveTextContent('新对话');
    rename('期末复习');
    await waitFor(() => {
      expect(mockMutateAsync).toHaveBeenCalledWith({ conversationId: 'c1', title: '期末复习' });
    });
  });

  it('shows the new title in the header right after the rename, without a reload (#1815)', async () => {
    renderHeader({ conversationId: 'c1', title: '旧名' });
    rename('新名');
    await waitFor(() => expect(screen.getByTestId('chat-title')).toHaveTextContent('新名'));
    expect(mockShowToast).not.toHaveBeenCalled();
  });

  it('keeps the old title and tells the teacher when the save fails', async () => {
    mockMutateAsync.mockRejectedValueOnce(new Error('500'));
    renderHeader({ conversationId: 'c1', title: '旧名' });
    rename('新名');
    await waitFor(() =>
      expect(mockShowToast).toHaveBeenCalledWith(
        expect.objectContaining({ message: 'com_ui_rename_failed' }),
      ),
    );
    expect(screen.getByTestId('chat-title')).toHaveTextContent('旧名');
  });

  it('sends nothing for a blank or unchanged title', () => {
    renderHeader({ conversationId: 'c1', title: '旧名' });
    rename('   ');
    rename('旧名');
    expect(mockMutateAsync).not.toHaveBeenCalled();
    expect(screen.getByTestId('chat-title')).toHaveTextContent('旧名');
  });
});
