/** Split an SSE text buffer into `data:` JSON events + the unfinished tail (#1215). */
export function splitSseEvents<T>(buf: string): { events: T[]; rest: string } {
  const events: T[] = [];
  let rest = buf;
  let cut = rest.indexOf('\n\n');
  while (cut >= 0) {
    const block = rest.slice(0, cut);
    rest = rest.slice(cut + 2);
    if (block.startsWith('data: ')) {
      try {
        events.push(JSON.parse(block.slice(6)) as T);
      } catch {
        /* skip a torn event */
      }
    }
    cut = rest.indexOf('\n\n');
  }
  return { events, rest };
}

const parseSSEErrorData = (body: string): unknown | null => {
  const blocks = body.split(/\r?\n\r?\n/);
  for (const block of blocks) {
    const lines = block.split(/\r?\n/);
    const event = lines
      .find((line) => line.startsWith('event:'))
      ?.slice('event:'.length)
      .trim();
    if (event !== 'error') {
      continue;
    }

    const data = lines
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice('data:'.length).trimStart())
      .join('\n')
      .trim();

    if (!data) {
      return null;
    }

    try {
      return JSON.parse(data);
    } catch {
      return data;
    }
  }

  return null;
};

const getSSEErrorText = (payload: unknown): string | null => {
  if (typeof payload === 'string') {
    return payload;
  }

  if (payload == null || typeof payload !== 'object') {
    return null;
  }

  const record = payload as Record<string, unknown>;
  const text = record.text ?? record.message ?? record.error;
  return typeof text === 'string' && text.length > 0 ? text : null;
};

/** Pico: a failed stream start must never paint raw JSON into the bubble (#985). */
export const STREAM_START_FAILURE_TEXT = '这次回复没能开始。请再发一次；若持续，请刷新页面。';

export function picoStreamStartFailureText(errorData?: unknown): string {
  if (typeof errorData === 'string') {
    const sseErrorData = parseSSEErrorData(errorData);
    if (sseErrorData != null) {
      return getSSEErrorText(sseErrorData) ?? STREAM_START_FAILURE_TEXT;
    }

    return errorData || STREAM_START_FAILURE_TEXT;
  }

  return getSSEErrorText(errorData) ?? STREAM_START_FAILURE_TEXT;
}
