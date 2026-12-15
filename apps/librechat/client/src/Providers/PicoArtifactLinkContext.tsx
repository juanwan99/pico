import { createContext, useContext, useMemo, type ReactNode } from 'react';
import type { PicoArtifact } from '~/data-provider/pico/api';
import {
  isBookkeepingArtifact,
  isDerivedArtifact,
  latestArtifactsByFilename,
} from '~/utils/picoLatestArtifacts';
import { stashPendingPreviewId } from '~/utils/picoOpenInPane';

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

function findArtifact(text: string, byFilename: ReadonlyMap<string, PicoArtifact>) {
  const name = text.trim().toLowerCase();
  const exact = byFilename.get(name);
  if (exact) {
    return exact;
  }
  if (!/[\\/]/.test(name) || /[\r\n]|\s[\\/]|[\\/]\s/.test(name)) {
    return null;
  }

  // 只检查目录部分，避免把命令或说明当作路径，文件名本身可以含空格和标点。
  const segments = name.split(/[\\/]/);
  const filename = segments.pop()!;
  const invalidPath = segments.some(
    (part, i) => (i > 0 && !part) || byFilename.has(part) || /[\s,，、;；：]/.test(part),
  );
  if (invalidPath) {
    return null;
  }
  return byFilename.get(filename) ?? null;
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
      findArtifact: (text) => findArtifact(text, byFilename),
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
