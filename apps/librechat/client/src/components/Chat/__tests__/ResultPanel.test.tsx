import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import type { TMessage } from 'librechat-data-provider';
import {
  destroyPicoSandboxSession,
  getPicoArtifactContent,
  picoAuthedGet,
  getPicoSandboxScreenshot,
  getPicoSandboxSession,
  openPicoSandboxBrowser,
  PicoHttpError,
  openPicoSandboxDocument,
  postPicoSandboxInput,
  streamPicoSandbox,
  type PicoArtifact,
  type PicoRun,
  type PicoRunEvent,
} from '~/data-provider/pico/api';
import { usePicoTaskLedger } from '~/hooks/Pico/usePicoTaskLedger';
import * as api from '~/data-provider/pico/api';
import { GENERIC_RETRY } from '~/utils/picoTeacherText';
import { peekPendingPreviewId, stashPendingPreviewId } from '~/utils/picoOpenInPane';
import ResultPanel, { formatRunTokenUsage } from '../ResultPanel';

jest.mock('~/data-provider/pico/api', () => ({
  PicoHttpError: jest.requireActual('~/data-provider/pico/api').PicoHttpError,
  getPicoArtifactContent: jest.fn(),
  listPicoTasks: jest.fn(),
  getPicoTask: jest.fn(),
  listPicoTaskRuns: jest.fn(),
  listPicoRunEvents: jest.fn(),
  listPicoConversationArtifacts: jest.fn(),
  picoAuthedGet: jest.fn(),
  getPicoSandboxScreenshot: jest.fn(),
  getPicoSandboxSession: jest.fn(),
  postPicoSandboxInput: jest.fn(),
  streamPicoSandbox: jest.fn(() => new Promise(() => {})),
  destroyPicoSandboxSession: jest.fn(),
  openPicoSandboxBrowser: jest.fn(),
  openPicoSandboxDocument: jest.fn(),
  focusPicoSandboxWindow: jest.fn(),
  listPicoMemory: jest.fn().mockResolvedValue({ files: [] }),
  deletePicoMemory: jest.fn(),
}));
jest.mock('~/utils', () => ({
  cn: (...values: Array<string | false | null | undefined>) => values.filter(Boolean).join(' '),
}));

const mockGetPicoArtifactContent = getPicoArtifactContent as jest.MockedFunction<
  typeof getPicoArtifactContent
>;
const mockPicoAuthedGet = picoAuthedGet as jest.MockedFunction<typeof picoAuthedGet>;

function renderPanel(picoArtifacts: PicoArtifact[]) {
  return render(
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <ResultPanel picoArtifacts={picoArtifacts} run={run()} runStatusLabel="已完成" />
    </MemoryRouter>,
  );
}

function run(tokenUsage?: Record<string, unknown>): PicoRun {
  return {
    id: 'run-1',
    task_id: 'task-1',
    status: 'succeeded',
    token_usage: tokenUsage,
  };
}

describe('ResultPanel token usage', () => {
  it('never formats token counts for teachers', () => {
    expect(formatRunTokenUsage(run({ total_tokens: 1234 }))).toBeNull();
    expect(
      formatRunTokenUsage(run({ input_tokens: 1000, output_tokens: 234, total_tokens: 1234 })),
    ).toBeNull();
    expect(
      formatRunTokenUsage(
        run({ prompt_tokens: 10, completion_tokens: 5, total_tokens: 15, estimated: true }),
      ),
    ).toBeNull();
    expect(formatRunTokenUsage(run({ skill_snapshot: { id: 'analysis' } }))).toBeNull();
  });

  it('does not show a parallel token billing line for teachers', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel run={run({ total_tokens: 42 })} runStatusLabel="已完成" />
      </MemoryRouter>,
    );

    expect(screen.queryByTestId('result-token-usage')).not.toBeInTheDocument();
    expect(screen.queryByText(/tokens/i)).not.toBeInTheDocument();
  });

  it('does not surface estimated token counts on the result overview', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run({ total_tokens: 99, estimated: true })}
          runStatusLabel="已完成"
        />
      </MemoryRouter>,
    );

    expect(screen.queryByTestId('result-token-usage')).not.toBeInTheDocument();
  });

  it('shows the failed user message consistently in the overview and timeline', () => {
    const failedRun = { ...run(), status: 'failed', error: 'technical provider failure' };
    const events: PicoRunEvent[] = [
      {
        id: 'event-failed',
        run_id: failedRun.id,
        seq: 1,
        type: 'run.status',
        payload: {
          status: 'failed',
          user_message: '这会儿有点忙，请稍后重试。',
        },
      },
    ];

    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={failedRun}
          runEvents={events}
          runStatusLabel="失败：这会儿有点忙，请稍后重试。"
        />
      </MemoryRouter>,
    );

    expect(screen.getByTestId('result-status-banner')).toHaveTextContent(
      '失败：这会儿有点忙，请稍后重试。',
    );
    expect(screen.getByText('这会儿有点忙，请稍后重试。')).toBeInTheDocument();
    expect(screen.queryByText(/technical provider failure/)).not.toBeInTheDocument();
  });

  it('exposes result-panel-rerun on the status banner when canRerun', async () => {
    const user = userEvent.setup();
    const onRerun = jest.fn();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={{ ...run(), status: 'failed' }}
          runStatusLabel="失败：本次回答超出长度上限"
          canRerun
          onRerun={onRerun}
        />
      </MemoryRouter>,
    );

    const btn = screen.getByTestId('result-panel-rerun');
    expect(btn).toBeInTheDocument();
    await user.click(btn);
    expect(onRerun).toHaveBeenCalledTimes(1);
  });
});

describe('ResultPanel artifact actions', () => {
  let openSpy: jest.SpyInstance;
  let anchorClickSpy: jest.SpyInstance;
  let createObjectURL: jest.Mock;
  let revokeObjectURL: jest.Mock;
  let preview: { opener: Window | null; location: { href: string }; close: jest.Mock };

  beforeEach(() => {
    preview = { opener: null, location: { href: '' }, close: jest.fn() };
    openSpy = jest.spyOn(window, 'open').mockReturnValue(preview as unknown as Window);
    anchorClickSpy = jest.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    createObjectURL = jest.fn(() => `blob:artifact-${createObjectURL.mock.calls.length}`);
    revokeObjectURL = jest.fn();
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: createObjectURL });
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: revokeObjectURL });
    mockGetPicoArtifactContent.mockReset();
  });

  afterEach(() => {
    openSpy.mockRestore();
    anchorClickSpy.mockRestore();
  });

  it('opens and downloads inline content without calling the blob API', async () => {
    const user = userEvent.setup();
    renderPanel([
      {
        id: 'artifact-inline',
        title: '课程总结.md',
        kind: 'markdown',
        inline: '课程总结内容',
      },
    ]);

    expect(screen.getByText('课程总结.md')).toBeInTheDocument();
    expect(screen.getByText('markdown · 18B')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '打开' }));
    const pane = await screen.findByTestId('artifact-pane-preview');
    expect(pane).toHaveAttribute('data-kind', 'text');
    expect(screen.getByTestId('artifact-inline-preview')).toHaveTextContent('课程总结内容');
    expect(mockGetPicoArtifactContent).not.toHaveBeenCalled();
    expect(openSpy).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: '关闭预览' }));
    await user.click(screen.getByRole('button', { name: '下载课程总结.md' }));
    await waitFor(() => expect(anchorClickSpy).toHaveBeenCalledTimes(1));
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(mockGetPicoArtifactContent).not.toHaveBeenCalled();
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:artifact-1');
  });

  it('uses the content API for both open and download when inline content is absent', async () => {
    const user = userEvent.setup();
    mockGetPicoArtifactContent
      .mockResolvedValueOnce(new Blob(['remote preview'], { type: 'text/plain' }))
      .mockResolvedValueOnce(new Blob(['remote download'], { type: 'text/plain' }));
    renderPanel([
      {
        id: 'artifact-blob',
        title: '成绩.csv',
        kind: 'csv',
      },
    ]);

    await user.click(screen.getByRole('button', { name: '打开' }));
    await waitFor(() =>
      expect(mockGetPicoArtifactContent).toHaveBeenNthCalledWith(1, 'artifact-blob', false),
    );

    await user.click(screen.getByRole('button', { name: '下载成绩.csv' }));
    await waitFor(() =>
      expect(mockGetPicoArtifactContent).toHaveBeenNthCalledWith(2, 'artifact-blob', true),
    );
    expect(anchorClickSpy).toHaveBeenCalledTimes(1);
  });

  it('shows honest fallbacks for an empty title and kind', () => {
    renderPanel([
      {
        id: 'artifact-untitled',
        title: '  ',
        kind: '  ',
        inline: '',
      },
    ]);

    expect(screen.getByText('未命名产物')).toBeInTheDocument();
    expect(screen.getByText('类型未知 · 0B')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '下载未命名产物' })).toBeEnabled();
  });

  it('shows a short safe error when opening fails', async () => {
    const user = userEvent.setup();
    mockGetPicoArtifactContent.mockRejectedValue(
      new Error('pico 500: storage password and internal stack trace'),
    );
    renderPanel([
      {
        id: 'artifact-open-failure',
        title: '结果.txt',
        kind: 'text',
      },
    ]);

    await user.click(screen.getByRole('button', { name: '打开' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('打开产物失败，请稍后重试');
    expect(screen.queryByText(/storage password|stack trace/)).not.toBeInTheDocument();
    expect(openSpy).not.toHaveBeenCalled();
  });

  it('shows a permission-safe error when downloading fails', async () => {
    const user = userEvent.setup();
    mockGetPicoArtifactContent.mockRejectedValue(new Error('pico 404: internal object key'));
    renderPanel([
      {
        id: 'artifact-download-failure',
        title: '报告.txt',
        kind: 'text',
      },
    ]);

    await user.click(screen.getByRole('button', { name: '下载报告.txt' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('下载产物失败：产物不存在或无权限');
    expect(screen.queryByText(/internal object key/)).not.toBeInTheDocument();
  });
});

describe('ResultPanel search sources', () => {
  it('does not park 来源 on top of the sandbox screen', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'search-1',
              run_id: 'run-1',
              seq: 1,
              type: 'search.sources',
              payload: {
                tool: 'web_search',
                honest_miss: false,
                sources: [{ title: 'Gov', url: 'https://www.gov.cn/a' }],
              },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId('pico-search-sources')).not.toBeInTheDocument();
    expect(screen.queryByTestId('pico-search-source-link')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-open-files')).not.toBeInTheDocument();
  });

  it('does not show honest-miss 来源 in the right rail either', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'search-miss',
              run_id: 'run-1',
              seq: 1,
              type: 'search.sources',
              payload: { tool: 'web_search', honest_miss: true, sources: [] },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId('pico-search-sources-miss')).not.toBeInTheDocument();
    expect(screen.queryByTestId('pico-search-sources')).not.toBeInTheDocument();
  });
});

describe('ResultPanel T-RESULT-OPEN-IN-PANE', () => {
  const mockOpenBrowser = openPicoSandboxBrowser as jest.MockedFunction<
    typeof openPicoSandboxBrowser
  >;

  beforeEach(() => {
    window.localStorage.removeItem('pico.resultPaneWidth');
    mockOpenBrowser.mockReset();
    mockGetPicoArtifactContent.mockReset();
    (getPicoSandboxScreenshot as jest.Mock).mockResolvedValue(
      new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }),
    );
    (getPicoSandboxSession as jest.Mock).mockResolvedValue({
      alive: true,
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://example.com/',
      title: 'Example Domain',
    });
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: jest.fn(() => 'blob:pane'),
    });
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: jest.fn() });
  });

  it('T1: opening html fills the result pane and does not need window.open', async () => {
    const user = userEvent.setup();
    const openSpy = jest.spyOn(window, 'open');
    renderPanel([
      {
        id: 'art-html',
        title: 'page.html',
        kind: 'html',
        inline: '<html><body><h1>Hello pane</h1></body></html>',
      },
    ]);
    await user.click(screen.getByRole('button', { name: '打开' }));
    const pane = await screen.findByTestId('artifact-pane-preview');
    expect(pane).toHaveAttribute('data-kind', 'html');
    expect(screen.getByTestId('artifact-html-iframe')).toBeInTheDocument();
    expect(openSpy).not.toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it('T2: opening png shows the image in the pane', async () => {
    const user = userEvent.setup();
    mockGetPicoArtifactContent.mockResolvedValue(
      new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }),
    );
    renderPanel([{ id: 'art-png', title: 'shot.png', kind: 'image' }]);
    await user.click(screen.getByRole('button', { name: '打开' }));
    const pane = await screen.findByTestId('artifact-pane-preview');
    expect(pane).toHaveAttribute('data-kind', 'image');
    expect(screen.getByTestId('artifact-image')).toBeInTheDocument();
  });

  it('T3: opening txt/md shows body text in the pane', async () => {
    const user = userEvent.setup();
    renderPanel([{ id: 'art-txt', title: 'notes.txt', kind: 'text', inline: '正文可见' }]);
    await user.click(screen.getByRole('button', { name: '打开' }));
    const pane = await screen.findByTestId('artifact-pane-preview');
    expect(pane).toHaveAttribute('data-kind', 'text');
    expect(screen.getByTestId('artifact-inline-preview')).toHaveTextContent('正文可见');
  });

  it('T4/F2: opening docx shows the content box, not LibreOffice chrome', async () => {
    const user = userEvent.setup();
    const htmlBlob = new Blob(
      [
        '<!doctype html><html><body><article class="page"><h1>报告</h1><p>正文</p></article></body></html>',
      ],
      { type: 'text/html' },
    );
    mockGetPicoArtifactContent.mockResolvedValueOnce(htmlBlob);
    renderPanel([{ id: 'art-docx', title: '报告.docx', kind: 'docx' }]);
    await user.click(screen.getByRole('button', { name: '打开' }));
    const pane = await screen.findByTestId('artifact-pane-preview');
    expect(pane).toHaveAttribute('data-kind', 'office');
    expect(await screen.findByTestId('artifact-office-iframe')).toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-pane')).not.toBeInTheDocument();
    expect(screen.queryByTestId('artifact-office-download')).not.toBeInTheDocument();
    expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    expect(mockGetPicoArtifactContent).toHaveBeenCalledWith('art-docx', false, {
      preview: true,
    });
  });

  it('sandbox_document_open shows the content box in 沙箱, not a LibreOffice screenshot', async () => {
    const htmlBlob = new Blob(
      [
        '<!doctype html><html><body><article class="page"><h1>报告</h1><p>正文</p></article></body></html>',
      ],
      { type: 'text/html' },
    );
    mockGetPicoArtifactContent.mockResolvedValueOnce(htmlBlob);
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          picoArtifacts={[{ id: 'art-docx', title: '报告.docx', kind: 'docx' }]}
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'open-1',
              run_id: 'run-1',
              seq: 1,
              type: 'tool.result',
              payload: {
                tool: 'sandbox_document_open',
                ok: true,
                result: {
                  view: 'content-box',
                  artifact_id: 'art-docx',
                  filename: '报告.docx',
                  kind: 'writer',
                  human_copy: '沙箱内容框：只渲染页面/幻灯片，不是 Writer/Impress 整窗。',
                },
              },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('artifact-office-iframe')).toBeInTheDocument();
    expect(screen.getByTestId('artifact-pane-preview')).toHaveAttribute('data-kind', 'office');
    expect(screen.queryByTestId('sandbox-web-pane')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-viewport')).not.toBeInTheDocument();
    expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    expect(mockGetPicoArtifactContent).toHaveBeenCalledWith('art-docx', false, {
      preview: true,
    });
  });

  it.each([true, false])(
    'keeps the click on B for this run only, then previews A on retry (prior event: %s)',
    async (priorEvent) => {
      const messages = [
        {
          messageId: 'u1',
          conversationId: 'c1',
          parentMessageId: null,
          isCreatedByUser: true,
          text: '准备报告',
        },
      ];
      const files = [
        { id: 'art-a', title: '报告A.docx', kind: 'docx' },
        { id: 'art-b', title: '笔记B.md', kind: 'markdown', inline: 'B 文件正文' },
      ];
      const openA = (runId: string): PicoRunEvent => ({
        id: 'open-' + runId,
        run_id: runId,
        seq: 1,
        type: 'tool.result',
        payload: {
          tool: 'sandbox_document_open',
          ok: true,
          result: {
            view: 'content-box',
            artifact_id: 'art-a',
            filename: '报告A.docx',
            kind: 'writer',
          },
        },
      });
      const panel = (id: string, events: PicoRunEvent[], turns = messages) => (
        <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <ResultPanel
            messages={turns}
            picoArtifacts={files}
            run={{ ...run(), id }}
            runEvents={events}
          />
        </MemoryRouter>
      );
      mockGetPicoArtifactContent.mockResolvedValue(
        new Blob(['<article>自动 A</article>'], { type: 'text/html' }),
      );
      stashPendingPreviewId('art-b');
      const { rerender } = render(panel('run-1', priorEvent ? [openA('run-1')] : []));
      expect(await screen.findByTestId('artifact-inline-preview')).toHaveTextContent('B 文件正文');
      expect(peekPendingPreviewId()).toBeNull();
      expect(mockGetPicoArtifactContent).not.toHaveBeenCalled();

      // 再跑一次清空事件，沿用同一条用户消息。
      rerender(panel('run-2', []));
      rerender(panel('run-2', [openA('run-2')]));
      expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute(
        'title',
        '报告A.docx',
      );
      expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
      expect(mockGetPicoArtifactContent).toHaveBeenCalledWith('art-a', false, { preview: true });

      // 下一条消息先到，台账随后更新运行，最后才返回新运行的事件。
      act(() => stashPendingPreviewId('art-b'));
      expect(await screen.findByTestId('artifact-inline-preview')).toHaveTextContent('B 文件正文');
      const nextMessages = [...messages, { ...messages[0], messageId: 'u2', text: '再写份笔记' }];
      rerender(panel('run-2', [openA('run-2')], nextMessages));
      expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
      rerender(panel('run-3', [openA('run-2')], nextMessages));
      expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    },
  );

  const note = { id: 'note', title: '笔记.md', kind: 'markdown', inline: '会话 A 的正文' };
  const browserEvent: PicoRunEvent = {
    id: 'web',
    run_id: 'run-1',
    seq: 1,
    type: 'sandbox.session',
    payload: { session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa', url: 'https://example.com/' },
  };
  const previewPanel = (conversationId: string, files: PicoArtifact[], events: PicoRunEvent[]) => (
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <ResultPanel
        conversationId={conversationId}
        picoArtifacts={files}
        run={run()}
        runEvents={events}
      />
    </MemoryRouter>
  );

  const officeFile = { id: 'doc', title: '教案.docx', kind: 'docx' };
  const openDoc: PicoRunEvent = {
    id: 'open-doc',
    run_id: 'run-1',
    seq: 1,
    type: 'tool.result',
    payload: {
      tool: 'sandbox_document_open',
      result: { artifact_id: officeFile.id, filename: officeFile.title, view: 'content-box' },
    },
  };

  it('opens HTML with ledger images using the rendered content response', async () => {
    const page = { id: 'html', title: '课件.html', kind: 'html', inline: '<img src="pico-artifact:cover">' };
    const html = '<img src="data:image/png;base64,YQ==">';
    mockGetPicoArtifactContent.mockResolvedValue(new Blob([html], { type: 'text/plain' }));
    stashPendingPreviewId(page.id);
    render(previewPanel('a', [page], []));
    const frame = await screen.findByTestId('artifact-html-iframe');
    expect(frame).toHaveAttribute('srcdoc', html);
    expect(mockGetPicoArtifactContent).toHaveBeenCalledWith(page.id, false);
  });

  it.each(['empty.txt', 'empty.py', 'empty.html'])('allows closing an empty preview of %s', async (title) => {
    const file = { id: 'empty', title, kind: title.split('.')[1], inline: '' };
    mockGetPicoArtifactContent.mockResolvedValue(new Blob(['<article>自动</article>'], { type: 'text/html' }));
    stashPendingPreviewId(file.id);
    const { rerender } = render(previewPanel('a', [file], []));
    await act(async () => {});
    expect(screen.getByTestId('artifact-pane-preview')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '关闭预览' }));
    rerender(previewPanel('a', [file], [openDoc]));
    expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', officeFile.title);
  });

  it.each(['panel', 'sandbox', 'lookup'])('protects a manual selection from the %s until close', async (source) => {
    const manual = { id: 'manual', title: '练习.docx', kind: 'docx' };
    const events = source === 'panel' ? [] : [browserEvent];
    const files = source === 'lookup' ? [] : [manual];
    jest.mocked(getPicoSandboxSession).mockResolvedValue({
      kind: 'files', files: [{ name: manual.title }],
    });
    jest.mocked(openPicoSandboxDocument).mockResolvedValue({ artifact_id: manual.id });
    mockGetPicoArtifactContent.mockResolvedValue(new Blob(['<article>预览</article>'], { type: 'text/html' }));
    const { rerender } = render(previewPanel('a', files, events));
    const button = source === 'panel' ? 'artifact-open-button' : 'sandbox-file-' + manual.title;
    fireEvent.click(await screen.findByTestId(button));
    expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', manual.title);
    const later = [...events, { ...openDoc, seq: 2 }];
    rerender(previewPanel('a', files, later));
    expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: '关闭预览' }));
    rerender(previewPanel('a', files, [...later, { ...openDoc, seq: 3 }]));
    expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', officeFile.title);
  });

  it('reserves a sandbox selection while looking it up and releases it on failure', async () => {
    jest.mocked(getPicoSandboxSession).mockResolvedValue({
      kind: 'files', files: [{ name: officeFile.title }],
    });
    let fail!: () => void;
    jest.mocked(openPicoSandboxDocument).mockReturnValueOnce(new Promise((_, reject) => {
      fail = () => reject(new Error('503'));
    }));
    mockGetPicoArtifactContent.mockResolvedValue(new Blob(['<article>自动</article>'], { type: 'text/html' }));
    const { rerender } = render(previewPanel('a', [], [browserEvent]));
    fireEvent.click(await screen.findByTestId('sandbox-file-' + officeFile.title));
    const later = [browserEvent, { ...openDoc, seq: 2 }];
    rerender(previewPanel('a', [], later));
    await act(async () => fail());
    expect(mockGetPicoArtifactContent).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('打开文档失败');
    rerender(previewPanel('a', [], [...later, { ...openDoc, seq: 3 }]));
    expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', officeFile.title);
  });

  it('ignores out-of-order Office polls but allows a later open in the same run', async () => {
    const newer = { id: 'sheet', title: '课表.xlsx', kind: 'xlsx' };
    const files = [officeFile, newer];
    const second = {
      ...openDoc, id: 'second', seq: 2,
      payload: {
        tool: 'sandbox_document_open',
        result: { artifact_id: newer.id, filename: newer.title, view: 'content-box' },
      },
    };
    mockGetPicoArtifactContent.mockResolvedValue(new Blob(['<article>内容</article>'], { type: 'text/html' }));
    const { rerender } = render(previewPanel('a', files, [openDoc, second]));
    expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', newer.title);
    rerender(previewPanel('a', files, [openDoc]));
    expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('artifact-office-iframe')).toHaveAttribute('title', newer.title);
    rerender(previewPanel('a', files, [{ ...openDoc, id: 'third', seq: 3 }]));
    expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', officeFile.title);
  });

  it('does not replay the previous conversation’s Office event or display its late response', async () => {
    const task = { id: 'task-1', title: '教案', conversation_id: 'a' };
    jest.mocked(api.listPicoTasks).mockImplementation(async (id) => ({
      tasks: id === 'a' ? [task] : [],
    }));
    jest.mocked(api.getPicoTask).mockResolvedValue({ task, artifacts: [officeFile] });
    jest.mocked(api.listPicoConversationArtifacts).mockResolvedValue({ artifacts: [officeFile] });
    jest.mocked(api.listPicoTaskRuns).mockResolvedValue({ runs: [run()] });
    jest.mocked(api.listPicoRunEvents).mockResolvedValue({ events: [openDoc] });
    let finish!: (blob: Blob) => void;
    mockGetPicoArtifactContent.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    function Chat({ id }: { id: string }) {
      const ledger = usePicoTaskLedger(id, true);
      return (
        <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <ResultPanel conversationId={id} messages={[{ messageId: id, conversationId: id,
            parentMessageId: null, text: "准备文件", isCreatedByUser: true }]} picoArtifacts={ledger.artifacts}
            run={ledger.run} runEvents={ledger.events} />
        </MemoryRouter>
      );
    }
    const { rerender } = render(<Chat id="a" />);
    await waitFor(() => expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1));
    rerender(<Chat id="b" />);
    await act(async () => finish(Object.assign(new Blob(), { text: async () => '<article>A</article>' })));
    expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('artifact-pane-preview')).not.toBeInTheDocument();
    expect(screen.getByTestId('sandbox-empty')).toBeInTheDocument();
  });

  it.each([
    ['switch', 'success'],
    ['switch', 'failure'],
    ['click', 'success'],
    ['click', 'failure'],
  ])('ignores a late sandbox document after a %s (%s)', async (action, outcome) => {
    jest.mocked(getPicoSandboxSession).mockResolvedValue({
      kind: 'files', files: [{ name: officeFile.title }],
    });
    let finish!: () => void;
    jest.mocked(openPicoSandboxDocument).mockReturnValueOnce(new Promise((resolve, reject) => {
      finish = () => outcome === 'success'
        ? resolve({ artifact_id: officeFile.id, filename: officeFile.title })
        : reject(new Error('503'));
    }));
    const { rerender } = render(previewPanel('a', [note], [browserEvent]));
    fireEvent.click(await screen.findByTestId('sandbox-file-' + officeFile.title));
    expect(openPicoSandboxDocument).toHaveBeenCalledWith({ filename: officeFile.title });
    if (action === 'switch') {
      rerender(previewPanel('b', [], []));
    } else {
      act(() => stashPendingPreviewId(note.id));
      await screen.findByTestId('artifact-inline-preview');
    }
    await act(async () => finish());
    expect(mockGetPicoArtifactContent).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    if (action === 'click') {
      expect(screen.getByTestId('artifact-inline-preview')).toHaveTextContent(note.inline);
    } else {
      expect(screen.getByTestId('sandbox-empty')).toBeInTheDocument();
    }
  });

  it('discards pending file responses when the same turn starts another run', async () => {
    let finish!: (blob: Blob) => void;
    mockGetPicoArtifactContent.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    const panel = (id: string) => (
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel conversationId="a" picoArtifacts={[note]} run={{ ...run(), id }}
          runEvents={id === 'run-1' ? [openDoc] : []} />
      </MemoryRouter>
    );
    const { rerender } = render(panel('run-1'));
    rerender(panel('run-2'));
    await act(async () => finish(Object.assign(new Blob(), { text: async () => '<article>A</article>' })));
    expect(screen.queryByTestId('artifact-pane-preview')).not.toBeInTheDocument();
  });

  it.each(['close', 'failure', 'repeat'])(
    'allows new Office events after an explicit preview ends (%s)',
    async (mode) => {
      const failed = mode === 'failure';
      const files = [failed ? { ...note, inline: null } : note, officeFile];
      if (failed) {
        mockGetPicoArtifactContent.mockRejectedValueOnce(new Error('pico 404: gone'));
      }
      mockGetPicoArtifactContent.mockResolvedValue(
        new Blob(['<article>自动打开</article>'], { type: 'text/html' }),
      );
      stashPendingPreviewId(note.id);
      const prior = mode === 'repeat' ? [openDoc] : [];
      const { rerender } = render(previewPanel('a', files, prior));
      if (failed) {
        await screen.findByRole('alert');
      } else {
        await screen.findByTestId('artifact-inline-preview');
        fireEvent.click(screen.getByRole('button', { name: '关闭预览' }));
      }
      rerender(previewPanel('a', [...files], [...prior]));
      expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(failed ? 1 : 0);
      rerender(previewPanel('a', files, [...prior, { ...openDoc, id: 'again', seq: 2 }]));
      expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute('title', officeFile.title);
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    },
  );

  it('clears a displayed file on conversation switch', async () => {
    stashPendingPreviewId(note.id);
    const { rerender } = render(previewPanel('a', [note], []));
    expect(await screen.findByTestId('artifact-inline-preview')).toHaveTextContent(note.inline);
    rerender(previewPanel('b', [], []));
    expect(screen.queryByTestId('artifact-pane-preview')).not.toBeInTheDocument();
    expect(screen.getByTestId('sandbox-empty')).toBeInTheDocument();
  });

  it('clears file errors when switching conversations', async () => {
    mockGetPicoArtifactContent.mockRejectedValueOnce(new Error('pico 404: gone'));
    stashPendingPreviewId(note.id);
    const { rerender } = render(previewPanel('a', [{ ...note, inline: null }], []));
    expect(await screen.findByRole('alert')).toHaveTextContent('产物不存在或无权限');
    rerender(previewPanel('b', [], []));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps the explicit file when a browser event arrives later in the same run', async () => {
    stashPendingPreviewId(note.id);
    const { rerender } = render(previewPanel('a', [note], []));
    await screen.findByTestId('artifact-inline-preview');
    rerender(previewPanel('a', [note], [browserEvent]));
    expect(screen.getByTestId('artifact-inline-preview')).toHaveTextContent(note.inline);
    expect(screen.queryByTestId('sandbox-web-pane')).not.toBeInTheDocument();
  });

  it('returns to the existing browser session on closing a file preview', async () => {
    render(previewPanel('a', [note], [browserEvent]));
    await screen.findByTestId('sandbox-web-viewport');
    act(() => stashPendingPreviewId(note.id));
    await screen.findByTestId('artifact-inline-preview');
    fireEvent.click(screen.getByRole('button', { name: '关闭预览' }));
    expect(await screen.findByTestId('sandbox-web-viewport')).toHaveAttribute(
      'data-session-id',
      browserEvent.payload.session_id,
    );
    expect(mockOpenBrowser).not.toHaveBeenCalled();
  });

  it.each([
    [401, '登录已失效'],
    [403, '产物不存在或无权限'],
    [404, '产物不存在或无权限'],
    [502, '服务暂时出错'],
  ])('reports Office preview HTTP %i without suggesting download', async (status, message) => {
    mockGetPicoArtifactContent.mockRejectedValueOnce(new Error(`pico ${status}: request failed`));
    stashPendingPreviewId('doc');
    renderPanel([{ id: 'doc', title: '教案.docx', kind: 'docx' }]);
    expect(await screen.findByRole('alert')).toHaveTextContent(String(message));
    expect(screen.queryByTestId('artifact-office-download')).not.toBeInTheDocument();
  });

  it.each(['docx', 'pptx'])('does not suggest downloading an invalid %s package', async (ext) => {
    const detail = `产物不是合法的 .${ext} OOXML 包（禁止改后缀文本冒充）。请使用 sandbox_office_lib 重新生成。`;
    mockGetPicoArtifactContent.mockRejectedValueOnce(new Error('pico 415: ' + JSON.stringify({ detail })));
    stashPendingPreviewId('doc');
    renderPanel([{ id: 'doc', title: '教案.' + ext, kind: ext }]);
    expect(await screen.findByRole('alert')).toHaveTextContent('打开产物失败');
    expect(screen.queryByTestId('artifact-office-download')).not.toBeInTheDocument();
  });

  it('keeps download guidance for unsupported Office previews', async () => {
    const detail = '无法展开这份 Office 文件的内容框，请下载后用本地软件打开。';
    mockGetPicoArtifactContent.mockRejectedValueOnce(new Error('pico 415: ' + JSON.stringify({ detail })));
    stashPendingPreviewId('doc');
    renderPanel([{ id: 'doc', title: '教案.docx', kind: 'docx' }]);
    expect(await screen.findByTestId('artifact-office-download')).toHaveTextContent('请下载');
  });

  it('ignores a late blob from the previous click after the next preview is visible', async () => {
    let finish!: (blob: Blob) => void;
    mockGetPicoArtifactContent.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    renderPanel([
      { id: 'slow', title: '旧版.txt', kind: 'text' },
      { id: 'fast', title: '新版.txt', kind: 'text', inline: '新正文' },
    ]);
    act(() => stashPendingPreviewId('slow'));
    act(() => stashPendingPreviewId('fast'));
    expect(await screen.findByTestId('artifact-inline-preview')).toHaveTextContent('新正文');
    await act(async () => finish(new Blob(['旧正文'], { type: 'text/plain' })));
    expect(screen.getByTestId('artifact-inline-preview')).toHaveTextContent('新正文');
    expect(screen.getByTestId('artifact-pane-preview')).toHaveTextContent('新版.txt');
  });

  it('T8: opening a PDF attachment previews in-pane and never mistakes it for HTML', async () => {
    const user = userEvent.setup();
    const pdfBytes = new Uint8Array([37, 80, 68, 70]); // %PDF
    mockPicoAuthedGet.mockResolvedValue({
      ok: true,
      blob: async () => new Blob([pdfBytes], { type: 'application/octet-stream' }),
    } as Response);
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '帮我看看这份通知',
              isCreatedByUser: true,
              files: [
                {
                  file_id: 'fid-pdf-1',
                  filename: '培训通知.pdf',
                  filepath: '/uploads/user-1/fid-pdf-1__培训通知.pdf',
                  type: 'application/pdf',
                  size: 4,
                },
              ],
            },
          ]}
        />
      </MemoryRouter>,
    );
    await user.click(screen.getByTestId('artifact-open-button'));
    expect(await screen.findByTestId('artifact-pdf-embed')).toBeInTheDocument();
    expect(mockPicoAuthedGet).toHaveBeenCalledWith(
      expect.stringContaining('/api/files/download/user-1/fid-pdf-1'),
    );
    // The old bug: SPA fallback index.html was previewed as「HTML 安全预览」forever.
    expect(screen.queryByText(/安全预览：sandbox 禁用脚本与同源/)).not.toBeInTheDocument();
  });

  it('keeps an uploaded PDF chip when the ledger already has generated HTML', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          picoArtifacts={[{ id: 'art-html', title: '家长会通知.html', kind: 'html', inline: '<p>ok</p>' }]}
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '帮我看看这份通知',
              isCreatedByUser: true,
              files: [
                {
                  file_id: 'fid-pdf-1',
                  filename: '培训通知.pdf',
                  filepath: '/uploads/user-1/fid-pdf-1__培训通知.pdf',
                  type: 'application/pdf',
                  size: 4,
                },
              ],
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText('培训通知.pdf')).toBeInTheDocument();
    expect(screen.getByText('家长会通知.html')).toBeInTheDocument();
  });

  it('does not call a missing PDF「产物服务暂时不可用」', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开',
              isCreatedByUser: true,
              files: [{ file_id: 'orphan', filename: '通知.pdf', type: 'application/pdf' }],
            },
          ]}
        />
      </MemoryRouter>,
    );
    await user.click(screen.getByTestId('artifact-open-button'));
    expect(await screen.findByText(/还没有可打开的内容/)).toBeInTheDocument();
    expect(screen.queryByText(/产物服务暂时不可用/)).not.toBeInTheDocument();
  });

  it('T5: saying 打开 https://example.com opens 网页 via sandbox_browser_open', async () => {
    const originalId = 'sbox_expired_shortcut';
    mockOpenBrowser.mockResolvedValue({
      session_id: originalId,
      url: 'https://example.com/',
      title: 'Example Domain',
    });
    const panel = (
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'website-open-success',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开 https://example.com',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>
    );
    const { unmount } = render(panel);
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    await waitFor(() =>
      expect(mockOpenBrowser).toHaveBeenCalledWith('https://example.com/'),
    );
    expect(screen.queryByTitle('browser-preview')).not.toBeInTheDocument();

    unmount();
    const reopened = render(panel);
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    expect(mockOpenBrowser).toHaveBeenCalledTimes(1);

    reopened.unmount();
    const replacementId = 'sbox_bbbbbbbbbbbbbbbbbbbbbbbb';
    const replacement = { session_id: replacementId, url: 'https://example.com/' };
    const gone = new PicoHttpError('找不到该隔离会话', 0, 404);
    (getPicoSandboxSession as jest.Mock).mockImplementation((id) =>
      id === originalId ? Promise.reject(gone) : Promise.resolve({ ...replacement, alive: true }),
    );
    (getPicoSandboxScreenshot as jest.Mock).mockImplementation((id) =>
      id === originalId ? Promise.reject(gone) : Promise.resolve(new Blob()),
    );
    mockOpenBrowser.mockResolvedValue(replacement);
    const expired = render(panel);
    await userEvent.click(await screen.findByTestId('sandbox-reopen'));
    expect(await screen.findByTestId('sandbox-web-viewport')).toBeInTheDocument();
    expect(mockOpenBrowser).toHaveBeenCalledTimes(2);

    expired.unmount();
    render(panel);
    expect(await screen.findByTestId('sandbox-web-viewport')).toBeInTheDocument();
    expect(mockOpenBrowser).toHaveBeenCalledTimes(2);
  });

  it('shows the sandbox quota message returned by the API', async () => {
    const message = '沙箱已满（最多 10 路），请关掉一路再开。';
    mockOpenBrowser.mockRejectedValueOnce(new PicoHttpError(message));
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'website-open-quota',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开 https://example.com',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('artifact-action-error')).toHaveTextContent(message);
  });

  it('keeps a failed website open to one attempt per user message across streaming and remounts', async () => {
    const dnsError = '页面打开失败（ERR_NAME_NOT_RESOLVED，无法解析域名）：地址 https://example.invalid/';
    mockOpenBrowser.mockRejectedValue(new PicoHttpError(dnsError));
    const panel = (messageId: string, assistantText: string, clientTimestamp?: string) => (
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          messages={[
            {
              messageId,
              conversationId: 'c1',
              parentMessageId: null,
              clientTimestamp,
              isCreatedByUser: true,
              text: '打开 https://example.invalid',
            },
            {
              messageId: `reply-${messageId}`,
              conversationId: 'c1',
              parentMessageId: messageId,
              isCreatedByUser: false,
              text: assistantText,
            },
          ]}
        />
      </MemoryRouter>
    );
    const messageId = 'website-open-failure';
    const timestamp = '2026-11-25T16:56:00';
    const { rerender, unmount } = render(panel('website-open-optimistic', '', timestamp));
    const error = await screen.findByTestId('artifact-action-error');
    expect(error).toHaveTextContent(dnsError);
    expect(error).not.toHaveTextContent('请稍后重试');

    rerender(panel(messageId, '正在', timestamp));
    rerender(panel(messageId, '正在查看', timestamp));
    rerender(panel(messageId, '正在查看网页'));
    expect(mockOpenBrowser).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('artifact-action-error')).toBe(error);

    unmount();
    const reopened = render(panel(messageId, '正在查看网页'));
    await screen.findByTestId('artifact-action-error');
    reopened.rerender(panel(messageId, '网页查看中'));
    expect(mockOpenBrowser).toHaveBeenCalledTimes(1);

    mockOpenBrowser.mockRejectedValueOnce(new PicoHttpError(GENERIC_RETRY));
    reopened.rerender(panel('website-open-failure-next-turn', ''));
    expect(mockOpenBrowser).toHaveBeenCalledTimes(2);
    expect(await screen.findByTestId('artifact-action-error')).toHaveTextContent(
      '打开网页失败，请稍后重试',
    );
  });

  it.each([
    ['server DNS error', '无法解析该公开页的域名', '请稍后重试'],
    ['browser fetch rejection', '打开网页失败，请稍后重试', 'Failed to fetch'],
  ])('shows the expected website error for a %s', async (failure, expected, hidden) => {
    const api = jest.requireActual<typeof import('~/data-provider/pico/api')>(
      '~/data-provider/pico/api',
    );
    mockOpenBrowser.mockImplementationOnce(api.openPicoSandboxBrowser);
    const originalFetch = global.fetch;
    const fetchMock = jest.fn();
    global.fetch = fetchMock;
    if (failure === 'server DNS error') {
      fetchMock.mockResolvedValueOnce({
        ok: false,
        text: async () => JSON.stringify({
          detail: {
            code: 'sandbox.fetch_failed',
            message: '页面打开失败（ERR_NAME_NOT_RESOLVED，无法解析该公开页的域名）',
          },
        }),
      });
    } else {
      fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    }
    try {
      render(
        <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <ResultPanel
            messages={[
              {
                messageId: `website-open-${failure}`,
                conversationId: 'c1',
                parentMessageId: null,
                text: '打开 https://example.invalid',
                isCreatedByUser: true,
              },
            ]}
          />
        </MemoryRouter>,
      );
      const error = await screen.findByTestId('artifact-action-error');
      expect(error).toHaveTextContent(expected);
      expect(error).not.toHaveTextContent(hidden);
    } finally {
      global.fetch = originalFetch;
    }
  });

  it('S1b: 打开浏览器 resolves a default page and opens Chromium', async () => {
    mockOpenBrowser.mockResolvedValue({
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://example.com/',
      title: 'Example Domain',
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开浏览器',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    await waitFor(() => expect(mockOpenBrowser).toHaveBeenCalledWith('https://example.com/'));
  });

  it('S1c: persisted example.com session still navigates to 腾讯官网', async () => {
    mockOpenBrowser.mockResolvedValue({
      session_id: 'sbox_cccccccccccccccccccccccc',
      url: 'https://www.qq.com/',
      title: '腾讯网',
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'sbox-old',
              run_id: 'run-1',
              seq: 1,
              type: 'sandbox.session',
              payload: {
                session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
                url: 'https://example.com/',
                title: 'Example Domain',
              },
            },
          ]}
          messages={[
            {
              messageId: 'website-open-named-alias',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开腾讯官网',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    await waitFor(() => expect(mockOpenBrowser).toHaveBeenCalledWith('https://www.qq.com/'));
  });

  it('S1b: 打开腾讯官网 resolves qq.com, not silence', async () => {
    mockOpenBrowser.mockResolvedValue({
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://www.qq.com/',
      title: '腾讯网',
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开腾讯官网',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    await waitFor(() => expect(mockOpenBrowser).toHaveBeenCalledWith('https://www.qq.com/'));
  });

  it('S2: 打开一份 Word does not invent a classroom file or a webpage', async () => {
    const mockOpenDoc = openPicoSandboxDocument as jest.MockedFunction<
      typeof openPicoSandboxDocument
    >;
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开一份 Word',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    await waitFor(() => expect(mockOpenDoc).not.toHaveBeenCalled());
    expect(screen.queryByTestId('artifact-action-error')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-pane')).not.toBeInTheDocument();
    expect(mockOpenBrowser).not.toHaveBeenCalled();
  });

  it('opens the generated Word in the content box after 打开一个测试word', async () => {
    const htmlBlob = new Blob(
      [
        '<!doctype html><html><body><article class="page"><h1>测试</h1><p>正文</p></article></body></html>',
      ],
      { type: 'text/html' },
    );
    mockGetPicoArtifactContent.mockResolvedValueOnce(htmlBlob);
    const userTurn = {
      messageId: 'u1',
      conversationId: 'c1',
      parentMessageId: null,
      text: '打开一个测试word',
      isCreatedByUser: true,
    };
    const { rerender } = render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={{ ...run(), status: 'running' }}
          runStatusLabel="仍在处理…"
          messages={[userTurn]}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId('artifact-action-error')).not.toBeInTheDocument();
    rerender(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          picoArtifacts={[{ id: 'art-docx', title: '测试Word文档.docx', kind: 'docx' }]}
          run={run()}
          runStatusLabel="已完成"
          messages={[
            userTurn,
            {
              messageId: 'a1',
              conversationId: 'c1',
              parentMessageId: 'u1',
              text: '测试 Word 文档已生成：测试Word文档.docx',
              isCreatedByUser: false,
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('artifact-office-iframe')).toBeInTheDocument();
    expect(screen.queryByText(/没有可打开的文件/)).not.toBeInTheDocument();
    expect(screen.queryByText(/无法在结果区展开内容框/)).not.toBeInTheDocument();
    expect(mockGetPicoArtifactContent).toHaveBeenCalledTimes(1);
    expect(mockGetPicoArtifactContent).toHaveBeenCalledWith('art-docx', false, {
      preview: true,
    });
  });

  it('clears leftover 没有可打开的文件 after a later turn that is not an open intent', async () => {
    const htmlFile = {
      id: 'art-html',
      title: 'page.html',
      kind: 'html',
      inline: '<p>x</p>',
    };
    const { rerender } = render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          picoArtifacts={[htmlFile]}
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开 报告.docx',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('artifact-action-error')).toHaveTextContent(
      '没有可打开的文件',
    );
    rerender(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          picoArtifacts={[htmlFile]}
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开 报告.docx',
              isCreatedByUser: true,
            },
            {
              messageId: 'a1',
              conversationId: 'c1',
              parentMessageId: 'u1',
              text: '请先生成或上传',
              isCreatedByUser: false,
            },
            {
              messageId: 'u2',
              conversationId: 'c1',
              parentMessageId: 'a1',
              text: '生成一份两页幻灯片，封面标题写 Live Observe',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.queryByTestId('artifact-action-error')).not.toBeInTheDocument();
    });
  });

  it('shows one chip when the same filename was written many times', () => {
    renderPanel(
      Array.from({ length: 8 }, (_, index) => ({
        id: `art-${index}`,
        title: 'Live Observe.pptx',
        kind: 'pptx',
      })),
    );
    expect(screen.getAllByTestId('human-delivery-chip')).toHaveLength(1);
    expect(screen.getByText('可下载文件（1）')).toBeInTheDocument();
  });

  it('S3: 你好 does not open a sandbox session', async () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '你好',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    await waitFor(() => expect(mockOpenBrowser).not.toHaveBeenCalled());
    expect(screen.queryByTestId('sandbox-web-pane')).not.toBeInTheDocument();
  });

  it('T6: 来源 is not a right-rail strip even when search ran', async () => {
    mockOpenBrowser.mockResolvedValue({
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://example.com/',
      title: 'Example Domain',
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'search-1',
              run_id: 'run-1',
              seq: 1,
              type: 'search.sources',
              payload: {
                tool: 'web_search',
                honest_miss: false,
                sources: [{ title: 'Gov', url: 'https://www.gov.cn/a' }],
              },
            },
            {
              id: 'sbox-1',
              run_id: 'run-1',
              seq: 2,
              type: 'sandbox.session',
              payload: {
                session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
                url: 'https://example.com/',
                title: 'Example Domain',
              },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    expect(screen.queryByTestId('pico-search-sources')).not.toBeInTheDocument();
    expect(screen.queryByText('来源')).not.toBeInTheDocument();
  });

  it('R1a: desktop result pane defaults to ≥480 and exposes a drag resizer', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel run={run()} runStatusLabel="已完成" />
      </MemoryRouter>,
    );
    const panel = screen.getByTestId('result-panel');
    expect(Number(panel.getAttribute('data-pane-width'))).toBeGreaterThanOrEqual(480);
    expect(panel.style.getPropertyValue('--pico-result-w')).toBe('480px');
    expect(screen.getByTestId('result-panel-resizer')).toBeInTheDocument();
  });

  it('R1c: fullscreen expands the pane, not just the chrome label', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel run={run()} runStatusLabel="已完成" />
      </MemoryRouter>,
    );
    const panel = screen.getByTestId('result-panel');
    expect(panel).toHaveAttribute('data-expanded', 'false');
    // #1226: 放大 sits on the header, not inside the ⋯ menu.
    await user.click(screen.getByTestId('result-panel-fullscreen'));
    expect(panel).toHaveAttribute('data-expanded', 'true');
    expect(panel.className).toMatch(/pico-result-panel--expanded/);
    expect(screen.queryByTestId('result-panel-resizer')).not.toBeInTheDocument();
    await user.keyboard('{Escape}');
    expect(panel).toHaveAttribute('data-expanded', 'false');
  });

  it('#1226: the chat dock shows only while the pane is full screen', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          expandedDock={<div data-testid="dock-stub" />}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId('dock-stub')).not.toBeInTheDocument();
    await user.click(screen.getByTestId('result-panel-fullscreen'));
    expect(screen.getByTestId('dock-stub')).toBeInTheDocument();
    await user.click(screen.getByTestId('result-panel-fullscreen'));
    expect(screen.queryByTestId('dock-stub')).not.toBeInTheDocument();
  });

  it('R1b: html preview zoom buttons change the visible ratio', async () => {
    const user = userEvent.setup();
    renderPanel([
      {
        id: 'art-html-zoom',
        title: 'page.html',
        kind: 'html',
        inline: '<html><body><h1>Hello pane</h1></body></html>',
      },
    ]);
    await user.click(screen.getByRole('button', { name: '打开' }));
    expect(await screen.findByTestId('artifact-html-stage')).toHaveAttribute('data-zoom', '100%');
    await user.click(screen.getByTestId('result-panel-chrome-menu'));
    expect(screen.getByTestId('pane-zoom-label')).toHaveTextContent('100%');
    await user.click(screen.getByTestId('pane-zoom-in'));
    expect(screen.getByTestId('pane-zoom-label')).toHaveTextContent('125%');
    expect(screen.getByTestId('artifact-html-stage')).toHaveAttribute('data-zoom', '125%');
    await user.click(screen.getByTestId('pane-zoom-out'));
    expect(screen.getByTestId('pane-zoom-label')).toHaveTextContent('100%');
  });

  it('R1b: webpage screenshot zoom is the same control, not a 390 cap', async () => {
    const user = userEvent.setup();
    mockOpenBrowser.mockResolvedValue({
      sessionId: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://example.com/',
      title: 'Example Domain',
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          messages={[
            {
              messageId: 'u1',
              conversationId: 'c1',
              parentMessageId: null,
              text: '打开 https://example.com',
              isCreatedByUser: true,
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    await user.click(screen.getByTestId('sandbox-screen-menu'));
    await user.click(screen.getByTestId('pane-zoom-in'));
    expect(screen.getByTestId('pane-zoom-label')).toHaveTextContent('125%');
    expect(screen.getByTestId('sandbox-web-stage')).toHaveAttribute('data-zoom', '125%');
    expect(screen.getByTestId('sandbox-web-viewport').getAttribute('class') || '').not.toMatch(
      /max-w-\[390px\]/,
    );
  });

  it('F3: empty sandbox copy is honest and does not hang a fake webpage', async () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel run={run()} runStatusLabel="已完成" />
      </MemoryRouter>,
    );
    expect(screen.getByTestId('sandbox-empty')).toHaveTextContent('沙箱还没有打开窗口');
    expect(streamPicoSandbox).not.toHaveBeenCalled();
    expect(screen.queryByText('还没有隔离网页')).not.toBeInTheDocument();
    expect(screen.queryByTestId('main-delivery-strip')).not.toBeInTheDocument();
    expect(screen.queryByTestId('result-view-menu')).not.toBeInTheDocument();
  });

  it('T7: result chrome has no 概览/文件/沙箱 tab stack and no iframe 浏览器', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel run={run()} runStatusLabel="已完成" />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId('result-view-menu')).not.toBeInTheDocument();
    expect(screen.queryByTestId('result-view-options')).not.toBeInTheDocument();
    expect(screen.queryByTestId('result-view-browser')).not.toBeInTheDocument();
    expect(screen.queryByText('工作空间文件')).not.toBeInTheDocument();
    expect(screen.getByTestId('sandbox-empty')).toBeInTheDocument();
  });
});

describe('ResultPanel sandbox web pane', () => {
  beforeEach(() => {
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: jest.fn(() => 'blob:sandbox-shot'),
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      value: jest.fn(),
    });
  });

  describe('same-chat sandbox selection', () => {
    const oldId = 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa';
    const newId = 'sbox_bbbbbbbbbbbbbbbbbbbbbbbb';
    const oldDesk = { session_id: oldId, url: 'https://example.com/' };
    const newDesk = { session_id: newId, url: 'https://example.org/' };
    const shortcut: TMessage = {
      messageId: 'session-switch-shortcut',
      conversationId: 'session-switch-chat',
      parentMessageId: null,
      text: `打开 ${oldDesk.url}`,
      isCreatedByUser: true,
    };
    const template: TMessage = {
      ...shortcut,
      messageId: 'session-switch-template',
      text: `打开 ${newDesk.url}\n如果还没登录，就停在登录页。`,
    };
    const ledger = (desk: typeof oldDesk): PicoRunEvent[] => [
      { id: desk.session_id, run_id: 'run-1', seq: 1, type: 'sandbox.session', payload: desk },
    ];
    const panel = (
      messages: TMessage[],
      runEvents: PicoRunEvent[] = [],
      routeId = shortcut.conversationId,
      currentRun?: PicoRun,
    ) => (
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          conversationId={routeId}
          messages={messages}
          runEvents={runEvents}
          run={currentRun}
        />
      </MemoryRouter>
    );
    const streamIds = () => jest.mocked(streamPicoSandbox).mock.calls.map(([id]) => id);

    beforeEach(() => {
      jest.mocked(openPicoSandboxBrowser).mockReset().mockResolvedValue(oldDesk);
      jest.mocked(destroyPicoSandboxSession).mockReset().mockResolvedValue({ destroyed: true });
      jest
        .mocked(getPicoSandboxSession)
        .mockImplementation(async (id) => ({ alive: true, ...(id === oldId ? oldDesk : newDesk) }));
      jest.mocked(getPicoSandboxScreenshot).mockResolvedValue(new Blob());
    });

    it('keeps the closed page across a turn with no page and switches to a new session', async () => {
      const expired = { ...oldDesk, session_id: 'sbox_expired_previous_turn' };
      const { rerender } = render(panel([]));
      expect(screen.getByTestId('sandbox-empty')).toBeVisible();
      jest
        .mocked(getPicoSandboxSession)
        .mockRejectedValueOnce(new PicoHttpError('找不到该隔离会话', 0, 404));
      rerender(panel([], ledger(expired)));
      expect(await screen.findByText('沙箱已关闭')).toBeVisible();
      rerender(panel([]));
      expect(screen.getByText('沙箱已关闭')).toBeVisible();
      rerender(panel([], ledger(newDesk)));
      const viewport = await screen.findByTestId('sandbox-web-viewport');
      expect(viewport).toHaveAttribute('data-session-id', newId);
      expect(streamIds()).toEqual([newId]);
    });

    it('shows a pending shortcut when an expired previous run arrives before it finishes', async () => {
      const nextRun = { ...run(), id: 'run-2' };
      const next = { ...shortcut, messageId: 'pending-shortcut', text: '打开 https://example.com/next' };
      const pending = Promise.withResolvers<typeof oldDesk>();
      jest.mocked(openPicoSandboxBrowser).mockReturnValueOnce(pending.promise);
      const expired = { ...oldDesk, session_id: 'sbox_previous_late' };
      jest.mocked(getPicoSandboxSession).mockRejectedValueOnce(
        new PicoHttpError('找不到该隔离会话', 0, 404),
      );
      const { rerender } = render(panel([next], [], next.conversationId, nextRun));
      expect(openPicoSandboxBrowser).toHaveBeenCalledWith('https://example.com/next');
      rerender(panel([next], ledger(expired), next.conversationId, nextRun));
      expect(await screen.findByText('沙箱已关闭')).toBeVisible();
      await act(async () => pending.resolve({ session_id: newId, url: 'https://example.com/next' }));
      rerender(panel([next], [], next.conversationId, nextRun));
      expect(screen.getByTestId('sandbox-web-viewport')).toHaveAttribute('data-session-id', newId);
      expect(openPicoSandboxBrowser).toHaveBeenCalledTimes(1);
    });

    it.each(['shortcut', 'ledger'])(
      'switches from a closed %s desk to a new ledger desk',
      async (source) => {
        const user = userEvent.setup();
        const messages = source === 'shortcut' ? [shortcut] : [];
        const { rerender } = render(panel(messages, source === 'ledger' ? ledger(oldDesk) : []));
        expect(await screen.findByTestId('sandbox-web-viewport')).toBeVisible();
        expect(streamIds()).toEqual([oldId]);

        await user.click(screen.getByTestId('sandbox-screen-menu'));
        await user.click(screen.getByRole('button', { name: '关闭窗口（文件保留）' }));
        expect(await screen.findByText('沙箱已关闭')).toBeVisible();
        expect(destroyPicoSandboxSession).toHaveBeenCalledWith(oldId);

        const nextMessages = [...messages, template];
        rerender(panel(nextMessages));
        rerender(panel(nextMessages, ledger(newDesk)));
        expect(await screen.findByTestId('sandbox-web-viewport')).toBeVisible();
        expect(streamIds()).toEqual([oldId, newId]);
        expect(screen.getByTestId('sandbox-web-pane')).not.toHaveAttribute('data-live', 'dead');
      },
    );

    it.each(['saved chat', 'draft promoted to saved chat'])(
      'keeps the shortcut desk when the same AI ID returns in a %s',
      async (start) => {
        const routeId = start === 'saved chat' ? shortcut.conversationId : 'new';
        const { rerender } = render(panel([template], ledger(newDesk), routeId));
        expect(await screen.findByTestId('sandbox-web-viewport')).toBeVisible();
        rerender(panel([template], ledger(newDesk)));

        const laterShortcut = { ...shortcut, messageId: 'session-switch-later-shortcut' };
        const messages = [template, laterShortcut];
        rerender(panel(messages, ledger(newDesk)));
        await waitFor(() => expect(streamIds()).toEqual([newId, oldId]));
        expect(await screen.findByTestId('sandbox-web-viewport')).toBeVisible();

        rerender(panel(messages, ledger(newDesk)));
        expect(streamIds()).toEqual([newId, oldId]);
        expect(screen.getByTestId('sandbox-web-viewport')).toBeVisible();

        rerender(panel(messages));
        expect(streamIds()).toEqual([newId, oldId]);
        rerender(panel(messages, ledger(newDesk)));
        expect(streamIds()).toEqual([newId, oldId]);
        const viewport = screen.getByTestId('sandbox-web-viewport');
        expect(viewport).toBeVisible();
        expect(viewport).toHaveAttribute('data-session-id', oldId);
      },
    );

    it('clears both desks after navigating to a different conversation', async () => {
      const { rerender } = render(panel([template], ledger(newDesk)));
      expect(await screen.findByTestId('sandbox-web-viewport')).toBeVisible();
      const laterShortcut = { ...shortcut, messageId: 'session-switch-before-nav' };
      rerender(panel([template, laterShortcut], ledger(newDesk)));
      await waitFor(() => expect(streamIds()).toEqual([newId, oldId]));

      rerender(panel([], [], 'another-conversation'));
      expect(screen.getByTestId('sandbox-empty')).toBeVisible();
      expect(streamIds()).toEqual([newId, oldId]);
    });
  });

  it('auto-opens 网页 when a sandbox session is on the ledger', async () => {
    const png = new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' });
    (getPicoSandboxScreenshot as jest.Mock).mockResolvedValue(png);
    (getPicoSandboxSession as jest.Mock).mockResolvedValue({
      alive: true,
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://example.com/',
      title: 'Example Domain',
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'sbox-1',
              run_id: 'run-1',
              seq: 1,
              type: 'sandbox.session',
              payload: {
                session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
                url: 'https://example.com/',
                title: 'Example Domain',
                human_copy: '这是你的隔离浏览器，可以直接在画面里操作',
              },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('sandbox-web-pane')).toBeInTheDocument();
    expect(await screen.findByTestId('sandbox-web-viewport')).toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-login-form')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-password')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-open-files')).not.toBeInTheDocument();
    expect(screen.queryByText('打开我的文件')).not.toBeInTheDocument();
    expect(screen.queryByText('来源')).not.toBeInTheDocument();
  });

  it('U3: a dead session is honest copy + reopen, not spinner + login', async () => {
    const gone = new PicoHttpError('找不到该隔离会话', 0, 404);
    jest.mocked(getPicoSandboxScreenshot).mockRejectedValue(gone);
    jest.mocked(getPicoSandboxSession).mockRejectedValue(gone);
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'sbox-1',
              run_id: 'run-1',
              seq: 1,
              type: 'sandbox.session',
              payload: {
                session_id: 'sbox_expired_ledger',
                url: 'https://example.com/',
                title: 'Example Domain',
                human_copy: '这是你的隔离浏览器，可以直接在画面里操作',
              },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(await screen.findByTestId('sandbox-dead')).toBeInTheDocument();
    expect(screen.getByTestId('sandbox-dead-copy')).toHaveTextContent('沙箱已关闭');
    expect(screen.getByTestId('sandbox-reopen')).toBeEnabled();
    expect(screen.queryByTestId('sandbox-login-form')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-password')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-text')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-viewport')).not.toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.queryByText('打开我的文件')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-screen-menu')).not.toBeInTheDocument();
    // Nothing to zoom: the ⋯ menu is not even shown (#1226).
    expect(screen.queryByTestId('result-panel-chrome-menu')).not.toBeInTheDocument();
    expect(screen.queryByTestId('pane-zoom-in')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-zoom-menu')).not.toBeInTheDocument();
  });

  it('#1265: types straight into the page — keys, 中文 IME, paste — in order, no side form', async () => {
    (getPicoSandboxScreenshot as jest.Mock).mockResolvedValue(
      new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }),
    );
    (postPicoSandboxInput as jest.Mock).mockResolvedValue({});
    (getPicoSandboxSession as jest.Mock).mockResolvedValue({
      alive: true,
      session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
      url: 'https://httpbin.org/forms/post',
      title: 'Forms',
      has_text_input: true,
      has_password_input: true,
    });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={[
            {
              id: 'sbox-1',
              run_id: 'run-1',
              seq: 1,
              type: 'sandbox.session',
              payload: {
                session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa',
                url: 'https://httpbin.org/forms/post',
                title: 'Forms',
              },
            },
          ]}
        />
      </MemoryRouter>,
    );
    const typer = await screen.findByTestId('sandbox-web-type');
    expect(screen.getByTestId('sandbox-web-viewport')).toHaveClass('cursor-default');
    expect(screen.queryByTestId('sandbox-login-form')).not.toBeInTheDocument();
    expect(screen.queryByTestId('sandbox-web-password')).not.toBeInTheDocument();
    (postPicoSandboxInput as jest.Mock).mockClear();
    // A printable key reaches the box once (keydown + the IME's own insert used to send it twice).
    fireEvent.keyDown(typer, { key: 'a' });
    fireEvent.change(typer, { target: { value: 'a' } });
    fireEvent.keyDown(typer, { key: '1' });
    fireEvent.change(typer, { target: { value: '1' } });
    fireEvent.keyDown(typer, { key: 'Tab' });
    fireEvent.compositionStart(typer);
    fireEvent.keyDown(typer, { key: 'Process' });
    (typer as HTMLTextAreaElement).value = '你好';
    fireEvent.compositionEnd(typer, { data: '你好' });
    fireEvent.paste(typer, { clipboardData: { getData: () => 'p@ss' } });
    fireEvent.change(typer, { target: { value: '!' } });
    fireEvent.keyDown(typer, { key: 'a', ctrlKey: true });
    fireEvent.keyDown(typer, { key: 'Enter' });
    await waitFor(() => expect(postPicoSandboxInput).toHaveBeenCalledTimes(5));
    const sent = (postPicoSandboxInput as jest.Mock).mock.calls.map((c) => c[1]);
    expect(sent).toEqual([
      { text: 'a1' },
      { key: 'Tab' },
      { text: '你好p@ss!' },
      { key: 'Control+a' },
      { key: 'Enter' },
    ]);
  });

  it('#1238: 让 AI 接着做 only on the page the latest turn worked, and not while it runs', async () => {
    const events = [
      {
        id: 'sbox-1',
        run_id: 'run-1',
        seq: 1,
        type: 'sandbox.session',
        payload: { session_id: 'sbox_aaaaaaaaaaaaaaaaaaaaaaaa', url: 'https://example.com/' },
      },
    ];
    const panel = (aiBusy: boolean, runEvents: typeof events) => (
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={run()}
          runStatusLabel="已完成"
          runEvents={runEvents}
          aiBusy={aiBusy}
          handBack={<div data-testid="hand-back-node" />}
        />
      </MemoryRouter>
    );
    const { rerender } = render(panel(false, events));
    expect(await screen.findByTestId('hand-back-node')).toBeInTheDocument();
    rerender(panel(true, events));
    expect(screen.queryByTestId('hand-back-node')).not.toBeInTheDocument();
    rerender(panel(false, []));
    expect(screen.queryByTestId('hand-back-node')).not.toBeInTheDocument();
  });
});

describe('ResultPanel parked ask_user', () => {
  it('does not show 执行中 file spinner while the run is waiting for a pick', () => {
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={{ id: 'run-1', task_id: 'task-1', status: 'running' }}
          runStatusLabel="在等你选"
          runEvents={[
            {
              id: 'wait',
              run_id: 'run-1',
              seq: 1,
              type: 'ui.prompt.begin',
              payload: { text: '在线数据提交到哪里?', options: ['HTTPS', '暂无'] },
            },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByText('执行中，云端继续准备产物')).not.toBeInTheDocument();
    expect(screen.getByText('点主栏选项继续。这时不是在准备文件。')).toBeInTheDocument();
  });

  it('sorts and filters downloadable files with clear preserving sort (#1497)', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          run={{ id: 'run-files', task_id: 'task-1', status: 'succeeded' }}
          runStatusLabel="已完成"
          picoArtifacts={[
            { id: 'f1', title: '汇总.html', kind: 'html', byte_size: 400 },
            { id: 'f2', title: 'A报告.pdf', kind: 'pdf' },
            { id: 'f3', title: '教案.docx', kind: 'docx', byte_size: 120 },
          ]}
        />
      </MemoryRouter>,
    );
    const chipNames = () =>
      screen.getAllByTestId('human-delivery-chip').map((el) => el.querySelector('p')?.textContent);
    const filesBox = screen.getByTestId('human-delivery-chips');
    const sizeSort = filesBox.querySelector('button[aria-label^="大小排序"]') as HTMLButtonElement;
    expect(sizeSort).not.toBeNull();

    await user.click(sizeSort);
    expect(chipNames()).toEqual(['教案.docx', '汇总.html', 'A报告.pdf']);
    await user.click(sizeSort);
    expect(chipNames()).toEqual(['汇总.html', '教案.docx', 'A报告.pdf']);

    const searchInput = filesBox.querySelector('input[aria-label="筛选搜索"]') as HTMLInputElement;
    fireEvent.change(searchInput, { target: { value: '完全不匹配' } });
    expect(screen.getByRole('status')).toHaveTextContent('暂无符合筛选的记录');
    expect(screen.getByText('可下载文件（3）')).toBeInTheDocument();
    await user.click(screen.getAllByRole('button', { name: '清除筛选' }).at(-1)!);
    expect(chipNames()).toEqual(['汇总.html', '教案.docx', 'A报告.pdf']);
  });

  it('sorts uploaded attachments by byteSize and maps internal/MIME kinds to Chinese labels (#1497)', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <ResultPanel
          messages={[
            {
              messageId: 'm-up',
              isCreatedByUser: true,
              files: [
                { file_id: 'u1', filename: '打包资料.zip', type: 'application/zip', bytes: 500 },
                { file_id: 'u2', filename: '大纲', type: 'doc', bytes: 100 },
              ],
            } as unknown as TMessage,
          ]}
        />
      </MemoryRouter>,
    );
    const filesBox = screen.getByTestId('human-delivery-chips');
    const chipNames = () =>
      screen.getAllByTestId('human-delivery-chip').map((el) => el.querySelector('p')?.textContent);
    const sizeSort = filesBox.querySelector('button[aria-label^="大小排序"]') as HTMLButtonElement;
    await user.click(sizeSort);
    expect(chipNames()).toEqual(['大纲', '打包资料.zip']);
    await user.click(sizeSort);
    expect(chipNames()).toEqual(['打包资料.zip', '大纲']);

    await user.click(filesBox.querySelector('button[aria-haspopup="dialog"]') as HTMLButtonElement);
    expect(screen.getByLabelText('文本')).toBeInTheDocument();
    expect(screen.getByLabelText('其他')).toBeInTheDocument();
    expect(screen.queryByLabelText('application/zip')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('doc')).not.toBeInTheDocument();
  });
});
