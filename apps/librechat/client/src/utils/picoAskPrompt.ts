import type { PicoRun, PicoRunEvent } from '~/data-provider/pico/api';

const ACTIVE_RUN = new Set(['queued', 'preparing', 'running']);

/** Only a timeout leaves the latest multiple-choice prompt answerable. */
function openAsk(events: PicoRunEvent[] | null | undefined) {
  let late = false;
  if (!events) {
    return null;
  }
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const event = events[i];
    if (event.type === 'ui.prompt.end') {
      if (event.payload?.pending !== true) {
        return null;
      }
      late = true;
    }
    if (event.type === 'ui.prompt.begin' && askOptionLabels(event.payload).length >= 2) {
      return { event, late };
    }
  }
  return null;
}

export function liveAskEvent(events: PicoRunEvent[] | null | undefined): PicoRunEvent | null {
  const ask = openAsk(events);
  return ask && !ask.late ? ask.event : null;
}

export function lateAskEvent(events: PicoRunEvent[] | null | undefined): PicoRunEvent | null {
  const ask = openAsk(events);
  return ask?.late ? ask.event : null;
}

export function askOptionLabels(payload: Record<string, unknown> | undefined): string[] {
  const raw = payload?.options;
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw
    .filter((item): item is string => typeof item === 'string' && Boolean(item.trim()))
    .map((item) => item.trim())
    .slice(0, 6);
}

export function askQuestionText(payload: Record<string, unknown> | undefined): string {
  const text = payload?.text;
  if (typeof text === 'string' && text.trim()) {
    return text.trim();
  }
  return '在等你选';
}

export function liveAskForRun(
  run: PicoRun | null | undefined,
  events: PicoRunEvent[] | null | undefined,
): { question: string; options: string[]; eventId: string; late?: boolean } | null {
  if (!run?.id || !ACTIVE_RUN.has(String(run.status || ''))) {
    return null;
  }
  const ask = openAsk(events);
  if (!ask) {
    return null;
  }
  const { event, late } = ask;
  return {
    question: askQuestionText(event.payload),
    options: askOptionLabels(event.payload),
    eventId: String(event.id || `seq-${event.seq}`),
    ...(late && { late }),
  };
}

/** Parked on ask_user: the run is still `running`, but the model is not generating. */
export function isAskUserWaiting(
  run: PicoRun | null | undefined,
  events: PicoRunEvent[] | null | undefined,
): boolean {
  return Boolean(run?.id && ACTIVE_RUN.has(String(run.status || '')) && liveAskEvent(events));
}
