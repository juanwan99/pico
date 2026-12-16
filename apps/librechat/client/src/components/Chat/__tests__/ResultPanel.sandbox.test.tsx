import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import ResultPanel from '../ResultPanel';

jest.mock('~/utils', () => ({
  cn: (...values: string[]) => values.filter(Boolean).join(' '),
}));

const panel = (id: string) => (
  <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
    <ResultPanel
      conversationId="chat"
      runEvents={[
        {
          id,
          run_id: id,
          seq: 1,
          type: 'sandbox.session',
          payload: { session_id: id, url: 'https://example.com/' },
        },
      ]}
    />
  </MemoryRouter>
);

const advance = (ms: number) => act(async () => jest.advanceTimersByTimeAsync(ms));
const missing = {
  ok: false,
  status: 404,
  text: async () =>
    JSON.stringify({ detail: { code: 'sandbox.session_not_found', message: '找不到该隔离会话' } }),
};
const live = { ok: true, json: async () => ({ alive: true }), blob: async () => new Blob() };
const expired = { ok: true, json: async () => ({ alive: false }) };

describe('ResultPanel sandbox HTTP responses (#1746)', () => {
  const originalFetch = global.fetch;
  const request = jest.fn();

  beforeEach(() => {
    jest.useFakeTimers();
    global.fetch = request;
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:shot' });
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: jest.fn() });
  });

  afterEach(() => {
    jest.useRealTimers();
    global.fetch = originalFetch;
  });

  it('checks a recycled history session once without requesting either missing picture', async () => {
    const id = 'sbox_history_expired';
    const base = `/api/pico/v1/sandbox/sessions/${id}`;
    const pending = Promise.withResolvers<typeof expired>();
    request.mockImplementation(async (url: string) => url === base ? pending.promise : missing);
    const first = render(panel(id));
    await advance(2_000);
    expect(request.mock.calls.map(([url]) => url)).toEqual([base]);
    expect(request.mock.calls[0][1].cache).toBe('no-store');
    await act(async () => pending.resolve(expired));
    expect(screen.getByText('沙箱已关闭')).toBeVisible();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    first.unmount();
    render(panel(id));
    await advance(16_000);
    expect(screen.getByTestId('sandbox-reopen')).toBeEnabled();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it('checks again before fetching pictures on 重试', async () => {
    const id = 'sbox_retry_expired';
    request.mockImplementation(async (url: string) =>
      url.endsWith(id) ? live : new Promise(() => undefined),
    );
    render(panel(id));
    await advance(0);
    await advance(15_000);
    request.mockClear().mockResolvedValue(expired);
    fireEvent.click(screen.getByTestId('sandbox-retry'));
    await advance(0);
    expect(request.mock.calls.map(([url]) => url)).toEqual([`/api/pico/v1/sandbox/sessions/${id}`]);
    expect(screen.getByText('沙箱已关闭')).toBeVisible();
  });

  it('aborts pending pictures and metadata when polling reports expiry', async () => {
    const id = 'sbox_poll_expired';
    let reads = 0;
    request.mockImplementation(async (url: string) => {
      if (url.endsWith(id)) {
        reads++;
        if (reads === 1) return live;
        if (reads === 3) return expired;
      }
      return new Promise(() => undefined);
    });
    render(panel(id));
    await advance(0);
    await advance(800);
    expect(screen.getByText('沙箱已关闭')).toBeVisible();
    for (const [, init] of request.mock.calls) {
      expect(init.signal.aborted).toBe(true);
    }
    const count = request.mock.calls.length;
    await advance(16_000);
    expect(request).toHaveBeenCalledTimes(count);
  });

  it.each([
    ['metadata', ''],
    ['screenshot', '/screenshot'],
    ['stream', '/stream?ack=1'],
  ])('stops all three requests after a %s 404, including on remount', async (name, suffix) => {
    const id = `sbox_expired_${name}`;
    const base = `/api/pico/v1/sandbox/sessions/${id}`;
    request.mockImplementation(async (url: string) => {
      if (url === base + suffix) return missing;
      if (url.includes('/stream')) return new Promise(() => undefined);
      return live;
    });
    const first = render(panel(id));
    await advance(0);
    expect(screen.getByTestId('sandbox-web-pane')).toHaveAttribute('data-live', 'dead');
    expect(screen.getByText('沙箱已关闭')).toBeVisible();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    if (name === 'metadata') expect(request).toHaveBeenCalledTimes(1);
    for (const [, init] of request.mock.calls) {
      expect(init.signal.aborted).toBe(true);
    }
    const count = request.mock.calls.length;
    await advance(16_000);
    expect(request).toHaveBeenCalledTimes(count);
    first.unmount();
    const second = render(panel(id));
    await advance(0);
    expect(request).toHaveBeenCalledTimes(count);
    expect(screen.getByText('沙箱已关闭')).toBeVisible();

    second.rerender(panel('sbox_next_turn'));
    await advance(0);
    expect(screen.getByTestId('sandbox-web-viewport')).toHaveAttribute(
      'data-session-id',
      'sbox_next_turn',
    );
    const next = '/api/pico/v1/sandbox/sessions/sbox_next_turn';
    expect(
      request.mock.calls
        .slice(count)
        .map(([url]) => url)
        .sort(),
    ).toEqual([next, next + '/screenshot', next + '/stream?ack=1']);
  });

  it('stops the reopened pane when the previous mount receives a late 404', async () => {
    const id = 'sbox_remount_pending';
    let expire!: () => void;
    const pending = new Promise<typeof missing>((resolve) => {
      expire = () => resolve(missing);
    });
    let first = true;
    request.mockImplementation(async (url: string) => {
      if (first && url.endsWith(id)) return pending;
      if (url.includes('/stream')) return new Promise(() => undefined);
      return live;
    });
    const original = render(panel(id));
    original.unmount();
    first = false;
    render(panel(id));
    await advance(0);
    expect(screen.getByTestId('sandbox-web-viewport')).toBeVisible();
    const streams = request.mock.calls.filter(([url]) => url.includes('/stream'));
    expect(streams).toHaveLength(1);
    expect(streams[0][1].signal.aborted).toBe(false);
    const count = request.mock.calls.length;
    await act(async () => expire());
    await advance(5_000);
    expect(request).toHaveBeenCalledTimes(count);
    expect(streams[0][1].signal.aborted).toBe(true);
    expect(screen.getByText('沙箱已关闭')).toBeVisible();
    expect(screen.getByTestId('sandbox-reopen')).toBeEnabled();
  });

  it.each(['503', 'offline'])('keeps polling and retries the stream after %s', async (failure) => {
    request.mockImplementation(async () => {
      if (failure === 'offline') throw new TypeError('Failed to fetch');
      return { ok: false, status: 503, text: async () => 'upstream error, request 404' };
    });
    render(panel(`sbox_temporary_${failure}`));
    await advance(0);
    expect(screen.getByTestId('sandbox-web-pane')).toHaveAttribute('data-live', 'connecting');
    expect(request).toHaveBeenCalledTimes(1);
    request
      .mockClear()
      .mockImplementation(async (url: string) =>
        url.includes('/stream') ? new Promise(() => undefined) : live,
      );
    await advance(5_000);
    expect(screen.getByTestId('sandbox-web-viewport')).toBeVisible();
    expect(request).toHaveBeenCalledWith(
      expect.stringContaining('/stream?ack=1'),
      expect.anything(),
    );
    expect(request).toHaveBeenCalledWith(
      expect.stringMatching(/\/sessions\/\w+$/),
      expect.anything(),
    );
  });
});
