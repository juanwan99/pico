import { ErrorTypes, ViolationTypes } from 'librechat-data-provider';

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

// Both SSE data and the upstream error handler's text can carry JSON or plain text.
const parseErrorPayload = (data: string): unknown => {
  try {
    return JSON.parse(data);
  } catch {
    return data;
  }
};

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

    return data ? parseErrorPayload(data) : null;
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

const ERROR_CONNECTION_TEXT = 'Error connecting to server, try refreshing the page.';

/** LibreChat's errorHandler receives serialized objects, but extracted SSE error text. */
export function getStreamStartFailureText(errorData?: unknown): string {
  if (typeof errorData === 'string') {
    const payload = parseSSEErrorData(errorData);
    if (payload != null) {
      return getSSEErrorText(payload) ?? JSON.stringify(payload);
    }
    return errorData || ERROR_CONNECTION_TEXT;
  }
  return errorData ? JSON.stringify(errorData) : ERROR_CONNECTION_TEXT;
}

/** Pico: a failed stream start must never paint raw JSON into the bubble (#985). */
export const STREAM_START_FAILURE_TEXT = '这次回复没能开始。请再发一次；若持续，请刷新页面。';

export function picoStreamStartFailureText(errorData?: unknown): string {
  // A direct HTTP object has no embedded SSE denial, even if it has a known type.
  if (typeof errorData !== 'string') {
    return getSSEErrorText(errorData) ?? STREAM_START_FAILURE_TEXT;
  }
  // LibreChat encodes a missing response as its standard connection error.
  if (!errorData || errorData === ERROR_CONNECTION_TEXT) {
    return STREAM_START_FAILURE_TEXT;
  }
  const first = errorData.trimStart()[0];
  const payload =
    first === '{' || first === '['
      ? parseErrorPayload(errorData)
      : parseSSEErrorData(errorData) ?? errorData;
  const text = getSSEErrorText(payload);
  if (text != null) {
    return text;
  }
  // denyRequest puts a serialized denial in SSE text. The error component needs
  // the full payload to localize it and interpolate fields such as the rate limit.
  if (payload && typeof payload === 'object') {
    const { code, type } = payload as Record<string, unknown>;
    const key = code || type;
    if (
      Object.values<unknown>(ViolationTypes).includes(key) ||
      Object.values<unknown>(ErrorTypes).includes(key)
    ) {
      return JSON.stringify(payload);
    }
  }
  return STREAM_START_FAILURE_TEXT;
}
