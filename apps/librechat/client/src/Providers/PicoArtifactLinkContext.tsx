import { createContext, useContext, useMemo, type ReactNode } from 'react';
import type { PicoArtifact } from '~/data-provider/pico/api';
import { stashPendingPreviewId } from '~/utils/picoOpenInPane';

// A script launched by its interpreter is a command, not a path. Spaces alone
// are normal in directory names, including the first one (`C++ 入门/`).
const SCRIPT_RUNNER = /^(?:python3?|node|deno|bun|tsx|bash|sh|zsh|ruby|perl|php|Rscript)\s/;

function findArtifact(text: string, byFilename: ReadonlyMap<string, PicoArtifact>) {
  const name = text.trim();
  const exact = byFilename.get(name.toLowerCase());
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
      byFilename.has(part.toLowerCase()) ||
      (i === 0 && (SCRIPT_RUNNER.test(part) || /^(?:请查看|已生成)\s|：/.test(part))) ||
      // A preceding filename can be absent from this conversation.
      /[^.]\.[a-z][a-z0-9]*$/i.test(part),
  );
  if (invalidPath) {
    return null;
  }
  return byFilename.get(filename.toLowerCase()) ?? null;
}

export type PicoArtifactLinkContextValue = {
  byFilename: ReadonlyMap<string, PicoArtifact>;
  findArtifact: (text: string) => PicoArtifact | null;
  openArtifact: (artifactId: string) => void;
};

export const PicoArtifactLinkContext = createContext<PicoArtifactLinkContextValue | null>(null);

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
