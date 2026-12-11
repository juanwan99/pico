import React, { useState } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import TaskRunBar from '~/components/Chat/TaskRunBar';
import { ErrorMessage } from '~/components/Chat/Messages/Content/MessageContent';
import { PicoTaskLedgerContext, usePicoTaskLedger } from './usePicoTaskLedger';
import type { TMessage } from 'librechat-data-provider';

jest.mock('~/Providers', () => ({
  useMessageContext: () => ({ messageId: 'reply', conversationId: 'conversation' }),
}));
jest.mock('~/hooks', () => ({ useLocalize: () => (key: string) => key }));
jest.mock('~/utils', () => ({
  cn: (...classes: string[]) => classes.filter(Boolean).join(' '),
}));
jest.mock('~/store', () => ({ enableUserMsgMarkdown: 'unused' }));
jest.mock('~/components/Messages/Content/CodeBlock', () => () => null);
jest.mock('~/components/Chat/Messages/Content/Markdown', () => () => null);
jest.mock('~/components/Chat/Messages/Content/MarkdownLite', () => () => null);
jest.mock('~/components/Chat/Messages/Content/EditMessage', () => () => null);
jest.mock('~/components/Chat/Messages/Content/Parts/Thinking', () => () => null);
jest.mock(
  '~/components/Chat/Messages/Content/Container',
  () =>
    ({ children }: React.PropsWithChildren) => <div>{children}</div>,
);

function response(body: unknown): Response {
  return { ok: true, json: async () => body } as Response;
}

let runStatus = 'running';
let refreshLedger: () => void;
const terminated = 'An error occurred while processing the request: terminated';
const messages = [
  { messageId: 'user', isCreatedByUser: true, createdAt: '2026-12-10T12:00:00Z' },
  { messageId: 'reply', parentMessageId: 'user', isCreatedByUser: false },
] as TMessage[];

function Harness({ persistedError = false }: { persistedError?: boolean }) {
  const ledger = usePicoTaskLedger('conversation', false);
  const [streamError, setStreamError] = useState(persistedError);
  refreshLedger = ledger.refresh;
  return (
    <PicoTaskLedgerContext.Provider
      value={{
        conversationId: 'conversation',
        messageIds: ['reply'],
        messages,
        replyRuns: ledger.replyRuns,
        run: ledger.run,
      }}
    >
      <TaskRunBar
        isSubmitting={false}
        statusLabel={ledger.statusLabel}
        completedLabel={
          ['failed', 'cancelled'].includes(ledger.run?.status ?? '') ? ledger.statusLabel : null
        }
        canCancel={ledger.run?.status === 'running'}
        canRerun={ledger.run?.status === 'failed'}
        onRerun={() => void ledger.rerunFailedRun()}
        onCancel={async () => {
          await ledger.cancelRun();
          setStreamError(true);
        }}
      />
      {streamError && <ErrorMessage text={JSON.stringify({ message: terminated })} />}
    </PicoTaskLedgerContext.Provider>
  );
}

describe('ledger cancellation and error bubble (#1627)', () => {
  const originalFetch = global.fetch;
  beforeEach(() => {
    sessionStorage.clear();
    runStatus = 'running';
    global.fetch = jest.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/runs/run/cancel')) {
        runStatus = 'cancelled';
        return response({ run: { id: 'run', task_id: 'task', status: runStatus } });
      }
      if (url.includes('/v1/tasks?')) {
        return response({
          tasks: [{ id: 'task', title: '先计划', created_at: '2026-12-10T12:00:01' }],
        });
      }
      if (url.endsWith('/tasks/task/runs')) {
        return response({ runs: [{ id: 'run', task_id: 'task', status: runStatus }] });
      }
      if (url.endsWith('/tasks/task')) {
        return response({ task: { id: 'task', title: '先计划' }, artifacts: [] });
      }
      if (url.endsWith('/runs/run/events')) {
        return response({
          events: [
            {
              id: 'event',
              run_id: 'run',
              seq: 1,
              type: 'ui.prompt.begin',
              payload: { text: '在等你选' },
            },
          ],
        });
      }
      if (url.includes('/v1/artifacts?')) {
        return response({ artifacts: [] });
      }
      throw new Error(`Unexpected request: ${url}`);
    }) as unknown as typeof fetch;
  });
  afterEach(() => {
    global.fetch = originalFetch;
  });

  it('stops a parked plan and hides the terminated bubble, including after remount', async () => {
    const view = render(<Harness />);
    fireEvent.click(await screen.findByRole('button', { name: '停止云端任务' }));
    expect(await screen.findByText('已停止')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    view.unmount();
    render(<Harness persistedError />);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(await screen.findByText('已停止')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps real restart failure visible with the existing rerun button', async () => {
    runStatus = 'failed';
    render(<Harness persistedError />);
    expect(await screen.findByRole('alert')).toHaveTextContent('本次任务已中断');
    expect(screen.getByRole('button', { name: '重新运行' })).toBeInTheDocument();
  });

  it('preserves a confirmed cancellation across a stale running poll', async () => {
    render(<Harness />);
    fireEvent.click(await screen.findByRole('button', { name: '停止云端任务' }));
    expect(await screen.findByText('已停止')).toBeInTheDocument();
    runStatus = 'running';
    const calls = jest.mocked(global.fetch).mock.calls.length;
    act(() => refreshLedger());
    await waitFor(() => expect(jest.mocked(global.fetch).mock.calls.length).toBeGreaterThan(calls));
    expect(screen.getByText('已停止')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('never transfers a cancellation to a different conversation', async () => {
    runStatus = 'cancelled';
    function OtherConversation() {
      const ledger = usePicoTaskLedger('other-conversation', false);
      return (
        <PicoTaskLedgerContext.Provider
          value={{
            conversationId: 'other-conversation',
            messageIds: ['reply'],
            messages: null,
            replyRuns: ledger.replyRuns,
            run: ledger.run,
          }}
        >
          <ErrorMessage text={terminated} />
        </PicoTaskLedgerContext.Provider>
      );
    }
    render(<OtherConversation />);
    expect(await screen.findByRole('alert')).toHaveTextContent('本次任务已中断');
  });

  it('keeps the error visible for an empty ledger', async () => {
    global.fetch = jest.fn(async () => response({ tasks: [] })) as unknown as typeof fetch;
    render(<Harness persistedError />);
    expect(await screen.findByRole('alert')).toHaveTextContent('本次任务已中断');
  });

  it('keeps the error visible when this role cannot read the ledger', async () => {
    global.fetch = jest.fn(async () => ({
      ok: false,
      status: 403,
      text: async () => '403 Forbidden',
    })) as unknown as typeof fetch;
    render(<Harness persistedError />);
    expect(await screen.findByRole('alert')).toHaveTextContent('本次任务已中断');
  });
});
