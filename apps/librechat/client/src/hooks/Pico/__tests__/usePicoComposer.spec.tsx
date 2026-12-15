import React from 'react';
import { RecoilRoot } from 'recoil';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { Constants } from 'librechat-data-provider';
import type { TConversation } from 'librechat-data-provider';
import type { ExtendedFile } from '~/common';

const mockHandleFileChange = jest.fn();
const mockHandleFiles = jest.fn();
const mockSetFiles = jest.fn();
const mockSetFilesLoading = jest.fn();
const mockSubmitMessage = jest.fn();
const mockSubmitPrompt = jest.fn();

let mockChatState: {
  files: Map<string, ExtendedFile>;
  conversation: TConversation | null;
  setConversation: (updater: (prev: TConversation | null) => TConversation | null) => void;
};

jest.mock('@librechat/client', () => {
  const R = require('react');
  return {
    TextareaAutosize: R.forwardRef(
      ({ minRows: _min, maxRows: _max, ...props }: Record<string, unknown>, ref: unknown) =>
        R.createElement('textarea', { ...props, ref }),
    ),
    useToastContext: () => ({ showToast: jest.fn() }),
  };
});

jest.mock('~/hooks', () => ({
  useTextarea: () => ({
    isNotAppendable: false,
    handlePaste: jest.fn(),
    handleKeyDown: jest.fn(),
    handleCompositionStart: jest.fn(),
    handleCompositionEnd: jest.fn(),
  }),
  useAutoSave: jest.fn(),
  useLocalize: () => (key: string) => key,
  useRequiresKey: () => ({ requiresKey: false }),
  useHandleKeyUp: () => jest.fn(),
  useQueryParams: jest.fn(),
  useSubmitMessage: () => ({ submitMessage: mockSubmitMessage, submitPrompt: mockSubmitPrompt }),
  useFocusChatEffect: jest.fn(),
  useFileHandlingNoChatContext: () => ({
    handleFileChange: mockHandleFileChange,
    handleFiles: mockHandleFiles,
    abortUpload: jest.fn(),
  }),
}));

jest.mock('~/Providers', () => ({
  useChatContext: () => ({
    files: mockChatState.files,
    setFiles: mockSetFiles,
    conversation: mockChatState.conversation,
    isSubmitting: false,
    filesLoading: false,
    setFilesLoading: mockSetFilesLoading,
    newConversation: jest.fn(),
    handleStopGenerating: jest.fn(),
    stopGenerating: jest.fn(),
    setConversation: mockChatState.setConversation,
  }),
  useChatFormContext: () => ({
    register: () => ({ ref: jest.fn(), name: 'text', onChange: jest.fn(), onBlur: jest.fn() }),
    control: {},
    handleSubmit: (fn: (data: { text: string }) => void) => (e: React.FormEvent) => {
      e.preventDefault();
      fn({ text: '' });
    },
    getValues: () => '',
    setValue: jest.fn(),
    reset: jest.fn(),
  }),
  useAddedChatContext: () => ({
    generateConversation: jest.fn(),
    conversation: null,
    setConversation: jest.fn(),
  }),
  useAssistantsMapContext: () => ({}),
}));

jest.mock('react-hook-form', () => ({
  useWatch: () => '',
}));

jest.mock('~/hooks/Input/useAskAnswerMode', () => ({
  __esModule: true,
  default: () => ({
    active: false,
    draftId: undefined,
    otherLabel: undefined,
    submitText: jest.fn(),
    handleComposerKeyDown: () => false,
  }),
}));

jest.mock('~/hooks/Chat/useSteering', () => ({
  __esModule: true,
  default: () => ({
    enabled: false,
    duringRunActive: false,
    effectiveAction: 'steer',
    submitDuringRun: jest.fn(),
    interruptAndSend: jest.fn(),
    queueFromComposer: jest.fn(),
    steerFromComposer: jest.fn(),
  }),
}));

jest.mock('~/components/Chat/Input/PendingManualSkillsChips', () => () => null);
jest.mock('~/components/Chat/Input/AskUserQuestionPopover', () => () => null);
jest.mock('~/components/Chat/Input/PendingSteerChips', () => () => null);
jest.mock('~/components/Chat/Input/PendingQuoteChips', () => () => null);
jest.mock('~/components/Chat/Input/InFlightSteers', () => () => null);
jest.mock('~/components/Chat/Input/TextareaHeader', () => () => null);
jest.mock('~/components/Chat/Input/PromptsCommand', () => () => null);
jest.mock('~/components/Chat/Input/SkillsCommand', () => () => null);
jest.mock('~/components/Chat/Input/CollapseChat', () => () => null);
jest.mock('~/components/Chat/Input/QuoteButton', () => () => null);
jest.mock('~/components/Chat/Input/StreamAudio', () => () => null);
jest.mock('~/components/Chat/Input/StopButton', () => () => <button data-testid="stop-button" />);
jest.mock('~/components/Chat/Input/DuringRunSendButton', () => () => null);
jest.mock('~/components/Chat/Input/EditBadges', () => () => null);
jest.mock('~/components/Chat/Input/Mention', () => () => null);
jest.mock('~/components/Chat/Input/SendButton', () => {
  const R = require('react');
  return R.forwardRef((props: { disabled?: boolean }, ref: unknown) =>
    R.createElement(
      'button',
      { ref, type: 'submit', 'data-testid': 'send-button', disabled: props.disabled },
      'send',
    ),
  );
});
jest.mock('~/components/Chat/Input/Files/FileRow', () => ({
  __esModule: true,
  default: ({ files }: { files: Map<string, ExtendedFile> | undefined }) => {
    const list = Array.from(files?.values() ?? []);
    if (list.length === 0) {
      return null;
    }
    return (
      <>
        {list.map((f) => (
          <div key={f.file_id} data-testid="composer-attached-file">
            {f.filename}
          </div>
        ))}
      </>
    );
  },
}));
jest.mock('~/components/ui/pico-icons', () => ({
  PicoIcon: ({ name }: { name: string }) => <span data-testid={`pico-icon-${name}`} />,
}));
jest.mock('~/components/Chat/ArchiveFolderBar', () => () => null);
jest.mock('~/components/Chat/SchoolMaterialsBar', () => () => null);

import ChatForm from '~/components/Chat/Input/ChatForm';

function makeConvo(overrides: Partial<TConversation> = {}): TConversation {
  return {
    conversationId: Constants.NEW_CONVO,
    endpoint: 'openAI',
    model: 'pico-fast',
    title: 'New Chat',
    ...overrides,
  } as TConversation;
}

describe('ChatForm Pico composer behavior', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
  });

  function setup(initialConversation: TConversation, initialFiles = new Map<string, ExtendedFile>()) {
    let current: TConversation | null = initialConversation;
    const updates: Array<TConversation | null> = [];
    mockChatState = {
      files: initialFiles,
      conversation: current,
      setConversation: (updater) => {
        current = updater(current);
        mockChatState.conversation = current;
        updates.push(current);
      },
    };
    const ui = () => (
      <RecoilRoot>
        <ChatForm index={0} />
      </RecoilRoot>
    );
    const utils = render(ui());
    return {
      ...utils,
      updates,
      getConversation: () => mockChatState.conversation,
      switchConversation: (next: TConversation) => {
        current = next;
        mockChatState.conversation = next;
        utils.rerender(ui());
      },
      refresh: () => utils.rerender(ui()),
    };
  }

  it('does not seed 先计划 from leftover localStorage on a new chat and renders empty state cleanly', () => {
    localStorage.setItem('pico:planOn', '1');
    setup(makeConvo({ conversationId: Constants.NEW_CONVO, pico_plan: undefined }));

    expect(screen.getByTestId('composer-one-row')).toBeInTheDocument();
    expect(screen.getByTestId('composer-toolbar')).toBeInTheDocument();
    expect(screen.getByTestId('composer-plus')).toBeInTheDocument();
    expect(screen.getByTestId('composer-materials-toggle')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('composer-plus-mode-pico-fast')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('send-button')).toBeInTheDocument();

    // Empty state: no attachment chips, no materials panel
    expect(screen.queryByTestId('composer-attached-file')).not.toBeInTheDocument();
    expect(screen.queryByTestId('composer-materials-panel')).not.toBeInTheDocument();
  });

  it('switches mode between 快速 and 深度, persisting localStorage and patching conversation', () => {
    const ctx = setup(makeConvo({ conversationId: 'convo-a', model: 'pico-fast' }));

    fireEvent.click(screen.getByTestId('composer-plus-mode-pico-deep'));
    expect(localStorage.getItem('pico:modelMode')).toBe('pico-deep');
    expect(ctx.getConversation()?.model).toBe('pico-deep');

    ctx.refresh();
    expect(screen.getByTestId('composer-plus-mode-pico-deep')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('composer-plus-mode-pico-fast')).toHaveAttribute('aria-pressed', 'false');
  });

  it('keeps 先计划 isolated across convo A -> convo B -> new chat and resets on return to NEW_CONVO', () => {
    const convoA = makeConvo({ conversationId: 'convo-a', pico_plan: false });
    const convoB = makeConvo({ conversationId: 'convo-b', pico_plan: false });
    const ctx = setup(convoA);

    // Enable plan on convo A
    fireEvent.click(screen.getByTestId('composer-plan-toggle'));
    expect(localStorage.getItem('pico:planOn')).toBe('1');
    expect(ctx.getConversation()?.pico_plan).toBe(true);
    ctx.refresh();
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'true');

    // Switch to convo B (plan off) — must NOT leak from A
    ctx.switchConversation(convoB);
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'false');
    expect(ctx.getConversation()?.pico_plan).toBe(false);

    // Switch back to convo A with plan on, then switch to NEW_CONVO — must auto-reset plan to false
    ctx.switchConversation(makeConvo({ conversationId: 'convo-a', pico_plan: true }));
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'true');

    act(() => {
      ctx.switchConversation(makeConvo({ conversationId: Constants.NEW_CONVO, pico_plan: true }));
    });
    expect(localStorage.getItem('pico:planOn')).toBe('0');
    expect(ctx.getConversation()?.pico_plan).toBe(false);

    ctx.refresh();
    expect(screen.getByTestId('composer-plan-toggle')).toHaveAttribute('aria-pressed', 'false');
  });

  it('toggles materials chip state and persists to sessionStorage', () => {
    setup(makeConvo({ conversationId: 'convo-a' }));
    const chip = screen.getByTestId('composer-materials-toggle');
    expect(chip).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(chip);
    expect(chip).toHaveAttribute('aria-pressed', 'true');
    expect(sessionStorage.getItem('pico:composerMaterials')).toBe('1');

    fireEvent.click(chip);
    expect(chip).toHaveAttribute('aria-pressed', 'false');
    expect(sessionStorage.getItem('pico:composerMaterials')).toBe('0');
  });
});
