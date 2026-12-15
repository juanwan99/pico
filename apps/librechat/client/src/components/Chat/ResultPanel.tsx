/**
 * Task result panel — right-hand sandbox screen.
 * No 概览/文件/沙箱 tab stack. Files open as the sandbox folder.
 * Chat column carries MainDeliveryStrip (open/download first); this panel
 * keeps the engineer timeline + full chips.
 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { PicoIcon } from '~/components/ui/pico-icons';
import type { TMessage } from 'librechat-data-provider';
import {
  getPicoArtifactContent,
  picoAuthedGet,
  openPicoSandboxBrowser,
  PicoHttpError,
  openPicoSandboxDocument,
  type PicoArtifact,
  type PicoRun,
  type PicoRunEvent,
} from '~/data-provider/pico/api';
import { cn } from '~/utils';
import {
  classifyArtifactPreview,
  clampResultPaneWidth,
  humanArtifactActionError,
  latestUserOpenOfficeIntent,
  latestUserOpenWebsiteIntent,
  picoUploadDownloadUrl,
  readBlobText,
  readStoredResultPaneWidth,
  RESULT_PANE_WIDTH_STORAGE_KEY,
  takePendingPreviewId,
  peekPendingPreviewId,
  PICO_PENDING_PREVIEW_EVENT,
  OFFICE_NO_PREVIEW_COPY,
  type OfficeOpenIntent,
  type ResultPaneView,
} from '~/utils/picoOpenInPane';
import { detectArtifactTypeFromFile, isCodeOnlyArtifact } from '~/utils/artifacts';
import { latestArtifactsByFilename } from '~/utils/picoLatestArtifacts';
import { resolveLedgerConversationId } from '~/utils/picoLedgerConvo';
import { GENERIC_RETRY, teacherSafe } from '~/utils/picoTeacherText';
import {
  collectPicoOfficeContentBox,
  collectPicoSandboxSession,
  type PicoSandboxSession,
} from '~/utils/picoSandboxSession';
import { isAskUserWaiting } from '~/utils/picoAskPrompt';
import RunLoadingIndicator from './RunLoadingIndicator';
import RunTimeline from './RunTimeline';
import MemoryStrip from './MemoryStrip';
import SandboxWebPane from './SandboxWebPane';
import PaneZoomBar, { usePaneZoom } from './PaneZoomBar';
import PicoListBar, {
  PicoFilterEmpty,
  usePicoListControls,
  type PicoListFilter,
  type PicoListSort,
} from '~/components/Workbench/PicoListBar';

type TopView = ResultPaneView;

type ArtifactItem = {
  id: string;
  name: string;
  kindLabel: string;
  sizeLabel: string;
  kind: 'txt' | 'file' | 'html' | 'other';
  url?: string;
  body?: string;
  picoArtifact?: boolean;
  contentEncoding?: string;
  byteSize?: number;
  contentSha256?: string;
};

type ArtifactAction = {
  id: string;
  type: 'open' | 'download';
};

const UNNAMED_ARTIFACT = '未命名产物';
const UNNAMED_ATTACHMENT = '未命名附件';
const UNKNOWN_KIND = '类型未知';
const WEBSITE_OPEN_FAILED = '打开网页失败，请稍后重试';

function artifactCategoryLabel(item: ArtifactItem): string {
  if (item.kind === 'html' || /\.html?$/i.test(item.name)) return '网页';
  if (/\.(docx?|pptx?|xlsx?|odt|odp|ods)$/i.test(item.name) || /docx|pptx|xlsx/i.test(item.kindLabel)) {
    return '办公文档';
  }
  if (/\.pdf$/i.test(item.name) || /pdf/i.test(item.kindLabel)) return 'PDF';
  if (/\.(png|jpe?g|gif|webp|svg)$/i.test(item.name) || /image|png|jpe?g|webp/i.test(item.kindLabel)) {
    return '图片';
  }
  if (
    item.kind === 'txt' ||
    /\.(txt|md|csv|json|ya?ml|log)$/i.test(item.name) ||
    /text|markdown|doc|outline|json/i.test(item.kindLabel)
  ) {
    return '文本';
  }
  return '其他';
}

const ARTIFACT_SORTS: PicoListSort<ArtifactItem>[] = [
  { id: 'name', label: '名称', value: (a) => a.name },
  {
    id: 'size',
    label: '大小',
    type: 'number',
    value: (a) => (typeof a.byteSize === 'number' && a.byteSize >= 0 ? a.byteSize : null),
  },
];

const ARTIFACT_FILTERS: PicoListFilter<ArtifactItem>[] = [
  { label: '类型', value: artifactCategoryLabel },
];

const artifactQueryText = (a: ArtifactItem) => `${a.name} ${a.kindLabel} ${artifactCategoryLabel(a)}`;
type WebsiteAttempt = { url: string; request: ReturnType<typeof openPicoSandboxBrowser> };
const autoWebsiteAttempts = new Map<string, WebsiteAttempt>();

/** 「在等你选」contains 等待 — do not treat parked HITL as still generating files. */
function showFilesPreparingSpinner(
  label: string | undefined,
  waitingAsk: boolean,
): boolean {
  if (waitingAsk) {
    return false;
  }
  const text = label || '';
  if (
    !text ||
    text.startsWith('失败') ||
    text.startsWith('已停止') ||
    text.startsWith('在等你选')
  ) {
    return false;
  }
  return (
    text.includes('等待回复') ||
    text.includes('云端运行') ||
    text.includes('仍在处理') ||
    text.includes('正在准备')
  );
}

function artifactActionError(action: ArtifactAction['type'], error: unknown): string {
  return humanArtifactActionError(action, error);
}

function fileOwnerUserId(file: {
  user?: unknown;
  user_id?: unknown;
}): string {
  const raw = file.user ?? file.user_id;
  if (typeof raw === 'string' && raw.trim()) {
    return raw.trim();
  }
  if (raw && typeof raw === 'object') {
    const rec = raw as { $oid?: unknown; _id?: unknown; id?: unknown };
    const id = rec.$oid ?? rec._id ?? rec.id;
    if (typeof id === 'string' && id.trim()) {
      return id.trim();
    }
  }
  return '';
}

function safeArtifactUrl(raw: string): string | null {
  try {
    const url = new URL(raw, window.location.origin);
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.toString() : null;
  } catch {
    return null;
  }
}

function artifactGlyphKind(name: string, kind: string): ArtifactItem['kind'] {
  const value = `${name} ${kind}`.toLowerCase();
  if (/(?:\.html?|html)/.test(value)) {
    return 'html';
  }
  return /(?:\.txt|\.md|text|markdown|plan)/.test(value) ? 'txt' : 'file';
}

function inlineArtifactBlob(body: string, name?: string): Blob {
  if (name && /\.html?$/i.test(name)) {
    return new Blob([body], { type: 'text/html; charset=utf-8' });
  }
  return new Blob([body], { type: 'text/plain;charset=utf-8' });
}

function isHtmlArtifact(artifact: ArtifactItem): boolean {
  return (
    artifact.kind === 'html' ||
    /\.html?$/i.test(artifact.name || '') ||
    /html/i.test(artifact.kindLabel || '')
  );
}

function isImageArtifact(artifact: ArtifactItem, blobType?: string): boolean {
  return (
    /\.(png|jpe?g|gif|webp)$/i.test(artifact.name || '') ||
    /image/i.test(artifact.kindLabel || '') ||
    /image\//i.test(blobType || '')
  );
}

function isOfficeArtifact(artifact: ArtifactItem): boolean {
  return (
    /\.(docx?|pptx?|xlsx?|odt|odp|ods)$/i.test(artifact.name || '') ||
    /docx|pptx|xlsx|word|ppt|excel/i.test(artifact.kindLabel || '')
  );
}

function formatSize(n?: number): string {
  if (n == null || Number.isNaN(n)) {
    return '';
  }
  if (n < 1024) {
    return `${n}B`;
  }
  if (n < 1024 * 1024) {
    return `${(n / 1024).toFixed(1)}KB`;
  }
  return `${(n / (1024 * 1024)).toFixed(1)}MB`;
}

export function formatRunTokenUsage(_run?: PicoRun | null): string | null {
  // Teacher face is TurnPointsFooter 积分. Never show token counts here.
  return null;
}

function collectArtifacts(messages: TMessage[] | null | undefined): ArtifactItem[] {
  if (!messages?.length) {
    return [];
  }
  const out: ArtifactItem[] = [];
  const seen = new Set<string>();

  for (const m of messages) {
    const files = m.files;
    if (Array.isArray(files)) {
      for (const f of files) {
        const fileId = String(
          (f as { file_id?: string }).file_id ??
            (f as { _id?: string })._id ??
            '',
        );
        const filepath = (f as { filepath?: string }).filepath;
        const id = fileId || (typeof filepath === 'string' ? filepath : '') || String(Math.random());
        if (seen.has(id)) {
          continue;
        }
        seen.add(id);
        const name = String(
          (f as { filename?: string }).filename ?? (f as { name?: string }).name ?? '',
        ).trim();
        const kindLabel = String((f as { type?: string }).type || '').trim() || '附件';
        const bytes =
          (f as { bytes?: number; size?: number }).bytes ?? (f as { size?: number }).size;
        const body = (f as { text?: unknown }).text;
        out.push({
          id,
          name: name || UNNAMED_ATTACHMENT,
          kindLabel,
          sizeLabel: formatSize(typeof bytes === 'number' ? bytes : undefined) || '—',
          kind: artifactGlyphKind(name, kindLabel),
          byteSize: typeof bytes === 'number' && Number.isFinite(bytes) && bytes >= 0 ? bytes : undefined,
          url: (() => {
            const mapped = picoUploadDownloadUrl(
              typeof filepath === 'string' ? filepath : '',
              fileId || undefined,
              fileOwnerUserId(f),
            );
            return mapped || undefined;
          })(),
          body: typeof body === 'string' ? body : undefined,
        });
      }
    }
  }
  return out;
}

function FileGlyph({ kind }: { kind: ArtifactItem['kind'] }) {
  const label = kind === 'txt' ? 'TXT' : kind === 'html' ? 'HTML' : null;
  return (
    <span
      className={cn(
        'flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[10px] font-bold',
        kind === 'txt' || kind === 'html'
          ? 'bg-[#e8f1ff] text-[#3b6fd9]'
          : 'bg-[#f0f0f0] text-[#6b6b6b]',
      )}
      aria-hidden
    >
      {label ? label : <PicoIcon name="file" size="sm" />}
    </span>
  );
}

export default function ResultPanel({
  messages,
  conversationId,
  taskTitle,
  runStatusLabel,
  processHint,
  onClose,
  picoArtifacts,
  runEvents,
  run,
  canRerun,
  rerunning,
  onRerun,
  expandedDock,
  aiBusy,
  onTakeOver,
  handBack,
}: {
  messages?: TMessage[] | null;
  conversationId?: string | null;
  taskTitle?: string;
  runStatusLabel?: string;
  processHint?: string | null;
  onClose?: () => void;
  picoArtifacts?: PicoArtifact[] | null;
  runEvents?: PicoRunEvent[] | null;
  run?: PicoRun | null;
  canRerun?: boolean;
  rerunning?: boolean;
  onRerun?: () => void;
  /** Chat dock shown under the pane while it is full screen (#1226). */
  expandedDock?: ReactNode;
  /** Takeover (#1230): the AI's turn is running; 接管 stops it like the task bar. */
  aiBusy?: boolean;
  onTakeOver?: () => void;
  /** 「让 AI 接着做」(#1238): shown on the pane the AI's latest turn worked. */
  handBack?: ReactNode;
}) {
  const [view, setView] = useState<TopView>('web');
  const [expanded, setExpanded] = useState(false);
  useEffect(() => {
    if (!expanded) {
      return;
    }
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        setExpanded(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [expanded]);
  const [artifactAction, setArtifactAction] = useState<ArtifactAction | null>(null);
  const [artifactError, setArtifactError] = useState<string | null>(null);
  const [previewText, setPreviewText] = useState<string | null>(null);
  const [previewHtml, setPreviewHtml] = useState<string | null>(null);
  const [previewImage, setPreviewImage] = useState<string | null>(null);
  const [previewPdf, setPreviewPdf] = useState<string | null>(null);
  const [previewOffice, setPreviewOffice] = useState<string | null>(null);
  const [previewTitle, setPreviewTitle] = useState<string | null>(null);
  const [previewArtifactId, setPreviewArtifactId] = useState<string | null>(null);
  const [localSandbox, setLocalSandbox] = useState<{
    sessionId: string;
    url: string;
    title: string;
    humanCopy: string;
    kind?: string;
  } | null>(null);
  const [websiteError, setWebsiteError] = useState<string | null>(null);
  const [chromeOpen, setChromeOpen] = useState(false);
  const openedWebsiteRef = useRef<{ url: string } | null>(null);
  const autoWebsiteAttemptRef = useRef<WebsiteAttempt | null>(null);
  const [paneWidth, setPaneWidth] = useState(() =>
    readStoredResultPaneWidth(
      typeof window === 'undefined' ? null : window.localStorage,
      typeof window === 'undefined' ? 1280 : window.innerWidth,
    ),
  );
  const paneWidthRef = useRef(paneWidth);
  paneWidthRef.current = paneWidth;
  const paneZoom = usePaneZoom();
  const runSandbox = useMemo(() => collectPicoSandboxSession(runEvents), [runEvents]);
  // Each sentence is its own run: a sentence that opened no page (e.g. a failed
  // fill) must not blank the pane — keep the conversation's last page (pico#1320).
  const [lastRunSandbox, setLastRunSandbox] = useState<PicoSandboxSession | null>(null);
  useEffect(() => {
    if (runSandbox) {
      setLastRunSandbox(runSandbox);
    }
  }, [runSandbox]);
  const runSandboxId = runSandbox?.sessionId;
  const lastRunSandboxIdRef = useRef<string>();
  const ledgerSandbox = runSandbox || lastRunSandbox;
  const runId = run?.id;
  const officeBox = useMemo(() => {
    // Two distinct opens can target the same file. Consume each ledger event once.
    for (let i = (runEvents?.length ?? 0) - 1; i >= 0; i--) {
      const event = runEvents![i];
      if (event.run_id !== runId) {
        continue;
      }
      const box = collectPicoOfficeContentBox([event]);
      if (box) {
        return { ...box, seq: event.seq };
      }
    }
    return null;
  }, [runEvents, runId]);
  const sandboxSession = localSandbox || ledgerSandbox;
  const openedOfficeRef = useRef<string | null>(null);
  const lastOfficeSeq = useRef(-1);
  const explicitPreviewRef = useRef(false);
  const openRequestIdRef = useRef(0);
  const ledgerConversationId = resolveLedgerConversationId(
    conversationId,
    messages?.[0]?.conversationId,
  );
  const previousConversation = useRef<{
    routeId: typeof conversationId;
    ledgerId: typeof ledgerConversationId;
  }>();

  const artifactControlsRef = useRef<() => void>(() => undefined);

  useLayoutEffect(() => {
    // A retry may reuse the same user message. Only this conversation and run
    // own the request, the explicit selection and the consumed Office event.
    openRequestIdRef.current += 1;
    explicitPreviewRef.current = false;
    openedOfficeRef.current = null;
    lastOfficeSeq.current = -1;
    clearFilePreview();
    setArtifactAction(null);
    setArtifactError(null);
  }, [ledgerConversationId, runId]);

  useEffect(() => {
    const previous = previousConversation.current;
    previousConversation.current = { routeId: conversationId, ledgerId: ledgerConversationId };
    // The created event supplies the saved ID before /c/new navigates to it.
    if (previous && (previous.routeId === conversationId || previous.ledgerId === ledgerConversationId)) {
      return;
    }
    setLocalSandbox(null);
    setLastRunSandbox(null);
    lastRunSandboxIdRef.current = undefined;
    openedWebsiteRef.current = null;
    autoWebsiteAttemptRef.current = null;
    setWebsiteError(null);
    artifactControlsRef.current();
  }, [conversationId, ledgerConversationId]);

  useEffect(() => {
    if (runSandboxId && runSandboxId !== lastRunSandboxIdRef.current) {
      lastRunSandboxIdRef.current = runSandboxId;
      setLocalSandbox(null);
    }
  }, [runSandboxId]);
  const previewActive = [previewHtml, previewImage, previewPdf, previewText, previewOffice].some(
    (value) => value !== null,
  );
  const messageArts = useMemo(() => collectArtifacts(messages), [messages]);
  const artifacts = useMemo(() => {
    if (picoArtifacts?.length) {
      const mapped = latestArtifactsByFilename(picoArtifacts)
        .filter((artifact) => {
          // Bookkeeping "回复摘要" is not a user download — hide from first-class chips.
          const title = (artifact.title || artifact.user_label || '').trim();
          if (artifact.kind === 'doc' && title === '回复摘要') {
            return false;
          }
          return true;
        })
        .map((artifact) => {
          const name =
            artifact.user_label?.trim() || artifact.title?.trim() || UNNAMED_ARTIFACT;
          const kindLabel = artifact.kind?.trim() || UNKNOWN_KIND;
          const encoding = (artifact.content_encoding || 'utf8').toLowerCase();
          const kind = artifactGlyphKind(name, kindLabel);
          // The content endpoint resolves HTML ledger references into image data URLs.
          const inline = encoding === 'utf8' && typeof artifact.inline === 'string'
            ? artifact.inline
            : undefined;
          const body = kind === 'html' && inline && /pico-artifact:/i.test(inline)
            ? undefined
            : inline;
          const byteSize =
            typeof artifact.byte_size === 'number' && artifact.byte_size >= 0
              ? artifact.byte_size
              : inline !== undefined
                ? inlineArtifactBlob(inline, name).size
                : undefined;
          return {
            id: artifact.id,
            name,
            kindLabel,
            sizeLabel: formatSize(byteSize) || '—',
            kind,
            url: undefined as string | undefined,
            body,
            picoArtifact: true,
            contentEncoding: encoding,
            byteSize,
            contentSha256: artifact.content_sha256,
          };
        });
      // Filename-first: real files before misc. Keep composer uploads even when
      // the ledger already has generated HTML — otherwise PDF「打开」disappears.
      const seen = new Set(mapped.map((item) => item.id));
      const extras = messageArts.filter((item) => !seen.has(item.id));
      return [...mapped, ...extras].sort((a, b) => {
        const rank = (x: ArtifactItem) =>
          x.kind === 'html' ? 0 : x.kind === 'txt' ? 1 : x.kind === 'file' ? 2 : 3;
        return rank(a) - rank(b) || a.name.localeCompare(b.name, 'zh');
      });
    }
    return messageArts;
  }, [picoArtifacts, messageArts]);

  const hasExplicitPreview = () => {
    const pending = peekPendingPreviewId();
    return (
      explicitPreviewRef.current ||
      (pending !== null && artifacts.some((item) => item.id === pending))
    );
  };

  const artifactControls = usePicoListControls(artifacts, {
    sorts: ARTIFACT_SORTS,
    filters: ARTIFACT_FILTERS,
    queryText: artifactQueryText,
  });
  artifactControlsRef.current = artifactControls.clearFilters;

  useEffect(() => {
    if (officeBox?.artifactId || hasExplicitPreview()) {
      return;
    }
    if (sandboxSession) {
      setView('web');
    }
  }, [sandboxSession?.sessionId, officeBox?.artifactId]);

  useEffect(() => {
    paneZoom.reset();
    // Reset scale when the teacher opens a different file or site.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [previewArtifactId, sandboxSession?.sessionId]);

  useEffect(() => {
    const onViewportResize = () => {
      setPaneWidth((current) => clampResultPaneWidth(current, window.innerWidth));
    };
    window.addEventListener('resize', onViewportResize);
    return () => window.removeEventListener('resize', onViewportResize);
  }, []);

  const onResizePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (expanded) {
      return;
    }
    event.preventDefault();
    const startX = event.clientX;
    const startW = paneWidthRef.current;
    const onMove = (ev: PointerEvent) => {
      const next = clampResultPaneWidth(startW + (startX - ev.clientX), window.innerWidth);
      paneWidthRef.current = next;
      setPaneWidth(next);
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      try {
        window.localStorage.setItem(RESULT_PANE_WIDTH_STORAGE_KEY, String(paneWidthRef.current));
      } catch {
        /* ignore quota / private mode */
      }
    };
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  };

  function clearFilePreview() {
    setPreviewText(null);
    setPreviewHtml(null);
    setPreviewImage(null);
    setPreviewPdf(null);
    setPreviewOffice(null);
    setPreviewTitle(null);
    setPreviewArtifactId(null);
    setView('web');
  }

  const openWebsiteInPane = async (rawUrl: string, message?: TMessage) => {
    const url = rawUrl.trim();
    const key = message ? JSON.stringify([message.messageId, url]) : null;
    // The SSE created event replaces the optimistic ID and carries over clientTimestamp.
    const pendingKey = message?.clientTimestamp
      ? JSON.stringify([message.parentMessageId, message.clientTimestamp, url])
      : null;
    let attempt = key ? autoWebsiteAttempts.get(key) : undefined;
    if (!attempt && key && pendingKey) {
      attempt = autoWebsiteAttempts.get(pendingKey);
      if (attempt) {
        autoWebsiteAttempts.set(key, attempt);
        autoWebsiteAttempts.delete(pendingKey);
      }
    }
    if (attempt && autoWebsiteAttemptRef.current === attempt) {
      return;
    }
    if (!url || openedWebsiteRef.current?.url === url) {
      if (url && sandboxSession) {
        setView('web');
      }
      return;
    }
    // A retry may use the same URL. Only the current opening owns the response.
    const opening = { url };
    openedWebsiteRef.current = opening;
    setWebsiteError(null);
    clearFilePreview();
    try {
      const request = attempt?.request ?? openPicoSandboxBrowser(url);
      if (key) {
        if (!attempt) {
          attempt = { url, request };
          autoWebsiteAttempts.set(key, attempt);
          if (pendingKey) {
            autoWebsiteAttempts.set(pendingKey, attempt);
          }
        }
        autoWebsiteAttemptRef.current = attempt;
      } else if (autoWebsiteAttemptRef.current?.url === url) {
        // An explicit reopen can replace the expired session for this turn.
        autoWebsiteAttemptRef.current.request = request;
      }
      const meta = await request;
      if (openedWebsiteRef.current !== opening) return;
      const sessionId = String(meta.session_id || '').trim();
      if (!sessionId.startsWith('sbox_')) {
        throw new Error(WEBSITE_OPEN_FAILED);
      }
      setLocalSandbox({
        sessionId,
        url: String(meta.url || url),
        title: String(meta.title || ''),
        humanCopy: String(meta.human_copy || '这是你的隔离浏览器，可以直接在画面里操作'),
        kind: String(meta.kind || 'browser'),
      });
    } catch (err) {
      if (openedWebsiteRef.current !== opening) return;
      openedWebsiteRef.current = null;
      const message = err instanceof PicoHttpError ? err.message : null;
      // picoFetch may already have replaced an unsafe server message.
      setWebsiteError(teacherSafe(message === GENERIC_RETRY ? null : message, WEBSITE_OPEN_FAILED));
    }
  };

  const matchOfficeArtifact = (intent: OfficeOpenIntent) => {
    const want = (intent.filename || '').trim().toLowerCase();
    return artifacts.find((item) => {
      const name = item.name || '';
      if (want) {
        return name.toLowerCase() === want;
      }
      if (intent.kind === 'writer') {
        return /\.(docx?|odt)$/i.test(name);
      }
      if (intent.kind === 'calc') {
        return /\.(xlsx?|ods)$/i.test(name);
      }
      return /\.(pptx?|odp)$/i.test(name);
    });
  };

  const openOfficeInPane = async (intent: OfficeOpenIntent, source: 'manual' | 'auto') => {
    const match = matchOfficeArtifact(intent);
    if (!match) {
      setWebsiteError('没有可打开的文件。请先生成或上传，再点结果区打开。');
      return;
    }
    await openArtifact(match, source);
  };

  useEffect(() => {
    const office = latestUserOpenOfficeIntent(messages);
    const site = latestUserOpenWebsiteIntent(messages);
    if (hasExplicitPreview()) {
      return;
    }
    if (office) {
      if (officeBox) {
        return;
      }
      const match = matchOfficeArtifact(office);
      if (match) {
        if (openedOfficeRef.current === match.id) {
          return;
        }
        openedOfficeRef.current = match.id;
        void openArtifact(match, 'auto');
        return;
      }
      // 「打开一个测试word」fires before generate finishes. Wait — do not
      // flash「没有可打开的文件」on an empty list, then fail to reopen.
      const runBusy = ['queued', 'running', 'preparing'].includes(String(run?.status || ''));
      if (runBusy || artifacts.length === 0) {
        return;
      }
      void openOfficeInPane(office, 'auto');
      return;
    }
    const userMessage = site
      ? messages?.slice().reverse().find((message) => message?.isCreatedByUser)
      : undefined;
    if (ledgerSandbox) {
      if (site) {
        let already = false;
        try {
          const host = new URL(site).hostname.replace(/^www\./i, '').toLowerCase();
          already = String(ledgerSandbox.url || '').toLowerCase().includes(host);
        } catch {
          already = false;
        }
        if (already) {
          return;
        }
        void openWebsiteInPane(site, userMessage);
        return;
      }
      return;
    }
    if (site) {
      void openWebsiteInPane(site, userMessage);
      return;
    }
    setWebsiteError((prev) =>
      prev && prev.startsWith('没有可打开的文件') ? null : prev,
    );
    // Intent is derived from the latest user turn; reopen when the file lands.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages, ledgerSandbox, artifacts, run?.status, runId, officeBox?.seq]);

  const readArtifactBlob = async (artifact: ArtifactItem, download: boolean): Promise<Blob> => {
    // Binary artifacts always fetch bytes from the content API (bytes-safe).
    if (artifact.picoArtifact && (artifact.contentEncoding === 'base64' || artifact.body === undefined)) {
      return getPicoArtifactContent(artifact.id, download);
    }
    if (artifact.body !== undefined) {
      return inlineArtifactBlob(artifact.body, artifact.name);
    }
    if (artifact.picoArtifact) {
      return getPicoArtifactContent(artifact.id, download);
    }
    throw new Error('artifact content unavailable');
  };

  const dismissOverlayMenus = () => {
    // H7 / R-C: attach menu / dropdown backdrops can sit above the download
    // CTA for one frame. Dismiss floating menus on the download path so the
    // click is never stolen by a leftover backdrop (no pe hack).
    try {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
      );
    } catch {
      /* ignore */
    }
  };

  const applyBlobPreview = async (artifact: ArtifactItem, blob: Blob, requestId: number) => {
    const isCurrent = () => openRequestIdRef.current === requestId;
    if (!isCurrent()) {
      return;
    }
    const kind = classifyArtifactPreview(artifact.name, artifact.kindLabel, blob.type);
    setPreviewTitle(artifact.name || '产物预览');
    setPreviewArtifactId(artifact.id);
    if (kind === 'html' || isHtmlArtifact(artifact) || /text\/html/i.test(blob.type || '')) {
      const text = await readBlobText(blob, artifact.body);
      if (!isCurrent()) {
        return;
      }
      setPreviewHtml(text);
      setView('overview');
      return;
    }
    if (kind === 'pdf') {
      // Download route answers octet-stream; re-type so the viewer renders it.
      const bytes =
        blob.type === 'application/pdf' ? blob : new Blob([blob], { type: 'application/pdf' });
      const objectUrl = URL.createObjectURL(bytes);
      setPreviewPdf(objectUrl);
      setView('overview');
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 120_000);
      return;
    }
    if (kind === 'image' || isImageArtifact(artifact, blob.type)) {
      const objectUrl = URL.createObjectURL(blob);
      setPreviewImage(objectUrl);
      setView('overview');
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
      return;
    }
    if (kind === 'office' || isOfficeArtifact(artifact)) {
      if (artifact.picoArtifact) {
        try {
          const htmlBlob = await getPicoArtifactContent(artifact.id, false, { preview: true });
          const ctype = (htmlBlob.type || '').toLowerCase();
          const text = await readBlobText(htmlBlob);
          if (!isCurrent()) {
            return;
          }
          const looksHtml =
            /text\/html/.test(ctype) ||
            text.includes('<html') ||
            text.includes('<section') ||
            text.includes('<article');
          if (looksHtml) {
            setPreviewHtml(text);
            setView('overview');
            setWebsiteError(null);
            return;
          }
        } catch (error) {
          // The content API also rejects invalid OOXML on download. Only preview
          // rendering and legacy conversion failures leave a downloadable original.
          const conversionFailed =
            error instanceof Error &&
            error.message.startsWith('pico 415:') &&
            (error.message.includes('无法展开这份 Office 文件的内容框') ||
              /\.(doc|xls|ppt)$/i.test(artifact.name));
          if (!conversionFailed) {
            throw error;
          }
        }
      }
      if (!isCurrent()) {
        return;
      }
      explicitPreviewRef.current = false;
      setPreviewOffice(OFFICE_NO_PREVIEW_COPY);
      setView('overview');
      return;
    }
    if (kind === 'text' || isCodeOnlyArtifact(detectArtifactTypeFromFile({ filename: artifact.name }))) {
      const text = await readBlobText(blob, artifact.body);
      if (!isCurrent()) {
        return;
      }
      setPreviewText(text);
      setView('overview');
      return;
    }
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = artifact.name || 'artifact.bin';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    explicitPreviewRef.current = false;
    setArtifactError('无法在线预览该类型产物，已改为下载');
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
  };

  const openArtifact = async (artifact: ArtifactItem, source: 'manual' | 'auto') => {
    explicitPreviewRef.current = source === 'manual';
    const requestId = ++openRequestIdRef.current;
    dismissOverlayMenus();
    setArtifactAction({ id: artifact.id, type: 'open' });
    setArtifactError(null);
    setWebsiteError(null);
    clearFilePreview();
    try {
      if (artifact.url) {
        const url = safeArtifactUrl(artifact.url);
        if (!url) {
          throw new Error('invalid artifact URL');
        }
        const parsed = new URL(url);
        if (parsed.origin !== window.location.origin) {
          explicitPreviewRef.current = false;
          await openWebsiteInPane(url);
          return;
        }
        const response = await picoAuthedGet(url);
        if (!response.ok) {
          throw new Error(`pico ${response.status}: artifact preview`);
        }
        if (openRequestIdRef.current !== requestId) {
          return;
        }
        await applyBlobPreview(artifact, await response.blob(), requestId);
        return;
      }
      const kind = classifyArtifactPreview(artifact.name, artifact.kindLabel);
      if (artifact.picoArtifact && (kind === 'office' || isOfficeArtifact(artifact))) {
        await applyBlobPreview(artifact, new Blob(), requestId);
        return;
      }
      const blob = await readArtifactBlob(artifact, false);
      await applyBlobPreview(artifact, blob, requestId);
    } catch (openError) {
      if (openRequestIdRef.current === requestId) {
        explicitPreviewRef.current = false;
        setArtifactError(artifactActionError('open', openError));
      }
    } finally {
      if (openRequestIdRef.current === requestId) {
        setArtifactAction(null);
      }
    }
  };

  useEffect(() => {
    const consume = () => {
      const pending = peekPendingPreviewId();
      if (!pending) {
        return;
      }
      const match = artifacts.find((item) => item.id === pending);
      if (!match) {
        return;
      }
      takePendingPreviewId();
      void openArtifact(match, 'manual');
    };
    consume();
    window.addEventListener(PICO_PENDING_PREVIEW_EVENT, consume);
    return () => window.removeEventListener(PICO_PENDING_PREVIEW_EVENT, consume);
    // Strip stashes an id then opens this panel; consume once the file list is ready.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [artifacts]);

  useEffect(() => {
    if (!officeBox || officeBox.seq <= lastOfficeSeq.current) {
      return;
    }
    lastOfficeSeq.current = officeBox.seq;
    if (hasExplicitPreview()) {
      return;
    }
    const match =
      artifacts.find((item) => item.id === officeBox.artifactId) ||
      ({
        id: officeBox.artifactId,
        name: officeBox.filename || 'document.docx',
        kindLabel: officeBox.kind || 'office',
        sizeLabel: '—',
        kind: 'file',
        picoArtifact: true,
        contentEncoding: 'base64',
      } satisfies ArtifactItem);
    void openArtifact(match, 'auto');
    // Agent open lands in the 沙箱 pane as a content box, not a screenshot session.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [officeBox, artifacts, ledgerConversationId, runId]);

  const downloadArtifact = async (artifact: ArtifactItem) => {
    dismissOverlayMenus();
    setArtifactAction({ id: artifact.id, type: 'download' });
    setArtifactError(null);
    let objectUrl: string | null = null;
    try {
      const anchor = document.createElement('a');
      if (artifact.url) {
        const url = safeArtifactUrl(artifact.url);
        if (!url) {
          throw new Error('invalid artifact URL');
        }
        const parsed = new URL(url);
        if (parsed.origin === window.location.origin) {
          const response = await picoAuthedGet(url);
          if (!response.ok) {
            throw new Error(`pico ${response.status}: artifact download`);
          }
          objectUrl = URL.createObjectURL(await response.blob());
          anchor.href = objectUrl;
        } else {
          anchor.href = url;
          anchor.rel = 'noopener noreferrer';
          anchor.target = '_blank';
        }
      } else {
        const blob = await readArtifactBlob(artifact, true);
        objectUrl = URL.createObjectURL(blob);
        anchor.href = objectUrl;
      }
      anchor.download = artifact.name || 'artifact.txt';
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
    } catch (downloadError) {
      setArtifactError(artifactActionError('download', downloadError));
    } finally {
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
      setArtifactAction((current) =>
        current?.id === artifact.id && current.type === 'download' ? null : current,
      );
    }
  };

  const previewArtifact = previewArtifactId
    ? artifacts.find((item) => item.id === previewArtifactId)
    : undefined;
  const officePreview =
    previewHtml !== null &&
    Boolean(
      (previewArtifact && isOfficeArtifact(previewArtifact)) ||
        /\.(docx?|pptx?|xlsx?|odt|odp|ods)$/i.test(previewTitle || ''),
    );

  const showZoom = Boolean(previewHtml || previewImage);

  return (
    <aside
      className={cn(
        'pico-result-panel relative flex h-full min-w-0 shrink-0 flex-col overflow-x-hidden border-l border-black/[0.06] bg-white text-[#1a1a1a] dark:border-border-light dark:bg-[color:var(--pico-surface)] dark:text-text-primary',
        // Above TaskRunBar (z-210) and its stop button (z-230), #1226.
        expanded && 'pico-result-panel--expanded fixed inset-0 z-[250]',
      )}
      style={{ ['--pico-result-w' as string]: `${paneWidth}px` }}
      data-testid="result-panel"
      data-pane-width={paneWidth}
      data-expanded={expanded ? 'true' : 'false'}
      aria-label="结果区"
    >
      {!expanded ? (
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="调整结果区宽度"
          title="拖动调整宽度"
          data-testid="result-panel-resizer"
          className="absolute inset-y-0 left-0 z-10 hidden w-1.5 cursor-col-resize hover:bg-[#3b6fd9]/25 lg:block"
          onPointerDown={onResizePointerDown}
        />
      ) : null}
      {/* Header — sandbox only. Full screen sits on the header (#1226); zoom in ⋯. */}
      <div className="flex h-10 items-center gap-1 border-b border-black/[0.06] bg-[#fafafa] px-2 dark:border-border-light dark:bg-[color:var(--pico-surface-2)]">
        <div className="px-2 text-[13px] font-medium text-[#1a1a1a] dark:text-text-primary">
          沙箱
        </div>
        <div className="relative ml-auto flex items-center gap-0.5">
          <button
            type="button"
            className="inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-[12px] text-[#5c5c5c] hover:bg-black/[0.04]"
            aria-label={expanded ? '退出全屏' : '放大'}
            title={expanded ? '退出全屏（Esc）' : '放大沙箱，下方可以继续跟 AI 说话'}
            data-testid="result-panel-fullscreen"
            onClick={() => setExpanded((value) => !value)}
          >
            <PicoIcon name={expanded ? 'minimize' : 'maximize'} size="sm" />
            {expanded ? '退出全屏' : '放大'}
          </button>
          {showZoom ? (
            <button
              type="button"
              className="rounded-md p-1.5 text-[#8c8c8c] hover:bg-black/[0.04]"
              aria-label="沙箱控件"
              aria-expanded={chromeOpen}
              data-testid="result-panel-chrome-menu"
              onClick={() => setChromeOpen((value) => !value)}
            >
              <PicoIcon name="more" size="sm" />
            </button>
          ) : null}
          {chromeOpen && showZoom ? (
            <div
              data-testid="result-panel-chrome-pop"
              className="absolute right-0 top-9 z-20 w-56 rounded-lg border border-black/[0.08] bg-white p-2 shadow-lg dark:border-border-light dark:bg-surface-secondary"
            >
              <PaneZoomBar
                label={paneZoom.label}
                zoomIn={paneZoom.zoomIn}
                zoomOut={paneZoom.zoomOut}
                reset={paneZoom.reset}
              />
            </div>
          ) : null}
          {onClose ? (
            <button
              type="button"
              className="rounded-md p-1.5 text-[#8c8c8c] hover:bg-black/[0.04]"
              aria-label="收起结果区"
              data-testid="result-panel-close"
              onClick={onClose}
            >
              <PicoIcon name="panel" size="sm" />
            </button>
          ) : null}
        </div>
      </div>

      {/* Body */}
      <div className="flex min-h-0 flex-1 flex-col">
        {artifactError || websiteError ? (
          <p
            className="border-b border-red-100 bg-red-50 px-3 py-2 text-[11.5px] text-red-700"
            role="alert"
            data-testid="artifact-action-error"
          >
            {artifactError || websiteError}
          </p>
        ) : null}
        {previewActive && view !== 'web' ? (
          <div
            className="flex min-h-0 flex-1 flex-col"
            data-testid="artifact-pane-preview"
            data-kind={
              previewImage !== null
                ? 'image'
                : previewPdf !== null
                  ? 'pdf'
                  : officePreview || previewOffice !== null
                    ? 'office'
                    : previewHtml !== null
                      ? 'html'
                      : 'text'
            }
          >
            <div className="flex items-center justify-between gap-2 border-b border-black/[0.06] px-2.5 py-1.5">
              <p className="truncate text-[12px] font-medium text-[#3d3d3d]">{previewTitle}</p>
              <div className="flex shrink-0 items-center gap-2">
                {previewArtifact &&
                (previewArtifact.url ||
                  previewArtifact.picoArtifact ||
                  previewArtifact.body !== undefined) ? (
                  <button
                    type="button"
                    data-testid="artifact-download-button"
                    className="text-[11px] font-medium text-[#3d3d3d] underline"
                    aria-label={`下载${previewArtifact.name}`}
                    onClick={() => void downloadArtifact(previewArtifact)}
                    disabled={artifactAction !== null}
                  >
                    下载
                  </button>
                ) : null}
                <button
                  type="button"
                  className="text-[11px] text-[#6b6b6b] underline"
                  onClick={() => {
                    explicitPreviewRef.current = false;
                    clearFilePreview();
                  }}
                >
                  关闭预览
                </button>
              </div>
            </div>
            {previewHtml !== null ? (
              <>
                <p className="border-b border-black/[0.04] px-2.5 py-1 text-[10px] text-[#8c8c8c]">
                  {officePreview
                    ? '内容框预览：只渲染页面/幻灯片，不是完整 Word/PPT 窗 · '
                    : '隔离网页：脚本不出本框；铺满结果区 · '}
                  {paneZoom.label}
                </p>
                <div
                  className={cn(
                    'relative min-h-0 flex-1 overflow-auto',
                    officePreview ? 'bg-[#ececec]' : 'bg-white',
                  )}
                  data-testid={officePreview ? 'artifact-office-stage' : 'artifact-html-stage'}
                  data-zoom={paneZoom.label}
                  onWheel={paneZoom.onWheel}
                >
                  <div
                    style={{
                      width: `${paneZoom.zoom * 100}%`,
                      height: `${paneZoom.zoom * 100}%`,
                      minHeight: '100%',
                    }}
                  >
                    <iframe
                      title={previewTitle || (officePreview ? 'Office 内容框' : 'HTML 预览')}
                      sandbox={officePreview ? '' : 'allow-scripts'}
                      referrerPolicy="no-referrer"
                      srcDoc={previewHtml}
                      style={{
                        width: `${100 / paneZoom.zoom}%`,
                        height: `${100 / paneZoom.zoom}%`,
                        transform: `scale(${paneZoom.zoom})`,
                        transformOrigin: 'top left',
                      }}
                      className="min-h-full border-0 bg-transparent"
                      data-testid={officePreview ? 'artifact-office-iframe' : 'artifact-html-iframe'}
                    />
                  </div>
                </div>
              </>
            ) : null}
            {previewPdf !== null ? (
              <>
                <p className="border-b border-black/[0.04] px-2.5 py-1 text-[10px] text-[#8c8c8c]">
                  安全预览：内建阅读器 · 不执行文档脚本；铺满结果区
                </p>
                <div className="min-h-0 flex-1 bg-white" data-testid="artifact-pdf-stage">
                  <embed
                    src={previewPdf}
                    type="application/pdf"
                    title={previewTitle || 'PDF 安全预览'}
                    className="h-full w-full border-0"
                    data-testid="artifact-pdf-embed"
                  />
                </div>
              </>
            ) : null}
            {previewImage !== null ? (
              <div
                className="flex min-h-0 flex-1 items-center justify-center overflow-auto bg-[#ececec]"
                data-testid="artifact-image-stage"
                data-zoom={paneZoom.label}
                onWheel={paneZoom.onWheel}
              >
                <img
                  src={previewImage}
                  alt={previewTitle || '图片预览'}
                  style={{
                    width: paneZoom.zoom === 1 ? 'auto' : `${paneZoom.zoom * 100}%`,
                    maxWidth: paneZoom.zoom === 1 ? '100%' : 'none',
                    maxHeight: paneZoom.zoom === 1 ? '100%' : 'none',
                  }}
                  className="block h-auto bg-white object-contain shadow-[0_8px_28px_rgba(0,0,0,0.08)]"
                  data-testid="artifact-image"
                />
              </div>
            ) : null}
            {previewText !== null ? (
              <pre
                className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words bg-[#fafafa] p-3 text-[12px] leading-relaxed text-[#1a1a1a] dark:bg-surface-tertiary dark:text-text-primary"
                data-testid="artifact-inline-preview"
              >
                {previewText}
              </pre>
            ) : null}
            {previewOffice !== null ? (
              <div
                className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 px-6 text-center"
                data-testid="artifact-office-download"
              >
                <PicoIcon name="file" className="text-[#9a9a9a]" />
                <p className="text-[13px] font-medium text-[#3d3d3d]">{previewTitle}</p>
                <p className="max-w-[16rem] text-[12px] leading-relaxed text-[#6b6b6b]">
                  {previewOffice}
                </p>
              </div>
            ) : null}
          </div>
        ) : (
        <>
        {!sandboxSession && (
          <div className="min-h-0 flex-1 overflow-y-auto p-2.5">
            {taskTitle || runStatusLabel || processHint ? (
              <div
                className={cn(
                  'mb-3 rounded-lg px-3 py-2',
                  run?.status === 'failed'
                    ? 'bg-[#fdeeee] dark:bg-red-950/30'
                    : run?.status === 'succeeded'
                      ? 'bg-[#eef7ee] dark:bg-emerald-950/20'
                      : run?.status === 'cancelled'
                        ? 'bg-[#f3f3f3] dark:bg-surface-tertiary'
                        : 'bg-[#f0f5ff] dark:bg-surface-tertiary',
                )}
                data-testid="result-status-banner"
              >
                <div className="flex items-start gap-2">
                  <div className="min-w-0 flex-1">
                    {taskTitle ? (
                      <p className="truncate text-[13px] font-medium">{taskTitle}</p>
                    ) : null}
                    {runStatusLabel ? (
                      <p
                        className={cn(
                          'mt-0.5 text-[12px]',
                          run?.status === 'failed'
                            ? 'text-[#9a3b3b]'
                            : run?.status === 'succeeded'
                              ? 'text-[#2d6a3e]'
                              : 'text-[#3d3d3d] dark:text-text-secondary',
                        )}
                      >
                        {runStatusLabel}
                      </p>
                    ) : null}
                    {processHint ? (
                      <p
                        className="mt-0.5 truncate text-[12px] text-[#3b6fd9]"
                        data-testid="result-process-hint"
                      >
                        {processHint}
                      </p>
                    ) : null}
                  </div>
                  {canRerun && onRerun ? (
                    <button
                      type="button"
                      className="inline-flex shrink-0 items-center gap-1 rounded-full border border-black/[0.08] bg-white px-2.5 py-1 text-[12px] font-medium text-[#3d3d3d] hover:bg-[#f3f3f3] disabled:cursor-not-allowed disabled:opacity-60 dark:bg-surface-secondary"
                      onClick={onRerun}
                      disabled={rerunning}
                      aria-busy={rerunning || undefined}
                      data-testid="result-panel-rerun"
                    >
                      <PicoIcon name="refresh" size="sm" />
                      {rerunning
                        ? '重新运行中'
                        : run?.status === 'failed'
                          ? '重新运行'
                          : '再跑一次'}
                    </button>
                  ) : null}
                </div>
              </div>
            ) : null}

            <MemoryStrip />
            <RunTimeline events={runEvents} run={run} />

            {artifacts.length === 0 ? (
              <div className="flex min-h-[240px] flex-col px-1 pt-2">
                <p className="mb-2 text-[12px] font-medium tracking-normal text-[#8c8c8c]">
                  可下载文件
                </p>
                {showFilesPreparingSpinner(runStatusLabel, isAskUserWaiting(run, runEvents)) ? (
                  <div className="flex flex-1 flex-col justify-center gap-3 rounded-xl border border-black/[0.06] bg-[#fafafa] px-5 py-10 dark:border-border-light dark:bg-surface-tertiary">
                    <RunLoadingIndicator
                      label="执行中，云端继续准备产物"
                      className="justify-center text-[13px] font-medium text-[#3d3d3d] dark:text-text-primary"
                    />
                    <div className="space-y-2" aria-hidden="true">
                      <div className="h-2.5 w-4/5 animate-pulse rounded bg-black/[0.07] dark:bg-white/10" />
                      <div className="h-2.5 w-full animate-pulse rounded bg-black/[0.05] dark:bg-white/[0.08]" />
                      <div className="h-2.5 w-2/3 animate-pulse rounded bg-black/[0.05] dark:bg-white/[0.08]" />
                    </div>
                  </div>
                ) : (
                  <div className="flex flex-1 flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-black/[0.08] bg-[#fafafa] px-4 py-10 text-[#9a9a9a] dark:border-border-light dark:bg-[color:var(--pico-surface-2)] dark:text-text-secondary">
                    <PicoIcon name="file" className="opacity-30" />
                    <p className="text-[13px] font-medium text-[#6b6b6b]">
                      {runStatusLabel?.startsWith('失败') || runStatusLabel?.startsWith('已停止')
                        ? '本次未产出文件'
                        : runStatusLabel?.startsWith('在等你选') ||
                            isAskUserWaiting(run, runEvents)
                          ? '还没有产物'
                          : '暂无产物'}
                    </p>
                    <p className="max-w-[15rem] text-center text-[11px] leading-relaxed text-[#b0b0b0]">
                      {runStatusLabel?.startsWith('失败')
                        ? '可点击上方「重新运行」再试；过程步骤见上方时间线'
                        : runStatusLabel?.startsWith('已停止')
                          ? '已停止。需要结果时可重新发起任务'
                          : runStatusLabel?.startsWith('在等你选') ||
                              isAskUserWaiting(run, runEvents)
                            ? '点主栏选项继续。这时不是在准备文件。'
                            : '任务完成后，文件产物会列在这里供打开/下载'}
                    </p>
                  </div>
                )}
              </div>
            ) : (
              <ul className="space-y-2" data-testid="human-delivery-chips">
                <li className="list-none px-0.5 pb-1">
                  <p className="text-[12px] font-semibold text-[#1a1a1a] dark:text-text-primary">
                    可下载文件（{artifacts.length}）
                  </p>
                  <p className="text-[11px] leading-relaxed text-[#8c8c8c]">
                    点「打开」在结果区看内容框（图/网页铺满；Word/PPT 只渲页面）。完整文件请下载。
                  </p>
                  <PicoListBar
                    className="mt-2 mb-0"
                    sorts={ARTIFACT_SORTS}
                    sort={artifactControls.sort}
                    onToggleSort={artifactControls.toggleSort}
                    choices={artifactControls.choices}
                    selected={artifactControls.selected}
                    onToggleFilter={artifactControls.toggleFilter}
                    onClearFilters={artifactControls.clearFilters}
                    query={artifactControls.query}
                    onQueryChange={artifactControls.setQuery}
                    searchPlaceholder="搜索文件名或类型…"
                  />
                </li>
                {artifactControls.visibleRows.length === 0 ? (
                  <li className="list-none">
                    <PicoFilterEmpty onClear={artifactControls.clearFilters} />
                  </li>
                ) : (
                  artifactControls.visibleRows.map((a) => (
                  <li
                    key={a.id}
                    className="flex items-center gap-2 rounded-lg border border-black/[0.06] bg-white px-2.5 py-1.5 shadow-[0_1px_2px_rgba(0,0,0,0.03)] dark:border-border-light dark:bg-surface-secondary"
                    data-testid="human-delivery-chip"
                  >
                    <FileGlyph kind={a.kind} />
                    <div className="min-w-0 flex-1">
                      <p
                        className="truncate text-[13px] font-medium text-[#1a1a1a] dark:text-text-primary"
                        title={a.name}
                      >
                        {a.name}
                      </p>
                      <p className="truncate text-[11px] text-[#9a9a9a]" title={a.kindLabel}>
                        {a.kindLabel} · {a.sizeLabel}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        data-testid="artifact-open-button"
                        className="h-9 rounded-lg border border-black/[0.08] bg-white px-3 text-[12px] font-medium text-[#3d3d3d] hover:bg-[#f7f7f7] disabled:cursor-not-allowed disabled:opacity-60 dark:border-border-light dark:bg-surface-secondary dark:text-text-primary"
                        onClick={() => void openArtifact(a, 'manual')}
                        disabled={artifactAction !== null}
                        aria-busy={
                          artifactAction?.id === a.id && artifactAction.type === 'open'
                            ? true
                            : undefined
                        }
                      >
                        {artifactAction?.id === a.id && artifactAction.type === 'open'
                          ? '打开中'
                          : '打开'}
                      </button>
                      {a.url || a.picoArtifact || a.body !== undefined ? (
                        <button
                          type="button"
                          data-testid="artifact-download-button"
                          className="inline-flex h-9 items-center gap-1 rounded-lg bg-[#1a1a1a] px-3 text-[12px] font-semibold text-white hover:bg-black disabled:cursor-not-allowed disabled:opacity-60 dark:bg-white dark:text-[#1a1a1a]"
                          onClick={() => void downloadArtifact(a)}
                          disabled={artifactAction !== null}
                          aria-label={`下载${a.name}`}
                          title="下载到本地（路径 /api/pico/v1/artifacts/{id}/content?download=true）"
                          aria-busy={
                            artifactAction?.id === a.id && artifactAction.type === 'download'
                              ? true
                              : undefined
                          }
                        >
                          {artifactAction?.id === a.id && artifactAction.type === 'download' ? (
                            <PicoIcon name="refresh" size="sm" className="animate-spin" />
                          ) : (
                            <PicoIcon name="file" size="sm" />
                          )}
                          下载
                        </button>
                      ) : null}
                    </div>
                  </li>
                  ))
                )}
              </ul>
            )}
          </div>
        )}

        {view === 'web' && (sandboxSession || artifacts.length === 0) && (
          <div className="flex min-h-0 flex-1 flex-col">
            {sandboxSession ? (
              <SandboxWebPane
                key={sandboxSession.sessionId}
                sessionId={sandboxSession.sessionId}
                initialUrl={sandboxSession.url}
                initialTitle={sandboxSession.title}
                humanCopy={sandboxSession.humanCopy}
                kind={sandboxSession.kind}
                zoom={paneZoom.zoom}
                onWheelZoom={paneZoom.onWheel}
                aiBusy={aiBusy}
                onTakeOver={onTakeOver}
                handBack={
                  !aiBusy && ledgerSandbox?.sessionId === sandboxSession.sessionId
                    ? handBack
                    : null
                }
                onZoomIn={paneZoom.zoomIn}
                onZoomOut={paneZoom.zoomOut}
                onZoomReset={paneZoom.reset}
                onDestroyed={() => {
                  openedWebsiteRef.current = null;
                }}
                onReopen={({ url, kind }) => {
                  openedWebsiteRef.current = null;
                  if (url && /^https?:\/\//i.test(url)) {
                    void openWebsiteInPane(url);
                    return;
                  }
                  if (kind && kind !== 'browser' && kind !== 'files') {
                    void openOfficeInPane(
                      { kind: kind as OfficeOpenIntent['kind'], filename: sandboxSession.title },
                      'manual',
                    );
                    return;
                  }
                  if (url) {
                    void openWebsiteInPane(url);
                  }
                }}
                onOpenOfficeFile={(filename) => {
                  const match = artifacts.find((item) => item.name === filename);
                  if (match) {
                    void openArtifact(match, 'manual');
                    return;
                  }
                  // The conversation/run layout effect and every new preview invalidate this lookup.
                  explicitPreviewRef.current = true;
                  const requestId = ++openRequestIdRef.current;
                  void (async () => {
                    try {
                      const meta = await openPicoSandboxDocument({ filename });
                      if (requestId !== openRequestIdRef.current) return;
                      const aid = String(meta.artifact_id || '').trim();
                      if (!aid) {
                        explicitPreviewRef.current = false;
                        setWebsiteError('没有可打开的文件。请先生成或上传，再点结果区打开。');
                        return;
                      }
                      await openArtifact({
                        id: aid,
                        name: String(meta.filename || meta.title || filename),
                        kindLabel: String(meta.kind || 'office'),
                        sizeLabel: '—',
                        kind: 'file',
                        picoArtifact: true,
                        contentEncoding: 'base64',
                      }, 'manual');
                    } catch {
                      if (requestId === openRequestIdRef.current) {
                        explicitPreviewRef.current = false;
                        setWebsiteError('打开文档失败，请稍后重试');
                      }
                    }
                  })();
                }}
              />
            ) : (
              <div
                className="flex min-h-[240px] flex-1 flex-col items-center justify-center gap-2 px-4 text-center text-[#9a9a9a]"
                data-testid="sandbox-empty"
              >
                <PicoIcon name="link" className="opacity-35" />
                <p className="text-[13px]">沙箱还没有打开窗口</p>
                <p className="max-w-[16rem] text-[11px] leading-relaxed">
                  对 Pico 说「打开 https://example.com」或「打开一份 Word」，右边会出现隔离网页或页面/幻灯片内容框。
                </p>
              </div>
            )}
          </div>
        )}

        </>
        )}
      </div>
      {expanded ? expandedDock : null}
    </aside>
  );
}
