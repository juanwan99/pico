/**
 * The plan of one run, rebuilt from its `plan.progress` ledger events (#1967).
 * Only a run that turned on 「先计划」 has them; everything else returns null and
 * the UI never invents a total. Formats and order come from the vendored plan-mode
 * extension: `setStatus` "📋 完成数/总数", then `setWidget` "☑ / ☐ 步骤" lines; the
 * `plan-todo-list` ("1. ☐ 步骤") is queued by Pi and lands after the first ticks.
 */
import type { PicoRun, PicoRunEvent } from '~/data-provider/pico/api';

type Step = { text: string; done: boolean };
export type PicoPlanStep = { text: string; state: 'done' | 'doing' | 'todo' };
export type PicoPlan = {
  steps: PicoPlanStep[];
  /** false while the plan is only listed and nobody has started it. */
  started: boolean;
};

const STEP_LINE = /^\s*(?:\d+\.\s*)?([☐☑])\s*(.+)$/;
const COUNT = /📋\s*(\d+)\/\d+/;

function stepLines(text: string): Step[] {
  return text.split('\n').flatMap((line) => {
    const match = STEP_LINE.exec(line);
    return match ? [{ text: match[2].trim(), done: match[1] === '☑' }] : [];
  });
}

/** Widget ticks on the full list; null when it is another plan. Old runs cut the widget to 8 lines / 400 characters. */
function tick(full: Step[], ticked: Step[]): Step[] | null {
  const same = ticked.length <= full.length && ticked.every((step, i) => full[i].text.startsWith(step.text));
  return same ? full.map(({ text }, i) => ({ text, done: ticked[i]?.done ?? false })) : null;
}

export function planFromEvents(events: PicoRunEvent[]): PicoPlan | null {
  let steps: Step[] = [];
  let done = 0;
  let started = false;
  for (const { type, payload } of events) {
    if (type !== 'plan.progress') {
      continue;
    }
    const text = String(payload.text ?? '');
    if (payload.customType === 'plan-todo-list') {
      const listed = stepLines(text);
      const merged = tick(listed, steps);
      if (!merged) {
        done = 0;
        started = false;
      }
      steps = merged ?? listed;
    } else if (payload.customType === 'plan-complete') {
      done = steps.length;
    } else if (payload.method === 'setStatus') {
      const count = COUNT.exec(text);
      if (count) {
        done = Number(count[1]);
        started = true;
      }
    } else if (payload.method === 'setWidget') {
      const lines = stepLines(text);
      steps = tick(steps, lines) ?? lines;
    }
  }
  if (!steps.length) {
    return null;
  }
  // Ticks past the cut widget are only in the count.
  let hidden = done - steps.filter((step) => step.done).length;
  const ticked = steps.map((step) => step.done || hidden-- > 0);
  const doing = started ? ticked.indexOf(false) : -1;
  return {
    steps: steps.map(({ text }, i) => ({ text, state: ticked[i] ? 'done' : i === doing ? 'doing' : 'todo' })),
    started,
  };
}

/** 「第 3 步 / 共 7 步」, or 「7 步全部完成」. null before the plan starts. */
export function planStepLabel(plan: PicoPlan | null): string | null {
  if (!plan?.started) {
    return null;
  }
  const at = plan.steps.findIndex((step) => step.state !== 'done');
  return at < 0 ? `${plan.steps.length} 步全部完成` : `第 ${at + 1} 步 / 共 ${plan.steps.length} 步`;
}

export const planEnded = (run: PicoRun | null) => ['succeeded', 'failed', 'cancelled'].includes(run?.status ?? '');

/** Folded line of the plan bar, live and after the run has ended. */
export function planBarLabel(plan: PicoPlan, run: PicoRun | null, paused: boolean): string {
  const step = planStepLabel(plan);
  const ticked = plan.steps.filter(({ state }) => state === 'done').length;
  if (!step) {
    return `计划 · 共 ${plan.steps.length} 步`;
  }
  if (!planEnded(run) || ticked === plan.steps.length) {
    return `计划 · ${step}`;
  }
  // A finished answer can leave steps unticked: say what is ticked, not「停在」.
  return run?.status === 'succeeded' && !run.cancel_requested && !paused
    ? `计划 · 共 ${plan.steps.length} 步，打勾 ${ticked} 步`
    : `计划 · 停在${step}`;
}
