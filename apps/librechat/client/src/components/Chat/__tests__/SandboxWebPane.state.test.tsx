import { act, fireEvent, render, screen } from '@testing-library/react';
import {
  getPicoSandboxScreenshot,
  getPicoSandboxSession,
  holdPicoSandboxSession,
  PicoHttpError,
  postPicoSandboxInput,
  streamPicoSandbox,
  type PicoSandboxFrame,
} from '~/data-provider/pico/api';
import SandboxWebPane from '../SandboxWebPane';

jest.mock('~/data-provider/pico/api', () => ({
  PicoHttpError: jest.requireActual('~/data-provider/pico/api').PicoHttpError,
  destroyPicoSandboxSession: jest.fn(),
  focusPicoSandboxWindow: jest.fn(),
  getPicoSandboxScreenshot: jest.fn(),
  getPicoSandboxSession: jest.fn(),
  holdPicoSandboxSession: jest.fn(),
  openPicoSandboxDocument: jest.fn(),
  postPicoSandboxInput: jest.fn(),
  streamPicoSandbox: jest.fn(),
}));

type Stream = {
  sessionId: string;
  onEvent: (event: PicoSandboxFrame) => void | Promise<void>;
  signal: AbortSignal;
  end: (err?: Error) => void;
};

const never = () => new Promise<never>(() => undefined);
const png = () => new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' });

/**
 * #1596: the pane is in exactly one of connecting / live / reconnecting / failed / dead,
 * never stuck on 打开中, and a stream that was replaced cannot touch the new one.
 */
describe('SandboxWebPane connection states', () => {
  let streams: Stream[] = [];
  const decode = Object.getOwnPropertyDescriptor(Image.prototype, 'decode');
  const shot = getPicoSandboxScreenshot as jest.Mock;
  const meta = getPicoSandboxSession as jest.Mock;

  const pane = () => screen.getByTestId('sandbox-web-pane');
  const advance = (ms: number) =>
    act(async () => {
      await jest.advanceTimersByTimeAsync(ms);
    });
  const frame = (stream: Stream, jpeg: string) =>
    act(async () => {
      await stream.onEvent({ jpeg, width: 640, height: 400 });
    });
  const endStream = (stream: Stream, err?: Error) =>
    act(async () => {
      stream.end(err);
      await jest.advanceTimersByTimeAsync(0);
    });
  const viewportSrc = () => screen.getByTestId('sandbox-web-viewport').getAttribute('src');

  beforeEach(() => {
    jest.useFakeTimers();
    streams = [];
    (streamPicoSandbox as jest.Mock).mockImplementation(
      (sessionId: string, onEvent: Stream['onEvent'], signal: AbortSignal) =>
        new Promise<void>((resolve, reject) => {
          streams.push({
            sessionId,
            onEvent,
            signal,
            end: (err) => (err ? reject(err) : resolve()),
          });
        }),
    );
    shot.mockImplementation(never);
    meta.mockResolvedValue({ alive: true, url: 'https://example.com/' });
    (postPicoSandboxInput as jest.Mock).mockReset().mockResolvedValue({});
    Object.defineProperty(Image.prototype, 'decode', {
      configurable: true,
      value: () => Promise.resolve(),
    });
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => 'blob:p' });
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: jest.fn() });
  });

  afterEach(() => {
    jest.useRealTimers();
    if (decode) {
      Object.defineProperty(Image.prototype, 'decode', decode);
    } else {
      Reflect.deleteProperty(Image.prototype, 'decode');
    }
  });

  it('no first frame: 打开中… turns into 画面没连上 + 重试 after 15 s; 重试 rebuilds only the stream', async () => {
    const onReopen = jest.fn();
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" onReopen={onReopen} />);
    await advance(0);
    expect(pane()).toHaveAttribute('data-live', 'connecting');
    expect(screen.getByTestId('sandbox-web-opening')).toHaveTextContent('打开中…');
    expect(streams).toHaveLength(1);

    await advance(14_900);
    expect(screen.queryByTestId('sandbox-failed')).not.toBeInTheDocument();
    await advance(100);
    expect(pane()).toHaveAttribute('data-live', 'failed');
    expect(screen.getByTestId('sandbox-failed')).toHaveTextContent('画面没连上');
    expect(screen.queryByTestId('sandbox-web-opening')).not.toBeInTheDocument();
    expect(streams[0].signal.aborted).toBe(true);

    // Failed waits for the teacher: no polling, no stream retries behind the message.
    const shots = shot.mock.calls.length;
    await advance(10_000);
    expect(shot.mock.calls.length).toBe(shots);
    expect(streams).toHaveLength(1);

    await act(async () => {
      fireEvent.click(screen.getByTestId('sandbox-retry'));
    });
    expect(onReopen).not.toHaveBeenCalled();
    expect(streams).toHaveLength(2);
    expect(streams[1].sessionId).toBe('sbox_s');
    expect(pane()).toHaveAttribute('data-live', 'connecting');
    expect(screen.getByTestId('sandbox-web-opening')).toHaveTextContent('打开中…');

    await frame(streams[1], 'NEW');
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(viewportSrc()).toBe('data:image/jpeg;base64,NEW');
    expect(screen.queryByTestId('sandbox-failed')).not.toBeInTheDocument();
  });

  it('screenshot fails (not 404) before any picture: no red text under 打开中, then failed', async () => {
    shot.mockRejectedValue(new Error('pico 502: bad gateway'));
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    expect(screen.getByTestId('sandbox-web-opening')).toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();

    await advance(5_000);
    expect(shot.mock.calls.length).toBeGreaterThan(1);
    expect(screen.getByTestId('sandbox-web-opening')).toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();

    await advance(10_000);
    expect(pane()).toHaveAttribute('data-live', 'failed');
    expect(screen.getByTestId('sandbox-failed')).toHaveTextContent('画面没连上');
    expect(screen.queryByTestId('sandbox-web-opening')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();
  });

  it('a dropped stream covers the last frame with 正在重连 and clears it when frames return', async () => {
    shot.mockRejectedValue(new Error('pico 503: unavailable'));
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'AAA');
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();

    await endStream(streams[0], new Error('stream stopped'));
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    expect(screen.getByTestId('sandbox-reconnecting')).toHaveTextContent('连接已断开，正在重连…');
    expect(viewportSrc()).toBe('data:image/jpeg;base64,AAA');
    expect(screen.queryByTestId('sandbox-web-opening')).not.toBeInTheDocument();

    await advance(400); // the PNG fallback fails too: still reconnecting, no red text
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();

    await advance(4_600);
    expect(streams).toHaveLength(2);
    await frame(streams[1], 'BBB');
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
    expect(viewportSrc()).toBe('data:image/jpeg;base64,BBB');
  });

  it('a screenshot failing after frames took over does not cover the live stream', async () => {
    let failShot!: (err: Error) => void;
    shot.mockImplementationOnce(
      () =>
        new Promise<Blob>((_resolve, reject) => {
          failShot = reject;
        }),
    );
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'AAA');
    await act(async () => {
      failShot(new Error('pico 502: bad gateway'));
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
  });

  it('reconnects that keep failing end in failed after three retry rounds', async () => {
    shot.mockRejectedValue(new Error('pico 503: unavailable'));
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'AAA');
    await endStream(streams[0], new Error('stream stopped'));
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');

    await advance(5_000);
    await endStream(streams[1], new Error('stream stopped'));
    await advance(5_000);
    expect(streams).toHaveLength(3);
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    // The third retry hangs (no answer at all): the limit still ends it.
    await advance(4_900);
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    await advance(100);
    expect(pane()).toHaveAttribute('data-live', 'failed');
    expect(screen.getByTestId('sandbox-failed')).toHaveTextContent('画面没连上');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-viewport')).not.toBeInTheDocument();
    expect(streams[2].signal.aborted).toBe(true);
    await advance(10_000);
    expect(streams).toHaveLength(3);
  });

  it('a polled window (office / files): one failed screenshot is not a drop, 5 s of them is', async () => {
    shot.mockResolvedValue(png());
    render(<SandboxWebPane sessionId="sbox_s" kind="writer" />);
    await advance(0);
    await act(async () => {
      await streams[0].onEvent({ poll: true });
    });
    expect(pane()).toHaveAttribute('data-live', 'live');

    await endStream(streams[0]);
    expect(pane()).toHaveAttribute('data-live', 'live');

    // A page in navigation misses one screenshot: nothing flashes, the typing box stays.
    shot.mockRejectedValueOnce(new Error('pico 400: sandbox.raster_failed'));
    await advance(400);
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
    expect(screen.getByTestId('sandbox-web-type')).toBeInTheDocument();
    await advance(400);
    expect(pane()).toHaveAttribute('data-live', 'live');

    // Screenshots failing with none landed for STREAM_RETRY_MS (last one at 800 ms) is a drop.
    shot.mockRejectedValue(new Error('pico 400: sandbox.raster_failed'));
    await advance(400);
    await advance(4_600);
    expect(pane()).toHaveAttribute('data-live', 'live');
    await advance(400);
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    expect(screen.getByTestId('sandbox-reconnecting')).toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();

    shot.mockResolvedValue(png());
    await advance(400);
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
  });

  it('frames stop on a still page, then polling takes over: its first failed screenshot is not a drop', async () => {
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'AAA');
    await advance(6_000); // a still page sends no new frame
    expect(pane()).toHaveAttribute('data-live', 'live');

    shot.mockRejectedValue(new Error('pico 400: sandbox.raster_failed'));
    await act(async () => {
      await streams[0].onEvent({ poll: true });
    });
    await advance(400);
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();

    // The polled window counts its 5 s from the switch, not from the last frame.
    await advance(4_400);
    expect(pane()).toHaveAttribute('data-live', 'live');
    await advance(400);
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
  });

  it('an older screenshot answering late does not clear red text while reconnecting', async () => {
    const pending: Array<{ resolve: (blob: Blob) => void; reject: (err: Error) => void }> = [];
    shot.mockResolvedValueOnce(png()).mockImplementation(
      () =>
        new Promise<Blob>((resolve, reject) => {
          pending.push({ resolve, reject });
        }),
    );
    render(<SandboxWebPane sessionId="sbox_s" kind="writer" />);
    await advance(0);
    await advance(800);
    expect(pending).toHaveLength(2);
    await act(async () => {
      pending[1].resolve(png());
      await jest.advanceTimersByTimeAsync(0);
    });

    // pending[0] stays out (a slow screenshot); the newer ones fail for 5 s.
    await advance(5_200);
    await act(async () => {
      pending.slice(2).forEach((p) => p.reject(new Error('pico 502: bad gateway')));
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');

    (postPicoSandboxInput as jest.Mock).mockRejectedValueOnce(new Error('pico 500: boom'));
    await act(async () => {
      fireEvent.change(screen.getByTestId('sandbox-web-type'), { target: { value: 'a' } });
      await jest.advanceTimersByTimeAsync(60);
    });
    expect(screen.getByTestId('sandbox-web-error')).toHaveTextContent('操作未送出，请重试');

    await act(async () => {
      pending[0].resolve(png());
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    expect(screen.getByTestId('sandbox-web-error')).toHaveTextContent('操作未送出，请重试');
  });

  it('screenshots landing out of order: an older answer never replaces or undoes a newer one', async () => {
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: (blob: Blob) => `blob:${blob.size}`,
    });
    const pending: Array<{ resolve: (blob: Blob) => void; reject: (err: Error) => void }> = [];
    shot.mockResolvedValueOnce(new Blob(['x'])).mockImplementation(
      () =>
        new Promise<Blob>((resolve, reject) => {
          pending.push({ resolve, reject });
        }),
    );
    render(<SandboxWebPane sessionId="sbox_s" kind="writer" />);
    await advance(0);
    expect(viewportSrc()).toBe('blob:1');

    await advance(800); // two requests in flight, 400 ms apart
    expect(pending).toHaveLength(2);
    await act(async () => {
      pending[1].resolve(new Blob(['xxxx']));
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(viewportSrc()).toBe('blob:4');
    await act(async () => {
      pending[0].resolve(new Blob(['xx']));
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(viewportSrc()).toBe('blob:4');

    await advance(800);
    expect(pending).toHaveLength(4);
    await act(async () => {
      pending[3].resolve(new Blob(['xxx']));
      await jest.advanceTimersByTimeAsync(0);
    });
    await act(async () => {
      pending[2].reject(new Error('pico 502: bad gateway'));
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(viewportSrc()).toBe('blob:3');
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
  });

  it('held by the teacher: 交还 AI stays reachable while reconnecting and after it fails', async () => {
    const hold = holdPicoSandboxSession as jest.Mock;
    hold
      .mockReset()
      .mockRejectedValueOnce(new Error('pico 500: boom'))
      .mockResolvedValueOnce({ human_hold: false, ai_acting: false });
    meta.mockResolvedValue({ alive: true, url: 'https://example.com/', human_hold: true, ai_acting: false });
    shot.mockRejectedValue(new Error('pico 503: unavailable'));
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'AAA');
    expect(screen.getByTestId('sandbox-takeover-bar')).toHaveAttribute('data-state', 'human');

    await endStream(streams[0], new Error('stream stopped'));
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    expect(screen.getByTestId('sandbox-handback')).toBeInTheDocument();

    await advance(15_000);
    expect(pane()).toHaveAttribute('data-live', 'failed');
    expect(screen.getByTestId('sandbox-handback')).toBeInTheDocument();
    await act(async () => {
      fireEvent.click(screen.getByTestId('sandbox-handback'));
    });
    expect(screen.getByTestId('sandbox-web-error')).toHaveTextContent('交还没成功，请再点一次');
    await act(async () => {
      fireEvent.click(screen.getByTestId('sandbox-handback'));
    });
    expect(hold.mock.calls).toEqual([
      ['sbox_s', false],
      ['sbox_s', false],
    ]);
    expect(screen.queryByTestId('sandbox-takeover-bar')).not.toBeInTheDocument();
  });

  it('idle page: 让 AI 接着做 stays while reconnecting, and typing keeps going into the page', async () => {
    const node = <div data-testid="hand-back-node" />;
    meta.mockResolvedValue({ alive: true, url: 'https://example.com/', human_hold: false, ai_acting: false });
    shot.mockRejectedValue(new Error('pico 503: unavailable'));
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" handBack={node} />);
    await advance(0);
    await frame(streams[0], 'AAA');
    expect(screen.getByTestId('hand-back-node')).toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-handback-raised')).not.toBeInTheDocument();
    const typer = screen.getByTestId('sandbox-web-type');
    typer.focus();

    await endStream(streams[0], new Error('stream stopped'));
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    // Raised above the reconnecting strip, which sits at the bottom and would take its clicks.
    expect(screen.getByTestId('sandbox-handback-raised')).toContainElement(
      screen.getByTestId('hand-back-node'),
    );
    expect(screen.getByTestId('sandbox-web-type')).toBe(typer);
    expect(document.activeElement).toBe(typer);
    await act(async () => {
      fireEvent.change(typer, { target: { value: 'abc' } });
      await jest.advanceTimersByTimeAsync(60);
    });
    expect(postPicoSandboxInput).toHaveBeenCalledWith('sbox_s', { text: 'abc' }, streams[0].signal);
    // The keys went in; the picture still being down is not 操作未送出.
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();
  });

  it.each(['live', 'failed'])(
    'a late screenshot 404 ends the same session even after it reached %s',
    async (state) => {
      let rejectShot!: (err: Error) => void;
      shot.mockImplementationOnce(
        () => new Promise((_resolve, reject) => { rejectShot = reject; }),
      );
      if (state === 'live') {
        shot.mockResolvedValue(png());
      }
      render(<SandboxWebPane sessionId={`sbox_late_${state}`} kind="browser" />);
      await advance(state === 'live' ? 400 : 15_000);
      expect(pane()).toHaveAttribute('data-live', state);
      const shots = shot.mock.calls.length;
      await act(async () => rejectShot(new PicoHttpError('找不到该隔离会话', 0, 404)));
      expect(pane()).toHaveAttribute('data-live', 'dead');
      await advance(5_000);
      expect(shot).toHaveBeenCalledTimes(shots);
      expect(meta).toHaveBeenCalledTimes(shots);
      expect(streams[0].signal.aborted).toBe(true);
    },
  );

  it('404 still means the sandbox is closed: 沙箱已关闭 + 重新打开', async () => {
    const onReopen = jest.fn();
    shot.mockRejectedValue(new PicoHttpError('找不到该隔离会话', 0, 404));
    render(
      <SandboxWebPane
        sessionId="sbox_closed"
        kind="browser"
        initialUrl="https://example.com/"
        onReopen={onReopen}
      />,
    );
    await advance(0);
    expect(pane()).toHaveAttribute('data-live', 'dead');
    expect(screen.getByTestId('sandbox-dead-copy')).toHaveTextContent('沙箱已关闭');
    expect(screen.queryByTestId('sandbox-failed')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('sandbox-reopen'));
    expect(onReopen).toHaveBeenCalledWith({ url: 'https://example.com/', kind: 'browser' });
  });

  it('red text is for failed actions while live, not for a dropped picture', async () => {
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'AAA');
    const img = screen.getByTestId('sandbox-web-viewport');
    img.getBoundingClientRect = () =>
      ({ left: 0, top: 0, width: 640, height: 400, right: 640, bottom: 400 }) as DOMRect;
    (postPicoSandboxInput as jest.Mock).mockRejectedValueOnce(new Error('pico 500: boom'));
    await act(async () => {
      fireEvent.click(img, { clientX: 10, clientY: 10 });
      await jest.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('sandbox-web-error')).toHaveTextContent('操作未送出，请重试');

    await endStream(streams[0], new Error('stream stopped'));
    expect(pane()).toHaveAttribute('data-live', 'reconnecting');
    expect(screen.queryByTestId('sandbox-web-error')).not.toBeInTheDocument();
  });

  it('after 重试, the old stream and screenshot answering late change nothing', async () => {
    let lateShot!: (blob: Blob) => void;
    shot.mockImplementationOnce(
      () =>
        new Promise<Blob>((resolve) => {
          lateShot = resolve;
        }),
    );
    render(<SandboxWebPane sessionId="sbox_s" kind="browser" />);
    await advance(15_000);
    expect(pane()).toHaveAttribute('data-live', 'failed');
    await act(async () => {
      fireEvent.click(screen.getByTestId('sandbox-retry'));
    });
    expect(streams).toHaveLength(2);

    await frame(streams[0], 'OLD');
    await act(async () => {
      lateShot(png());
      await jest.advanceTimersByTimeAsync(0);
    });
    await endStream(streams[0], new Error('old stream stopped'));
    expect(pane()).toHaveAttribute('data-live', 'connecting');
    expect(screen.queryByTestId('sandbox-web-viewport')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();

    await frame(streams[1], 'NEW');
    await frame(streams[0], 'OLD2');
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(viewportSrc()).toBe('data:image/jpeg;base64,NEW');
  });

  it('after the session changes, the old session answering late changes nothing', async () => {
    let goneA!: (err: Error) => void;
    const gone = new Promise<never>((_resolve, reject) => {
      goneA = reject;
    });
    gone.catch(() => undefined);
    meta.mockResolvedValueOnce({ alive: true }).mockImplementation((id: string) =>
      id === 'sbox_a' ? gone : Promise.resolve({ alive: true, url: 'https://example.com/b' }),
    );
    shot.mockImplementation((id: string) => (id === 'sbox_a' ? gone : never()));
    const { rerender } = render(<SandboxWebPane sessionId="sbox_a" kind="browser" />);
    await advance(0);
    await frame(streams[0], 'A1');
    await advance(2_000); // Leave a metadata refresh for A in flight.
    rerender(<SandboxWebPane sessionId="sbox_b" kind="browser" />);
    await advance(0);
    expect(streams.map((s) => s.sessionId)).toEqual(['sbox_a', 'sbox_b']);

    await frame(streams[1], 'B1');
    await frame(streams[0], 'A2');
    expect(viewportSrc()).toBe('data:image/jpeg;base64,B1');

    await act(async () => {
      goneA(new PicoHttpError('找不到该隔离会话', 0, 404));
      await jest.advanceTimersByTimeAsync(0);
    });
    await endStream(streams[0], new PicoHttpError('找不到该隔离会话', 0, 404));
    expect(pane()).toHaveAttribute('data-live', 'live');
    expect(screen.queryByTestId('sandbox-reconnecting')).not.toBeInTheDocument();
    expect(viewportSrc()).toBe('data:image/jpeg;base64,B1');
  });
});
