import { createContext, useContext, useMemo, type ReactNode } from 'react';
import type { PicoArtifact } from '~/data-provider/pico/api';
import { stashPendingPreviewId } from '~/utils/picoOpenInPane';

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
    (part, i) =>
      (i > 0 && !part) ||
      byFilename.has(part) ||
      // A command or description before the workspace path is not part of its name.
      (i === 0 && /[\s：](?:outputs|\.{1,2})$/.test(part)) ||
      // A preceding filename can be absent from this conversation.
      /[^.]\.[a-z][a-z0-9]*$/.test(part),
  );
  if (invalidPath) {
    return null;
  }
  return byFilename.get(filename) ?? null;
}

export type PicoArtifactLinkContextValue = {
  byFilename: ReadonlyMap<string, PicoArtifact>;
  findArtifact: (text: string) => PicoArtifact | null;
  openArtifact: (artifactId: string) => void;
};

const PicoArtifactLinkContext = createContext<PicoArtifactLinkContextValue | null>(null);

export function usePicoArtifactLinkContext(): PicoArtifactLinkContextValue | null {
  return useContext(PicoArtifactLinkContext);
}

export function PicoArtifactLinkProvider({
  byFilename,
  onOpenResultPanel,
  children,
}: {
  byFilename: PicoArtifactLinkContextValue['byFilename'];
  onOpenResultPanel?: () => void;
  children: ReactNode;
}) {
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
