import { fireEvent, render, screen } from '@testing-library/react';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';
import { Constants } from 'librechat-data-provider';
import type { TMessage } from 'librechat-data-provider';
import type { PicoArtifact, PicoRun, PicoRunEvent } from '~/data-provider/pico/api';

let mockChatConvoId: string | undefined;
let mockMessages: TMessage[] = [];
let mockLedgerEvents: PicoRunEvent[] = [];
let mockLedgerArtifacts: PicoArtifact[] = [];
let mockRun: PicoRun | null = null;
let mockSubmission: {
  conversation: { conversationId: string };
  clientRequestId?: string;
  resumeStreamId?: string;
} | null;
let mockCompact = false;

const mockPanelRender = jest.fn();

jest.mock('@librechat/client', () => ({
  Spinner: () => <div data-testid="loading-stub" />,
}));

jest.mock('~/utils', () => ({ cn: jest.requireActual('~/utils/cn').default }));

jest.mock('recoil', () => ({
  useRecoilValue: (key: string) =>
    key === 'submissionByIndex' ? mockSubmission : key === 'isSubmittingFamily' && !!mockSubmission,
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
    run: mockRun,
    events: mockLedgerEvents,
    artifacts: mockLedgerArtifacts,
    statusLabel: null,
    processHint: null,
    loading: false,
    error: null,
    refresh: jest.fn(),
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
  default: () => <div data-testid="messages-stub" />,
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
  default: ({ conversationId }: { conversationId?: string | null }) => {
    mockPanelRender(conversationId);
    return <div data-testid="result-panel-stub" data-convo={conversationId ?? ''} />;
  },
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

const firstId = '8d2dfc97-a368-4b85-aa54-104f098600c2';
const userTurn = {
  messageId: 'u1',
  conversationId: firstId,
  isCreatedByUser: true,
  text: '请按路线图帮我先停在平台登录页，不要代填密码。',
} as unknown as TMessage;

const otherId = '11111111-2222-4333-8444-555555555555';

function renderChat(id: string = Constants.NEW_CONVO) {
  render(
    <MemoryRouter
      initialEntries={['/c/' + id]}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Link to="/c/new">首页</Link>
      <Link to={'/c/' + otherId}>会话 B</Link>
      <Routes>
        <Route path="/c/:conversationId" element={<ChatView />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('ChatView auto-open result panel (#1495)', () => {
  beforeEach(() => {
    mockChatConvoId = undefined;
    mockMessages = [];
    mockLedgerEvents = [];
    mockLedgerArtifacts = [];
    mockRun = null;
    mockSubmission = null;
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

  it.each([false, true])('unmounts the result panel on A → B (via landing: %s)', (viaLanding) => {
    mockChatConvoId = firstId;
    mockMessages = [userTurn];
    mockLedgerArtifacts = [{ id: 'art-1', kind: 'doc', title: '周报.docx' } as PicoArtifact];
    renderChat(mockChatConvoId);
    expect(screen.getByTestId('result-panel-stub')).toHaveAttribute('data-convo', mockChatConvoId);
    mockPanelRender.mockClear();

    if (viaLanding) {
      mockMessages = [];
      fireEvent.click(screen.getByText('首页'));
      expect(screen.getByTestId('landing-stub')).toBeInTheDocument();
      expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
    }

    mockChatConvoId = otherId;
    mockMessages = [{ ...userTurn, conversationId: otherId, text: '你好' }];
    mockLedgerArtifacts = [];
    fireEvent.click(screen.getByText('会话 B'));
    expect(screen.getByTestId('messages-stub')).toBeInTheDocument();
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
    expect(mockPanelRender).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId('result-panel-toggle'));
    expect(screen.getByTestId('result-panel-stub')).toHaveAttribute('data-convo', otherId);
  });

  it.each(['file', 'browser'])('opens the first %s of a follow-up while B still shows the previous run', (kind) => {
    renderChat();
    const conversation = { conversationId: otherId };
    mockChatConvoId = otherId;
    mockMessages = [{ ...userTurn, ...conversation, text: '你好' }];
    mockRun = { id: 'old', task_id: 'task-1', status: 'running' };
    const update = () => fireEvent.click(screen.getByText('会话 B'));
    update();

    // ask() creates a fresh request for both manual and queue-drained turns.
    mockSubmission = { conversation, clientRequestId: 'follow-up' };
    mockMessages = [...mockMessages, { ...mockMessages[0], messageId: 'u2', text: '继续整理' }];
    update();
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
    // A fast response can end the stream before the next ledger poll.
    if (kind === 'browser') {
      mockSubmission = null;
      update();
      mockLedgerEvents = [sandboxEvent];
    } else {
      mockLedgerArtifacts = [
        { id: 'file', run_id: sandboxEvent.run_id, kind: 'doc', title: '周报.docx' },
      ];
    }
    mockRun = {
      id: sandboxEvent.run_id,
      task_id: 'task-2',
      status: kind === 'browser' ? 'succeeded' : 'running',
    };
    update();
    expect(screen.getByTestId('result-panel-stub')).toHaveAttribute('data-convo', otherId);
  });

  it('does not count a resumed stream as a new submission when the ledger reselects a finished run', () => {
    renderChat();
    mockChatConvoId = otherId;
    mockMessages = [{ ...userTurn, conversationId: otherId, text: '你好' }];
    mockRun = { id: 'old', task_id: 'task-1', status: 'running' };
    fireEvent.click(screen.getByText('会话 B'));
    mockSubmission = { conversation: { conversationId: otherId }, resumeStreamId: otherId };
    fireEvent.click(screen.getByText('会话 B'));
    mockRun = { id: sandboxEvent.run_id, task_id: 'task-2', status: 'succeeded' };
    mockLedgerEvents = [sandboxEvent];
    fireEvent.click(screen.getByText('会话 B'));
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not render the old panel while B is loading with the previous ledger', () => {
    mockChatConvoId = firstId;
    mockMessages = [userTurn];
    mockLedgerEvents = [sandboxEvent];
    renderChat(firstId);
    expect(screen.getByTestId('result-panel-stub')).toBeInTheDocument();
    mockPanelRender.mockClear();

    mockMessages = [];
    fireEvent.click(screen.getByText('会话 B'));
    expect(screen.getByTestId('loading-stub')).toBeInTheDocument();
    expect(mockPanelRender).not.toHaveBeenCalled();
  });

  it('opens the right panel during /c/new once ledger has a real conversationId and sandbox.session', () => {
    mockChatConvoId = firstId;
    mockMessages = [userTurn];
    mockLedgerEvents = [sandboxEvent];

    renderChat();
    expect(screen.getByTestId('result-panel-stub')).toBeInTheDocument();
  });

  it('stays closed on empty /c/new landing page without a real conversationId', () => {
    mockChatConvoId = Constants.NEW_CONVO;
    mockMessages = [];
    mockLedgerEvents = [sandboxEvent];

    renderChat();
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not latch resultOpen on empty /c/new even if stale chatHelpers conversationId remains', () => {
    mockChatConvoId = firstId;
    mockMessages = [];
    mockLedgerEvents = [sandboxEvent];

    renderChat();
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();

    // Once user sends a plain greeting with no sandbox/artifacts, panel stays closed.
    mockChatConvoId = otherId;
    mockMessages = [
      {
        messageId: 'u2',
        conversationId: otherId,
        isCreatedByUser: true,
        text: '你好',
      } as unknown as TMessage,
    ];
    mockLedgerEvents = [];
    fireEvent.click(screen.getByText('首页'));
    expect(screen.getByTestId('messages-stub')).toBeInTheDocument();
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not auto-open on compact screens without explicit openPaneIntent', () => {
    mockCompact = true;
    mockChatConvoId = firstId;
    mockMessages = [userTurn];
    mockLedgerEvents = [sandboxEvent];

    renderChat();
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });

  it('does not auto-open on /c/<id> when only bookkeeping 回复摘要 artifact exists', () => {
    mockChatConvoId = firstId;
    mockMessages = [userTurn];
    mockLedgerEvents = [];
    mockLedgerArtifacts = [
      { id: 'art-1', kind: 'doc', title: '回复摘要' } as PicoArtifact,
    ];

    renderChat(mockChatConvoId);
    expect(screen.queryByTestId('result-panel-stub')).not.toBeInTheDocument();
  });
});
