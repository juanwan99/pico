/**
 * Folded plan of the current run, right above the composer (#1967). Shown only
 * when the run turned on 「先计划」; stays after the run ends until the next one.
 */
import { useId, useState } from 'react';
import { pauseCodeForRun } from '~/hooks/Pico/usePicoTaskLedger';
import type { PicoRun, PicoRunEvent } from '~/data-provider/pico/api';
import { planBarLabel, planEnded, planFromEvents, type PicoPlanStep } from '~/utils/picoPlanChecklist';

const MARK: Record<PicoPlanStep['state'], [string, string]> = {
  done: ['☑', '做完'],
  doing: ['▶', '正在做'],
  todo: ['☐', '没做'],
};

export default function PlanChecklistBar({
  run,
  events,
}: {
  run: PicoRun | null;
  events: PicoRunEvent[];
}) {
  const [open, setOpen] = useState(false);
  const listId = useId();
  const plan = planFromEvents(events);
  if (!plan) {
    return null;
  }
  return (
    <div
      className="mb-2 rounded-xl border border-black/[0.08] bg-white text-[13px] text-[color:var(--pico-ink)] dark:border-[color:var(--pico-line)] dark:bg-surface-secondary"
      data-testid="plan-checklist"
    >
      <button
        type="button"
        className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left font-medium"
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => setOpen((value) => !value)}
      >
        <span className="truncate">{planBarLabel(plan, run, pauseCodeForRun(run, events) != null)}</span>
        <span aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {/* ui-allow: 顺序例外（按 AI 定的先后排）agent-policy#365 */}
      <ol
        id={listId}
        hidden={!open}
        className="max-h-[30vh] overflow-y-auto border-t border-black/[0.06] px-3 py-2 dark:border-[color:var(--pico-line)]"
      >
        {plan.steps.map(({ text, state: live }, index) => {
          const state = live === 'doing' && planEnded(run) ? 'todo' : live; // nobody is on it any more
          return (
            <li key={index} className="flex gap-2 py-0.5" data-state={state}>
              <span role="img" aria-label={MARK[state][1]}>
                {MARK[state][0]}
              </span>
              <span className={state === 'doing' ? 'font-medium' : undefined}>{text}</span>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
