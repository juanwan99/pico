import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import TaskRunBar from '~/components/Chat/TaskRunBar';
import { usePicoTaskLedger } from './usePicoTaskLedger';

jest.mock('~/utils', () => ({
  cn: (...classes: Array<string | false | null | undefined>) => classes.filter(Boolean).join(' '),
}));

jest.mock(
  'librechat-data-provider',
  () => ({
    getTokenHeader: jest.fn(() => 'Bearer test-token'),
  }),
  { virtual: true },
);

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
    text: async () => JSON.stringify(body),
  } as Response;
}

function ledgerResponse(url: string, status = 'running', cancelRequested = false): Response {
  if (url.includes('/v1/tasks?')) {
    return response({ tasks: [{ id: 'task-live', title: '运行中任务' }] });
  }
  if (url.endsWith('/v1/tasks/task-live')) {
    return response({ task: { id: 'task-live', title: '运行中任务' }, artifacts: [] });
  }
  if (url.endsWith('/v1/tasks/task-live/runs')) {
    return response({
      runs: [
        {
          id: 'run-live',
          task_id: 'task-live',
          status,
          cancel_requested: cancelRequested,
        },
      ],
    });
  }
  if (url.endsWith('/v1/runs/run-live/events')) {
    return response({ events: [] });
  }
  throw new Error(`unexpected request: ${url}`);
}

let refreshLedger: () => void = () => undefined;
let cancelLedgerRun: (runId?: string) => Promise<void> = async () => undefined;

function CancelHarness() {
  const ledger = usePicoTaskLedger('conversation-live', false);
  refreshLedger = ledger.refresh;
  cancelLedgerRun = ledger.cancelRun;
  const runId = ['queued', 'running', 'preparing'].includes(ledger.run?.status || '')
    ? ledger.run?.id
    : undefined;
  const completedLabel =
    ledger.statusLabel &&
    (ledger.statusLabel.startsWith('已完成') ||
      ledger.statusLabel.startsWith('失败') ||
      ledger.statusLabel.startsWith('已停止'))
      ? ledger.statusLabel
      : null;

  return (
    <>
      <TaskRunBar
        isSubmitting={false}
        statusLabel={ledger.statusLabel}
        completedLabel={completedLabel}
        canCancel={Boolean(runId)}
        cancelling={ledger.cancelling}
        onCancel={() => void ledger.cancelRun(runId)}
        processHint={ledger.processHint}
      />
      {ledger.error ? <div role="alert">{ledger.error}</div> : null}
    </>
  );
}

describe('Pico cancel button integration', () => {
  const originalFetch = global.fetch;

  afterEach(() => {
    global.fetch = originalFetch;
  });

  it('shows cancelled even when a stale active poll follows the cancel response', async () => {
    let resolveCancel!: (value: Response) => void;
    const cancelResponse = new Promise<Response>((resolve) => {
      resolveCancel = resolve;
    });
    const fetchMock = jest.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/pico/v1/runs/run-live/cancel')) {
        expect(init?.method).toBe('POST');
        return cancelResponse;
      }
      return Promise.resolve(ledgerResponse(url, 'running'));
    });
    global.fetch = fetchMock as unknown as typeof fetch;

    render(<CancelHarness />);
    expect(screen.getByTestId('task-run-bar')).toHaveClass('mt-[52px]', 'z-[210]');
    fireEvent.click(await screen.findByRole('button', { name: /停止(任务|云端任务|中)/ }));

    expect(screen.getByRole('button', { name: '停止云端任务' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '停止云端任务' })).toHaveTextContent('停止中');
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/runs/run-live/cancel',
      expect.objectContaining({
        credentials: 'include',
        method: 'POST',
      }),
    );

    resolveCancel(response({ run: { id: 'run-live', task_id: 'task-live', status: 'cancelled' } }));

    expect(await screen.findByText('已停止')).toBeInTheDocument();

    const callsBeforeRefresh = fetchMock.mock.calls.length;
    act(() => refreshLedger());
    await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(callsBeforeRefresh));
    expect(screen.getByText('已停止')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /停止(任务|云端任务|中)/ })).not.toBeInTheDocument();
  });

  it('restores a pending stop request without offering a second active stop', async () => {
    global.fetch = jest.fn((input: RequestInfo | URL) =>
      Promise.resolve(ledgerResponse(String(input), 'running', true)),
    ) as unknown as typeof fetch;

    render(<CancelHarness />);

    expect(await screen.findByText('停止请求已提交')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '停止云端任务' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '停止云端任务' })).toHaveTextContent('停止中');
  });

  it('deduplicates cancel calls before React can disable the stop button', async () => {
    let resolveCancel!: (value: Response) => void;
    let cancelCalls = 0;
    const cancelResponse = new Promise<Response>((resolve) => {
      resolveCancel = resolve;
    });
    const fetchMock = jest.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/pico/v1/runs/run-live/cancel')) {
        cancelCalls += 1;
        return cancelResponse;
      }
      return Promise.resolve(ledgerResponse(url));
    });
    global.fetch = fetchMock as unknown as typeof fetch;

    render(<CancelHarness />);
    await screen.findByRole('button', { name: /停止(任务|云端任务|中)/ });

    act(() => {
      void cancelLedgerRun('run-live');
      void cancelLedgerRun('run-live');
    });

    await waitFor(() => expect(cancelCalls).toBe(1));
    expect(screen.getByRole('button', { name: '停止云端任务' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '停止云端任务' })).toHaveTextContent('停止中');

    resolveCancel(response({ run: { id: 'run-live', task_id: 'task-live', status: 'cancelled' } }));
    expect(await screen.findByText('已停止')).toBeInTheDocument();
  });

  it('keeps a failed cancellation visible while polling, then follows terminal ledger truth', async () => {
    let runStatus = 'running';
    const fetchMock = jest.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/pico/v1/runs/run-live/cancel')) {
        return Promise.resolve(
          response({ error: 'pico_upstream_unavailable', detail: 'internal stack secret' }, 502),
        );
      }
      return Promise.resolve(ledgerResponse(url, runStatus));
    });
    global.fetch = fetchMock as unknown as typeof fetch;

    render(<CancelHarness />);
    fireEvent.click(await screen.findByRole('button', { name: /停止(任务|云端任务|中)/ }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('停止运行失败，请稍后重试');
    const callsBeforeRefresh = fetchMock.mock.calls.length;

    act(() => refreshLedger());
    await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(callsBeforeRefresh));
    expect(screen.getByRole('alert')).toHaveTextContent(
      '停止运行失败，请稍后重试',
    );
    expect(screen.queryByText(/internal stack secret/)).not.toBeInTheDocument();

    runStatus = 'cancelled';
    act(() => refreshLedger());
    expect(await screen.findByText('已停止')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
  });
});
