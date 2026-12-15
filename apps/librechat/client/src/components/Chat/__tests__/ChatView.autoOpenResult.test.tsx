import { fireEvent, render, screen } from '@testing-library/react';
import { Constants } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';
import { conversationFiles } from '~/utils/picoLatestArtifacts';
import { peekPendingPreviewId } from '~/utils/picoOpenInPane';
import type { PicoRunEvent } from '~/data-provider/pico/api';

let mockRouteConvoId: string | undefined = Constants.NEW_CONVO;
let mockChatConvoId: TMessage['conversationId'] | undefined;
let mockMessages: TMessage[] = [];
let mockLedgerEvents: PicoRunEvent[] = [];
let mockLedgerFiles = conversationFiles([]);
let mockCompact = false;
const mockConfirmFirstTurn = jest.fn();
const mockArtifactLinkCallbacks: Array<((id: string) => void) | undefined> = [];

jest.mock('react-router-dom', () => ({
  useParams: () => ({ conversationId: mockRouteConvoId }),
}));

jest.mock('recoil', () => ({
  useRecoilValue: () => false,
}));

jest.mock('react-hook-form', () => ({
  useForm: () => ({}),
}));

jest.mock('~/store', () => ({
  __esModule: true,
  default: {
    submissionByIndex: () => 'submissionByIndex',
    isSubmittingFamily: () => 'isSubmittingFamily',
    centerFormOnLanding: 'centerFormOnLanding',
  },
}));

jest.mock('~/hooks', () => ({
  useAddedResponse: () => ({}),
  useResumeOnLoad: () => undefined,
  useAdaptiveSSE: () => undefined,
  useQueueDrain: () => undefined,
  useLocalize: () => (key: string) => key,
  useChatHelpers: () => ({
    conversation: mockChatConvoId ? { conversationId: mockChatConvoId } : null,
    getMessages: () => mockMessages,
  }),
}));

jest.mock('~/Providers', () => ({
  ChatContext: { Provider: ({ children }: { children: React.ReactNode }) => <>{children}</> },
  AddedChatContext: { Provider: ({ children }: { children: React.ReactNode }) => <>{children}</> },
  ChatFormProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useFileMapContext: () => ({}),
}));

jest.mock('~/data-provider', () => ({
  useGetMessagesByConvoId: () => ({
    data: mockMessages.length ? mockMessages : null,
    isLoading: false,
    isFetching: false,
  }),
}));

jest.mock('~/hooks/Pico/usePicoTaskLedger', () => ({
  processStepLines: () => [],
  usePicoTaskLedger: () => ({
    task: null,
    run: null,
    events: mockLedgerEvents,
    ...mockLedgerFiles,
    statusLabel: null,
    processHint: null,
    loading: false,
    error: null,
    refresh: jest.fn(),
    confirmFirstTurn: mockConfirmFirstTurn,
    cancelling: false,
    cancelRun: jest.fn(),
    rerunning: false,
    rerunFailedRun: jest.fn(),
  }),
}));

jest.mock('~/hooks/Pico/useComposerMaterials', () => ({
  useComposerMaterials: () => ({ open: false }),
}));

jest.mock('~/hooks/Pico/usePointsMeter', () => ({
  PointsMeterProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

jest.mock('~/hooks/Pico/PicoRunStepsContext', () => ({
  PicoRunStepsContext: {
    Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  },
}));

jest.mock('../Presentation', () => ({
  __esModule: true,
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
jest.mock('../Header', () => ({ __esModule: true, default: () => <div data-testid="header-stub" /> }));
jest.mock('../Landing', () => ({
  __esModule: true,
  default: ({ children }: { children: React.ReactNode }) => <div data-testid="landing-stub">{children}</div>,
}));
jest.mock('../Messages/MessagesView', () => ({
  __esModule: true,
  default: function Reply() {
    const { usePicoArtifactLinkContext } = jest.requireActual('~/Providers/PicoArtifactLinkContext');
    const context = usePicoArtifactLinkContext();
    mockArtifactLinkCallbacks.push(context?.openArtifact);
    const file = context?.findArtifact('课表.xlsx');
    return file ? (
      <button onClick={() => context?.openArtifact(file.id)}>课表.xlsx</button>
    ) : <div data-testid="messages-stub" />;
  },
}));
jest.mock('../Input/ChatForm', () => ({
  __esModule: true,
  default: () => <div data-testid="chatform-stub" />,
}));
jest.mock('../ComposerMaterials', () => ({ ComposerMaterialsPanel: () => null }));
jest.mock('../ProjectLandingChip', () => ({ __esModule: true, default: () => null }));
jest.mock('../MainDeliveryStrip', () => ({ __esModule: true, default: () => null }));
jest.mock('../PicoAskBar', () => ({ __esModule: true, default: () => null }));
jest.mock('../PaneChatDock', () => ({ __esModule: true, default: () => null }));
jest.mock('../PaneHandBack', () => ({ __esModule: true, default: () => null }));
jest.mock('../TaskRunBar', () => ({ __esModule: true, default: () => null }));
jest.mock('../ChangeConfirmBanner', () => ({ __esModule: true, default: () => null }));
jest.mock('../ResultPanel', () => ({
  __esModule: true,
  default: ({ conversationId }: { conversationId?: string | null }) => (
    <div data-testid="result-panel-stub" data-convo={conversationId ?? ''} />
  ),
}));

import ChatView from '../ChatView';

const sandboxEvent: PicoRunEvent = {
  id: 'ev-1',
  run_id: 'run-1',
  seq: 1,
  type: 'sandbox.session',
  payload: {
    session_id: 'sbox_8330ecd3745e9087fafc0ef9',
    url: 'https://example.com/login',
    title: '登录页',
    view_path: '/v1/sandbox/sessions/sbox_8330ecd3745e9087fafc0ef9/view',
    human_copy: '这是你的隔离浏览器，可以直接在画面里操作',
  },
  created_at: '2026-11-27T02:49:12Z',
};

const userTurn = {
  messageId: 'u1',
  conversationId: '8d2dfc97-a368-4b85-aa54-104f098600c2',
  isCreatedByUser: true,
  text: '请按路线图帮我先停在平台登录页，不要代填密码。',
} as unknown as TMessage;

describe('ChatView auto-open result panel (#1495)', () => {
  beforeEach(() => {
    sessionStorage.clear();
    mockRouteConvoId = Constants.NEW_CONVO;
    mockChatConvoId = undefined;
    mockMessages = [];
    mockLedgerEvents = [];
    mockLedgerFiles = conversationFiles([]);
    mockCompact = false;
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: jest.fn().mockImplementation(() => ({
        matches: mockCompact,
        addEventListener: jest.fn(),
        removeEventListener: jest.fn(),
      })),
    });
  });

  it('uses the first saved user message to confirm the draft on /c/new', () => {
    mockChatConvoId = userTurn.conversationId;
    const text = '【Pico-Convo:pending_sent】 请处理';
    mockMessages = [{ ...userTurn, text }, { ...userTurn, messageId: 'u2' }];
    render(<ChatView />);
    expect(mockConfirmFirstTurn).toHaveBeenCalledWith(mockChatConvoId, text);
  });

  it('opens the right panel during /c/new once ledger has a real conversationId and sandbox.session', () => {
    mockRouteConvoId = Constants.NEW_CONVO;
    mockChatConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockMessages = [userTurn];
    mockLedgerEvents = [sandboxEvent];

    render(<ChatView />);
    expect(screen.getByTestId('result-panel-stub')).toBeInTheDocument();
  });

  it('stays closed on empty /c/new landing page without a real conversationId', () => {
    mockRouteConvoId = Constants.NEW_CONVO;
    mockChatConvoId = Constants.NEW_CONVO;
    mockMessages = [];
    mockLedgerEvents = [sandboxEvent];

    render(<ChatView />);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not latch resultOpen on empty /c/new even if stale chatHelpers conversationId remains', () => {
    mockRouteConvoId = Constants.NEW_CONVO;
    mockChatConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockMessages = [];
    mockLedgerEvents = [sandboxEvent];

    const { rerender } = render(<ChatView />);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();

    // Once user sends a plain greeting with no sandbox/artifacts, panel stays closed.
    mockChatConvoId = '11111111-2222-4333-8444-555555555555';
    mockMessages = [
      {
        messageId: 'u2',
        conversationId: '11111111-2222-4333-8444-555555555555',
        isCreatedByUser: true,
        text: '你好',
      } as unknown as TMessage,
    ];
    mockLedgerEvents = [];
    rerender(<ChatView />);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not auto-open on compact screens without explicit openPaneIntent', () => {
    mockCompact = true;
    mockRouteConvoId = Constants.NEW_CONVO;
    mockChatConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockMessages = [userTurn];
    mockLedgerEvents = [sandboxEvent];

    render(<ChatView />);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not auto-open on /c/<id> when only bookkeeping 回复摘要 artifact exists', () => {
    mockRouteConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockChatConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockMessages = [userTurn];
    mockLedgerEvents = [];
    mockLedgerFiles = conversationFiles([{ id: 'art-1', kind: 'doc', title: '回复摘要' }]);

    render(<ChatView />);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('opens a closed compact result panel with the latest file ID from the reply', () => {
    mockCompact = true;
    mockRouteConvoId = userTurn.conversationId ?? undefined;
    mockMessages = [userTurn];
    mockLedgerFiles = conversationFiles(
      ['v3', 'v2', 'v1'].map((id) => ({ id, title: '课表.xlsx', kind: 'xlsx' })),
    );
    render(<ChatView />);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '课表.xlsx' }));
    expect(peekPendingPreviewId()).toBe('v3');
    expect(screen.getByTestId('result-panel-stub')).toBeInTheDocument();
  });

  it('keeps the artifact link open callback stable across ChatView renders', () => {
    mockRouteConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockChatConvoId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
    mockMessages = [userTurn];
    mockLedgerEvents = [];
    mockLedgerFiles = conversationFiles([]);
    mockArtifactLinkCallbacks.length = 0;

    const { rerender } = render(<ChatView index={0} />);
    expect(mockArtifactLinkCallbacks.length).toBeGreaterThan(0);
    const first = mockArtifactLinkCallbacks.at(-1);

    mockArtifactLinkCallbacks.length = 0;
    rerender(<ChatView index={1} />);
    expect(mockArtifactLinkCallbacks.length).toBeGreaterThan(0);
    expect(mockArtifactLinkCallbacks.at(-1)).toBe(first);
  });
});
