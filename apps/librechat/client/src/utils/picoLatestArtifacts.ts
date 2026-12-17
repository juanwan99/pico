import type { PicoArtifact } from '~/data-provider/pico/api';

/** Newest-first list: keep the first chip per filename. Observe loops must not stack identical names. */
export function artifactsForRun<T extends { run_id?: string | null }>(
  items: T[] | null | undefined,
  runId?: string | null,
): T[] {
  if (!items?.length) {
    return [];
  }
  const want = (runId || '').trim();
  if (!want) {
    return [...items];
  }
  const scoped = items.filter((item) => (item.run_id || '').trim() === want);
  if (scoped.length) {
    return scoped;
  }
  const anyRun = items.some((item) => (item.run_id || '').trim());
  return anyRun ? [] : [...items];
}

export function latestArtifactsByFilename<
  T extends { id: string; title?: string; user_label?: string },
>(items: T[] | null | undefined): T[] {
  if (!items?.length) {
    return [];
  }
  const seen = new Set<string>();
  const out: T[] = [];
  for (const item of items) {
    const name = (item.user_label || item.title || '').trim().toLowerCase();
    const key = name || item.id;
    if (seen.has(key)) {
      continue;
    }
    seen.add(key);
    out.push(item);
  }
  return out;
}

const BOOKKEEPING_TITLES = new Set(['回复摘要', 'summary', 'run summary']);
const DERIVED_ARTIFACT_KINDS = new Set(['kb_text', 'edu_excerpt']);

/** Shared ledger bookkeeping predicate: summary docs never count as deliverables. */
export function isBookkeepingArtifact(
  artifact:
    | { kind?: string | null; title?: string | null; user_label?: string | null }
    | null
    | undefined,
): boolean {
  if (!artifact) {
    return false;
  }
  const title = (artifact.user_label || artifact.title || '').trim();
  if (artifact.kind === 'doc' && title === '回复摘要') {
    return true;
  }
  return BOOKKEEPING_TITLES.has(title) || BOOKKEEPING_TITLES.has(title.toLowerCase());
}

/** Extraction/summary sidecars of an uploaded file; the original artifact stays deliverable. */
export function isDerivedArtifact(
  artifact: { kind?: string | null } | null | undefined,
): boolean {
  return Boolean(artifact?.kind && DERIVED_ARTIFACT_KINDS.has(artifact.kind));
}

/** 去首尾空格、不分大小写；带路径时只比最后一段。 */
export function normalizeArtifactLinkName(value: string): string {
  const trimmed = String(value ?? '').trim();
  if (!trimmed) {
    return '';
  }
  const base = trimmed.split(/[\\/]/).pop() ?? '';
  return base.trim().toLowerCase();
}

export function latestOriginals(items: PicoArtifact[]) {
  return latestArtifactsByFilename(items.filter((item) => !isDerivedArtifact(item)));
}

export type ArtifactLinkHistory = {
  files: PicoArtifact[];
  selectedAt: ReadonlyMap<string, string>;
};

export function conversationFiles(
  taskFiles: PicoArtifact[],
  conversation: PicoArtifact[] = [],
  previous?: ReadonlyMap<string, PicoArtifact>,
  history?: ArtifactLinkHistory,
) {
  // Keep the current task first for chips and counts. For reply links the
  // conversation endpoint orders revisions across tasks, including restores.
  const artifacts = latestArtifactsByFilename([...taskFiles, ...conversation]);
  // artifact_version_time() keeps the creation date intact when a version is reselected.
  const versionTime = (file: PicoArtifact) =>
    history?.selectedAt.get(file.id) ?? file.created_at ?? '';
  const extra = history?.files.length
    ? [...latestOriginals(taskFiles), ...history.files].sort((a, b) =>
        versionTime(b).localeCompare(versionTime(a)),
      )
    : taskFiles;
  const byFilename = artifactLinks([...conversation, ...extra], previous);
  return { artifacts, byFilename };
}

function artifactLinks(
  items: PicoArtifact[],
  previous?: ReadonlyMap<string, PicoArtifact>,
): ReadonlyMap<string, PicoArtifact> {
  const links = latestOriginals(items).filter(
    (item) => item.kind !== 'plan' && item.id && displayName(item) && !isBookkeepingArtifact(item),
  );
  const key = (item: PicoArtifact) => normalizeArtifactLinkName(displayName(item));
  // The same file version has an immutable ID. Polling may only enrich its metadata.
  if (
    previous?.size === links.length &&
    links.every((item) => previous.get(key(item))?.id === item.id)
  ) {
    return previous;
  }
  const byFilename = new Map<string, PicoArtifact>();
  for (const item of links) {
    const name = key(item);
    if (name && !byFilename.has(name)) {
      byFilename.set(name, item);
    }
  }
  return byFilename;
}

const OFFICE_EXT = /\.(pptx|docx|xlsx)$/i;
const IMAGE_EXT = /\.(png|jpe?g|gif|webp)$/i;
const OFFICE_KIND = /^(pptx|docx|xlsx)$/i;
const IMAGE_KIND = /^(png|jpe?g|gif|webp|image)$/i;

type NamedArtifact = {
  id: string;
  title?: string;
  user_label?: string;
  kind?: string;
};

function displayName(item: NamedArtifact): string {
  return (item.user_label || item.title || '').trim();
}

export function isOfficeDeliverable(item: NamedArtifact): boolean {
  const name = displayName(item);
  const kind = (item.kind || '').trim();
  return OFFICE_EXT.test(name) || OFFICE_KIND.test(kind);
}

export function isImageSidecar(item: NamedArtifact): boolean {
  const name = displayName(item);
  const kind = (item.kind || '').trim();
  return IMAGE_EXT.test(name) || IMAGE_KIND.test(kind);
}

/** Finished office file is the deliverable. Embedded cover/diagram images stay inside it. */
export function primaryDeliverables<T extends NamedArtifact>(
  items: T[] | null | undefined,
): T[] {
  const latest = latestArtifactsByFilename(items);
  if (!latest.some(isOfficeDeliverable)) {
    return latest;
  }
  return latest.filter((item) => !isImageSidecar(item));
}
