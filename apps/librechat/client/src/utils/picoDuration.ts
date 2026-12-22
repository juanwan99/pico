/**
 * Elapsed-time copy ("已用 …" / "用时 …") and naive-UTC timestamp parsing
 * shared by the task run bar and the ledger hook (#1967). Ledger timestamps
 * are UTC with the timezone stripped (`services/api/app/db.py` `_utcnow`);
 * `Date.parse` alone would read them in the browser's local zone.
 */

const NAIVE_UTC = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?$/;

/** Parse a ledger timestamp (naive UTC, or already zoned) to epoch millis. */
export function parseNaiveUtcMillis(value?: string | null): number | undefined {
  const millis = value ? Date.parse(value.replace(NAIVE_UTC, '$&Z')) : NaN;
  return Number.isNaN(millis) ? undefined : millis;
}

/**
 * "41 秒" / "12 分 3 秒" / "1 小时 30 分" / "2 小时". Drops the smaller unit
 * only when it is exactly zero (an exact hour never shows "0 分").
 */
export function humanDuration(totalSeconds: number): string {
  const total = Math.max(0, Math.round(totalSeconds));
  if (total < 60) {
    return `${total} 秒`;
  }
  if (total < 3600) {
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    return seconds === 0 ? `${minutes} 分` : `${minutes} 分 ${seconds} 秒`;
  }
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return minutes === 0 ? `${hours} 小时` : `${hours} 小时 ${minutes} 分`;
}
