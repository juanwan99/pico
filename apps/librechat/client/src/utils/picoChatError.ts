/** Pico: never show bare English stream death in the main bubble (owner-visible). */
export function humanizeChatErrorText(raw: string): string {
  // The SDK prefixes the status, and LibreChat may also wrap the SDK message.
  const text = (raw || '')
    .trim()
    .replace(/^(?:An error occurred while processing the request: )?(?:403|502) (?=[\u4e00-\u9fff])/i, '');
  if (!text) {
    return '出了点问题，请刷新后再试。';
  }
  const low = text.toLowerCase();
  // LibreChat wraps agent failures as: "An error occurred while processing the request: terminated"
  if (
    low.includes('owner was lost') ||
    low.includes('api restart') ||
    low.includes('greenlet') ||
    /(^|[^a-z])terminated([^a-z]|$)/i.test(text) ||
    low.includes('processing the request: terminated')
  ) {
    return '本次回复中断，可能是服务维护、重启或连接断开。请刷新查看任务状态，需要的话再发一次。';
  }
  if (low.includes('econnreset') || low.includes('socket hang up') || low.includes('network error')) {
    return '网络中断，任务可能未跑完。请刷新查看侧栏状态，需要的话再发一次。';
  }
  if (
    low.includes('an error occurred while processing') ||
    (low.includes('403') && low.includes('status code')) ||
    low.includes('status code (no body)')
  ) {
    return '这次没完成。请再发一次。';
  }
  if (low.includes('something went wrong') && low.includes('error message we encountered')) {
    const m = text.match(/encountered:\s*(.+)$/i);
    const inner = (m?.[1] || '').trim();
    if (inner) {
      return humanizeChatErrorText(inner);
    }
  }
  if (low.includes('traceback') || text.length > 200) {
    return '服务暂时出错，请稍后重试。';
  }
  // Already Chinese human copy — pass through
  if (/[\u4e00-\u9fff]/.test(text) && !/something went wrong/i.test(text)) {
    return text.length > 240 ? `${text.slice(0, 240)}…` : text;
  }
  return `未能完成：${text.length > 160 ? `${text.slice(0, 160)}…` : text}`;
}

function errorDescription(value: unknown): string {
  if (typeof value === 'string') {
    return value;
  }
  if (value && typeof value === 'object' && typeof (value as { message?: unknown }).message === 'string') {
    return (value as { message: string }).message;
  }
  return '';
}

/** JSON without a known provider code — humanize message/info/error fields (#1627, #1799). */
export function humanizeUnknownJsonError(
  json: { message?: unknown; info?: unknown; error?: unknown },
  rawText: string,
): string {
  const parts = [...new Set([json.message, json.info, json.error].map(errorDescription))].filter(
    Boolean,
  );
  const text = parts.length ? parts.join(' ') : rawText;
  // Long descriptions are cut, not swapped for the generic copy.
  return humanizeChatErrorText(text.length > 200 ? `${text.slice(0, 199)}…` : text);
}
