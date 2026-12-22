import { useEffect, useState } from 'react';
import { Loader2 } from 'lucide-react';
import clsx from 'clsx';
import { humanDuration } from '~/utils/picoDuration';

export default function RunLoadingIndicator({
  label = '等待回复',
  elapsedStartAtMs,
  className,
  spin = true,
}: {
  label?: string;
  /**
   * Local-clock instant the run started, server-clock corrected (#1967).
   * When set, the capsule walks its own "已用 …" clock instead of `label`;
   * it ticks itself so the rest of the page does not re-render every second.
   */
  elapsedStartAtMs?: number | null;
  className?: string;
  spin?: boolean;
}) {
  const [, forceTick] = useState(0);
  useEffect(() => {
    if (elapsedStartAtMs == null) {
      return;
    }
    const id = window.setInterval(() => forceTick((n) => n + 1), 1000);
    return () => window.clearInterval(id);
  }, [elapsedStartAtMs]);

  const elapsedText =
    elapsedStartAtMs == null ? null : `已用 ${humanDuration((Date.now() - elapsedStartAtMs) / 1000)}`;

  return (
    <span
      role="status"
      aria-live="polite"
      className={clsx('inline-flex items-center gap-1.5', className)}
    >
      {spin ? (
        <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" aria-hidden="true" />
      ) : null}
      {elapsedText != null ? (
        <>
          {/* Screen readers hear a fixed "处理中", not a number that changes every second. */}
          <span aria-hidden="true">{elapsedText}</span>
          <span className="sr-only">处理中</span>
        </>
      ) : (
        label
      )}
    </span>
  );
}
