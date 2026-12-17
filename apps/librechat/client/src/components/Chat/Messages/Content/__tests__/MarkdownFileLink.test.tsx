import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RecoilRoot } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import ResultPanel from '~/components/Chat/ResultPanel';
import * as api from '~/data-provider/pico/api';
import ReactMarkdown from 'react-markdown';
import { act, fireEvent, render, screen } from '@testing-library/react';
import type { PicoArtifact } from '~/data-provider/pico/api';
import { ArtifactProvider, CodeBlockProvider } from '~/Providers';
import { PicoArtifactLinkProvider } from '~/Providers/PicoArtifactLinkContext';
import { conversationFiles, normalizeArtifactLinkName } from '~/utils/picoLatestArtifacts';
import { getMarkdownComponents } from '../markdownConfig';
import MarkdownLite from '../MarkdownLite';
import Markdown from '../Markdown';

jest.mock('~/components/Messages/Content/CodeBlock', () => ({
  __esModule: true,
  default: ({ lang }: { lang?: string }) => (
    <pre data-testid="pico-code-block" data-lang={String(lang ?? '')} />
  ),
}));

const artifact = (id: string, title: string, kind = 'docx'): PicoArtifact => ({
  id,
  kind,
  title,
  user_label: title,
});

function renderMarkdown(
  content: string,
  artifacts?: PicoArtifact[],
  onOpenResultPanel?: () => void,
) {
  return render(
    <RecoilRoot>
      <ArtifactProvider>
        <CodeBlockProvider>
          <PicoArtifactLinkProvider
            byFilename={conversationFiles(artifacts ?? []).byFilename}
            onOpenResultPanel={onOpenResultPanel}
          >
            <ReactMarkdown
              /** @ts-ignore */
              components={getMarkdownComponents()}
            >
              {content}
            </ReactMarkdown>
          </PicoArtifactLinkProvider>
        </CodeBlockProvider>
      </ArtifactProvider>
    </RecoilRoot>,
  );
}

describe('Markdown file links (#1612)', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  it('turns matching inline code and bold filenames into clickable artifact links', () => {
    const onOpenResultPanel = jest.fn();
    renderMarkdown(
      '已改好 **单元教案.docx**，新做了 `课堂练习.docx`，也见 `outputs/单元教案.docx`。',
      [
        artifact('art-new', '单元教案.docx'),
        artifact('art-old', '单元教案.docx'),
        artifact('art-practice', '课堂练习.docx'),
      ],
      onOpenResultPanel,
    );

    const links = screen.getAllByTestId('pico-artifact-file-link');
    expect(links).toHaveLength(3);
    expect(links[0]).toHaveTextContent('单元教案.docx');
    expect(links[1]).toHaveTextContent('课堂练习.docx');
    expect(links[2]).toHaveTextContent('outputs/单元教案.docx');

    fireEvent.click(links[0]);
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('art-new');
    expect(onOpenResultPanel).toHaveBeenCalledTimes(1);

    fireEvent.click(links[1]);
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('art-practice');
  });

  it('keeps bold and inline code inside existing Markdown links on their original URL', () => {
    const href = 'https://example.org/calendar.xlsx';
    const file = artifact('sheet', '课表.xlsx', 'xlsx');
    render(
      <QueryClientProvider client={new QueryClient()}>
        <RecoilRoot>
          <PicoArtifactLinkProvider byFilename={conversationFiles([file]).byFilename}>
            <Markdown
              content={'[**课表.xlsx**](' + href + ') [`课表.xlsx`](' + href + ') **课表.xlsx**'}
              isLatestMessage={false}
            />
          </PicoArtifactLinkProvider>
        </RecoilRoot>
      </QueryClientProvider>,
    );
    const anchors = screen.getAllByRole('link');
    expect(anchors).toHaveLength(2);
    expect(anchors[0].querySelector('strong')).toHaveTextContent(file.title);
    expect(anchors[1].querySelector('code')).toHaveTextContent(file.title);
    for (const anchor of anchors) {
      expect(anchor).toHaveAttribute('href', href);
      expect(anchor.querySelector('button')).toBeNull();
    }
    expect(screen.getAllByTestId('pico-artifact-file-link')).toHaveLength(1);
  });

  it('leaves unknown names, ordinary code and multi-line code blocks unchanged', () => {
    renderMarkdown(
      [
        '提到的 **旧版教案.docx** 不在本会话，另有 `print()` 和单元教案.docx。',
        '',
        '```js',
        'const x = 1;',
        'console.log(x);',
        '```',
      ].join('\n'),
      [artifact('art-1', '单元教案.docx')],
    );

    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
    expect(screen.getByText('旧版教案.docx').tagName).toBe('STRONG');
    expect(screen.getByText('print()').tagName).toBe('CODE');
    expect(screen.getByTestId('pico-code-block')).toBeInTheDocument();
  });

  it('stays plain when artifacts are empty or there is no context provider', () => {
    renderMarkdown('**单元教案.docx** 和 `课堂练习.docx`', []);
    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
    expect(screen.getByText('单元教案.docx').tagName).toBe('STRONG');
    expect(screen.getByText('课堂练习.docx').tagName).toBe('CODE');

    const { container } = render(
      <RecoilRoot>
        <ArtifactProvider>
          <CodeBlockProvider>
            <ReactMarkdown
              /** @ts-ignore */
              components={getMarkdownComponents()}
            >
              {'**单元教案.docx** 和 `课堂练习.docx`'}
            </ReactMarkdown>
          </CodeBlockProvider>
        </ArtifactProvider>
      </RecoilRoot>,
    );
    expect(container.querySelector('[data-testid="pico-artifact-file-link"]')).toBeNull();
    expect(container.querySelector('strong')?.textContent).toBe('单元教案.docx');
    expect(container.querySelector('code')?.textContent).toBe('课堂练习.docx');
  });

  it('does not link bookkeeping summaries or plan artifacts', () => {
    renderMarkdown('**回复摘要** 和 `计划（7 步）.md`', [
      artifact('summary', '回复摘要', 'doc'),
      artifact('plan', '计划（7 步）.md', 'plan'),
    ]);
    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
  });

  it('ignores derived kb_text/edu_excerpt records before choosing the latest original', () => {
    const onOpenResultPanel = jest.fn();
    renderMarkdown(
      '**单元教案.docx** 和 `通知.pdf` 以及 `仅提取.txt`',
      [
        artifact('doc-excerpt', '单元教案.docx', 'edu_excerpt'),
        artifact('doc-kb', '单元教案.docx', 'kb_text'),
        artifact('doc-original', '单元教案.docx', 'docx'),
        artifact('pdf-kb', '通知.pdf', 'kb_text'),
        artifact('pdf-original', '通知.pdf', 'pdf'),
        artifact('only-kb', '仅提取.txt', 'kb_text'),
      ],
      onOpenResultPanel,
    );

    const links = screen.getAllByTestId('pico-artifact-file-link');
    expect(links).toHaveLength(2);
    fireEvent.click(links[0]);
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('doc-original');
    fireEvent.click(links[1]);
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('pdf-original');
    expect(screen.getByText('仅提取.txt').tagName).toBe('CODE');
  });

  it.each([
    ['outputs/Unit 1/单元教案.docx', '单元教案.docx'],
    ['outputs/一、二年级/课表.xlsx', '课表.xlsx'],
    ['lesson plans/课表.xlsx', '课表.xlsx'],
    ['Lesson plans/课表.xlsx', '课表.xlsx'],
    ['Lesson Plans/单元教案.docx', '单元教案.docx'],
    ['Unit 1/一、二年级/课表.xlsx', '课表.xlsx'],
    ['C++ 入门/hello.cpp', 'hello.cpp'],
    ['C 语言/hello.c', 'hello.c'],
    ['/workspace/outputs/期中考试通知.docx', '期中考试通知.docx'],
    ['一、二年级课表.xlsx', '一、二年级课表.xlsx'],
    ['outputs/一、二年级课表.XLSX', '一、二年级课表.xlsx'],
  ])('opens the exact ledger file for %s', (text, title) => {
    renderMarkdown(`**${text}** 和 \`${text}\``, [artifact('original', title)]);
    const links = screen.getAllByTestId('pico-artifact-file-link');
    expect(links).toHaveLength(2);
    fireEvent.click(links[0]);
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('original');
  });

  it('updates stored replies after revisions, reload and a change of ledger', () => {
    const files = Array.from({ length: 60 }, (_, i) =>
      artifact('v1-' + i, i + '、课表.xlsx', 'xlsx'),
    );
    const reply = (items: PicoArtifact[]) => (
      <RecoilRoot>
        <PicoArtifactLinkProvider byFilename={conversationFiles(items).byFilename}>
          <Markdown content={'**/workspace/outputs/59、课表.xlsx**'} isLatestMessage={false} />
        </PicoArtifactLinkProvider>
      </RecoilRoot>
    );
    const click = (expectedId: string) => {
      fireEvent.click(screen.getByTestId('pico-artifact-file-link'));
      expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe(expectedId);
    };
    const { rerender, unmount } = render(reply(files));
    click('v1-59');
    const revised = [
      artifact('v3', files[59].title, 'xlsx'),
      artifact('v2', files[59].title, 'xlsx'),
      ...files,
    ];
    rerender(reply(revised));
    click('v3');
    unmount();
    sessionStorage.clear();
    const restored = render(reply(revised));
    click('v3');
    restored.rerender(reply(files.slice(0, 59)));
    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
  });

  it.each([
    ['grade_stats.py', 'py', 'print(42)'],
    ['generate_html.py', 'py', 'print("<html>")'],
    ['run.sh', 'sh', 'echo hello'],
  ])('opens %s as text from the reply in the result panel', async (name, kind, source) => {
    const files = [artifact('script', name, kind)];
    const blob = new Blob([source], { type: 'application/octet-stream' });
    const readText = jest.fn().mockResolvedValue(source);
    const getContent = jest.spyOn(api, 'getPicoArtifactContent').mockResolvedValue(
      Object.assign(blob, { text: readText }),
    );
    jest.spyOn(api, 'listPicoMemory').mockResolvedValue({ files: [] });
    const download = jest.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    try {
      renderMarkdown('`outputs/' + name + '`', files, () => {
        render(
          <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
            <ResultPanel conversationId="a" picoArtifacts={files} />
          </MemoryRouter>,
        );
      });
      await act(async () => {
        fireEvent.click(screen.getByTestId('pico-artifact-file-link'));
      });
      expect(getContent).toHaveBeenCalledWith('script', false);
      expect(readText).toHaveBeenCalledTimes(1);
      expect(download).not.toHaveBeenCalled();
      expect(screen.getByTestId('artifact-inline-preview')).toHaveTextContent(source);
    } finally {
      jest.restoreAllMocks();
    }
  });

  it('previews the latest Office contents from both reply styles', async () => {
    const files = conversationFiles([
      artifact('v3', '单元教案.docx'),
      artifact('v2', '单元教案.docx'),
      artifact('v1', '单元教案.docx'),
      artifact('practice', '课堂练习.docx'),
    ]);
    const getContent = jest.spyOn(api, 'getPicoArtifactContent').mockImplementation(async (id) =>
      new Blob(['<article>' + id + '</article>'], { type: 'text/html' }),
    );
    jest.spyOn(api, 'listPicoMemory').mockResolvedValue({ files: [] });
    render(
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <RecoilRoot>
          <PicoArtifactLinkProvider byFilename={files.byFilename}>
            <Markdown content={'**单元教案.docx** 和 `outputs/Unit 1/课堂练习.docx`'} isLatestMessage={false} />
            <ResultPanel picoArtifacts={files.artifacts} />
          </PicoArtifactLinkProvider>
        </RecoilRoot>
      </MemoryRouter>,
    );
    const links = screen.getAllByTestId('pico-artifact-file-link');
    for (const [index, id] of ['v3', 'practice'].entries()) {
      fireEvent.click(links[index]);
      expect(await screen.findByTestId('artifact-office-iframe')).toHaveAttribute(
        'srcdoc', '<article>' + id + '</article>',
      );
      expect(getContent).toHaveBeenLastCalledWith(id, false, { preview: true });
    }
  });

  it('leaves commands and descriptions plain even when they end in a known path', () => {
    renderMarkdown(
      '`python outputs/grade_stats.py` 和 **请查看 outputs/grade_stats.py** 和 **脚本：outputs/grade_stats.py**',
      [artifact('stats', 'grade_stats.py', 'py')],
    );
    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
    expect(screen.getByText('python outputs/grade_stats.py').tagName).toBe('CODE');
  });

  it.each([
    ['python', 'grade_stats.py'],
    ['bash', 'run.sh'],
    ['node', 'generate.js'],
    ['sh', 'run.sh'],
  ])('keeps %s script invocations selectable as ordinary code', (runner, filename) => {
    const command = runner + ' scripts/' + filename;
    renderMarkdown(
      '`' + command + '` 和 **请查看 scripts/' + filename + '** 和 **脚本：scripts/' + filename + '**',
      [artifact('script', filename, 'text')],
    );
    expect(screen.queryByTestId('pico-artifact-file-link')).toBeNull();
    const code = screen.getByText(command);
    expect(code.tagName).toBe('CODE');
    fireEvent.doubleClick(code);
    expect(window.getSelection()?.toString()).toBe(command);
  });

  it('keeps a description before an output path as plain bold text', () => {
    const text = '已生成 outputs/课表.xlsx';
    renderMarkdown('**' + text + '**', [artifact('sheet', '课表.xlsx', 'xlsx')]);
    expect(screen.queryByTestId('pico-artifact-file-link')).toBeNull();
    expect(screen.getByText(text).tagName).toBe('STRONG');
  });

  it('still matches a single file with spaces in its name under a directory', () => {
    renderMarkdown('`outputs/Grade Stats.py`', [artifact('stats', 'Grade Stats.py', 'py')]);
    expect(screen.getByTestId('pico-artifact-file-link')).toHaveTextContent('outputs/Grade Stats.py');
  });

  it('leaves combined filenames plain when only the last file exists', () => {
    renderMarkdown('**旧教案.docx/新教案.docx** 和 `outputs/旧脚本.py/run.sh`，**新教案.docx**', [
      artifact('new', '新教案.docx'),
      artifact('script', 'run.sh', 'sh'),
    ]);
    expect(screen.getByText('旧教案.docx/新教案.docx').tagName).toBe('STRONG');
    expect(screen.getByText('outputs/旧脚本.py/run.sh').tagName).toBe('CODE');
    expect(screen.getByTestId('pico-artifact-file-link')).toHaveTextContent('新教案.docx');
  });

  it('does not turn two scripts into a link to the last script', () => {
    renderMarkdown('**grade_stats.py/run.sh** 和 `outputs/GRADE_STATS.PY/run.sh`', [
      artifact('stats', 'grade_stats.py', 'py'),
      artifact('shell', 'run.sh', 'sh'),
    ]);
    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
  });

  it('matches one filename or one path, but rejects combined/whitespace lists', () => {
    renderMarkdown(
      [
        '**outputs/单元教案.DOCX**',
        '',
        '**教案.docx/练习.docx**',
        '',
        '**教案.docx / 练习.docx** 和 **教案.docx 练习.docx** 以及 `教案.docx、练习.docx`',
      ].join('\n'),
      [
        artifact('unit', '单元教案.docx'),
        artifact('lesson', '教案.docx'),
        artifact('practice', '练习.docx'),
      ],
    );
    expect(screen.getAllByTestId('pico-artifact-file-link')).toHaveLength(1);
    expect(screen.getByTestId('pico-artifact-file-link')).toHaveTextContent(
      'outputs/单元教案.DOCX',
    );
    expect(screen.getByText('教案.docx/练习.docx').tagName).toBe('STRONG');
    expect(screen.getByText('教案.docx / 练习.docx').tagName).toBe('STRONG');
    expect(screen.getByText('教案.docx 练习.docx').tagName).toBe('STRONG');
    expect(screen.getByText('教案.docx、练习.docx').tagName).toBe('CODE');
  });

  it('keeps teacher MarkdownLite code and bold plain inside the artifact provider', () => {
    const { container } = render(
      <RecoilRoot>
        <PicoArtifactLinkProvider byFilename={conversationFiles([artifact('art-1', '单元教案.docx')]).byFilename}>
          <MarkdownLite content={'`单元教案.docx` 和 **单元教案.docx**'} />
        </PicoArtifactLinkProvider>
      </RecoilRoot>,
    );
    expect(screen.queryByTestId('pico-artifact-file-link')).not.toBeInTheDocument();
    expect(container.querySelector('code')?.textContent).toBe('单元教案.docx');
    expect(container.querySelector('strong')?.textContent).toBe('单元教案.docx');
  });

  it('matches names case-insensitively and updates when the conversation files change', () => {
    expect(normalizeArtifactLinkName(' outputs/单元教案.DOCX ')).toBe('单元教案.docx');
    expect(normalizeArtifactLinkName('')).toBe('');

    const onOpen = jest.fn();
    const { rerender } = render(
      <RecoilRoot>
        <ArtifactProvider>
          <CodeBlockProvider>
            <PicoArtifactLinkProvider
              byFilename={conversationFiles([artifact('art-a', '单元教案.docx')]).byFilename}
              onOpenResultPanel={onOpen}
            >
              <ReactMarkdown
                /** @ts-ignore */
                components={getMarkdownComponents()}
              >
                {'`单元教案.docx` `课堂练习.docx`'}
              </ReactMarkdown>
            </PicoArtifactLinkProvider>
          </CodeBlockProvider>
        </ArtifactProvider>
      </RecoilRoot>,
    );
    expect(screen.getAllByTestId('pico-artifact-file-link')).toHaveLength(1);
    fireEvent.click(screen.getByTestId('pico-artifact-file-link'));
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('art-a');

    rerender(
      <RecoilRoot>
        <ArtifactProvider>
          <CodeBlockProvider>
            <PicoArtifactLinkProvider
              byFilename={conversationFiles([artifact('art-b', '课堂练习.docx')]).byFilename}
              onOpenResultPanel={onOpen}
            >
              <ReactMarkdown
                /** @ts-ignore */
                components={getMarkdownComponents()}
              >
                {'`单元教案.docx` `课堂练习.docx`'}
              </ReactMarkdown>
            </PicoArtifactLinkProvider>
          </CodeBlockProvider>
        </ArtifactProvider>
      </RecoilRoot>,
    );
    const links = screen.getAllByTestId('pico-artifact-file-link');
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveTextContent('课堂练习.docx');
    fireEvent.click(links[0]);
    expect(sessionStorage.getItem('pico.pendingPreviewArtifactId')).toBe('art-b');
  });
});
