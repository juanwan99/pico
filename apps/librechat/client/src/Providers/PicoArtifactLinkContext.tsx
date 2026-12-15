import { createContext, useContext, useMemo, type ReactNode } from 'react';
import type { PicoArtifact } from '~/data-provider/pico/api';
import {
  isBookkeepingArtifact,
  isDerivedArtifact,
  latestArtifactsByFilename,
} from '~/utils/picoLatestArtifacts';
import { stashPendingPreviewId } from '~/utils/picoOpenInPane';

const FILE_LIKE_EXT =
  /\.(?:docx?|pptx?|xlsx?|pdf|md|txt|csv|json|ya?ml|html?|png|jpe?g|gif|webp|zip)$/i;

function isLinkableArtifact(artifact: PicoArtifact): boolean {
  if (!artifact?.id) {
    return false;
  }
  if (isDerivedArtifact(artifact)) {
    return false;
  }
  if (artifact.kind === 'plan') {
    return false;
  }
  const title = (artifact.user_label || artifact.title || '').trim();
  if (!title) {
    return false;
  }
  return !isBookkeepingArtifact(artifact);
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

/** 仅整段是单个文件名或单个路径时返回可比对的名字；列表文本不匹配。 */
export function artifactLinkLookupName(value: string): string {
  const trimmed = String(value ?? '').trim();
  if (!trimmed || /[\r\n,，、;；]/.test(trimmed)) {
    return '';
  }
  if (/\s[\\/]|[\\/]\s/.test(trimmed)) {
    return '';
  }
  if (/[\\/]/.test(trimmed)) {
    const segments = trimmed.split(/[\\/]/);
    if (segments.some((segment) => !segment.trim())) {
      return '';
    }
    if (
      segments
        .slice(0, -1)
        .some((segment) => FILE_LIKE_EXT.test(segment.trim()))
    ) {
      return '';
    }
  }
  return normalizeArtifactLinkName(trimmed);
}

export type PicoArtifactLinkContextValue = {
  byFilename: Map<string, PicoArtifact>;
  findArtifact: (text: string) => PicoArtifact | null;
  openArtifact: (artifactId: string) => void;
};

const PicoArtifactLinkContext = createContext<PicoArtifactLinkContextValue | null>(null);

export function usePicoArtifactLinkContext(): PicoArtifactLinkContextValue | null {
  return useContext(PicoArtifactLinkContext);
}

export function PicoArtifactLinkProvider({
  artifacts,
  onOpenResultPanel,
  children,
}: {
  artifacts?: PicoArtifact[] | null;
  onOpenResultPanel?: () => void;
  children: ReactNode;
}) {
  const byFilename = useMemo(() => {
    const latest = latestArtifactsByFilename(
      (artifacts ?? []).filter((artifact) => isLinkableArtifact(artifact)),
    );
    const map = new Map<string, PicoArtifact>();
    for (const artifact of latest) {
      const key = normalizeArtifactLinkName(artifact.user_label || artifact.title || '');
      if (key && !map.has(key)) {
        map.set(key, artifact);
      }
    }
    return map;
  }, [artifacts]);

  const value = useMemo<PicoArtifactLinkContextValue>(
    () => ({
      byFilename,
      findArtifact: (text: string) => {
        const key = artifactLinkLookupName(text);
        return key ? byFilename.get(key) ?? null : null;
      },
      openArtifact: (artifactId: string) => {
        if (!artifactId) {
          return;
        }
        stashPendingPreviewId(artifactId);
        onOpenResultPanel?.();
      },
    }),
    [byFilename, onOpenResultPanel],
  );

  return (
    <PicoArtifactLinkContext.Provider value={value}>
      {children}
    </PicoArtifactLinkContext.Provider>
  );
}
