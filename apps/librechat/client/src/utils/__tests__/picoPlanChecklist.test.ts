import type { PicoRun, PicoRunEvent } from '~/data-provider/pico/api';
import { composeProcessHint } from '~/hooks/Pico/usePicoTaskLedger';
import { planBarLabel, planFromEvents, planStepLabel } from '~/utils/picoPlanChecklist';

const NAMES = Array.from({ length: 12 }, (_, i) => `步骤${i + 1}`);
const events = (...payloads: Record<string, unknown>[]): PicoRunEvent[] =>
  payloads.map((payload, seq) => ({ id: `e${seq}`, run_id: 'r1', seq, type: 'plan.progress', payload }));
const listed = {
  customType: 'plan-todo-list',
  text: `**Plan Steps (12):**\n\n${NAMES.map((name, i) => `${i + 1}. ☐ ${name}`).join('\n')}`,
};
const status = (done: number, total = 12) => ({ method: 'setStatus', text: `📋 ${done}/${total}` });
const widget = (done: number, keep = 12) => ({
  method: 'setWidget',
  text: NAMES.slice(0, keep).map((name, i) => `${i < done ? '☑' : '☐'} ${name}`).join('\n'),
});
const run = (value: string, extra = {}): PicoRun => ({ id: 'r1', task_id: 't1', status: value, ...extra });

describe('plan checklist (#1967)', () => {
  it('is null without a plan, and the strip then never says a total', () => {
    const plain = events().concat({ id: 't', run_id: 'r1', seq: 1, type: 'tool.call', payload: { tool: 'write' } });
    expect(planFromEvents(plain)).toBeNull();
    expect(composeProcessHint(run('running'), plain)).toContain('已做 1 步');
    expect(composeProcessHint(run('running'), plain)).not.toMatch(/共|%/);
  });

  it('lists every step before it starts, with no「第 n 步」yet', () => {
    const plan = planFromEvents(events(listed))!;
    expect(plan.steps.map((step) => step.text)).toEqual(NAMES);
    expect(plan.steps.every((step) => step.state === 'todo')).toBe(true);
    expect(planStepLabel(plan)).toBeNull();
    expect(planBarLabel(plan, run('running'), false)).toBe('计划 · 共 12 步');
  });

  it('follows the ticks: strip and bar say the same step', () => {
    const live = events(listed, status(0), widget(0), status(2), widget(2));
    const plan = planFromEvents(live)!;
    expect(plan.steps.slice(0, 4).map((step) => step.state)).toEqual(['done', 'done', 'doing', 'todo']);
    expect(planBarLabel(plan, run('running'), false)).toBe('计划 · 第 3 步 / 共 12 步');
    expect(composeProcessHint(run('running'), live)).toContain('云端继续中 · 第 3 步 / 共 12 步');
  });

  it('keeps the progress when Pi delivers the list after the first ticks', () => {
    const go = { customType: 'plan-mode-execute', text: 'Execute the plan.' };
    const label = (...rest: Record<string, unknown>[]) => planStepLabel(planFromEvents(events(status(0), widget(0), go, ...rest)));
    expect(label(listed)).toBe('第 1 步 / 共 12 步');
    expect(label(status(1), widget(1), listed)).toBe('第 2 步 / 共 12 步');
    expect(label(status(12), widget(12), listed)).toBe('12 步全部完成');
  });

  it('keeps steps past the 8 lines old runs were cut to', () => {
    const cut = { ...widget(9, 8), text: widget(9, 8).text.slice(0, -1) };
    for (const plan of [planFromEvents(events(listed, status(9), cut)), planFromEvents(events(status(9), cut, listed))]) {
      expect(planStepLabel(plan)).toBe('第 10 步 / 共 12 步');
      expect(plan!.steps[11]).toEqual({ text: '步骤12', state: 'todo' });
    }
  });

  it('needs no list after a「继续」, and takes the total from the count when only 8 lines are there', () => {
    const label = (done: number, end = 'running') =>
      planBarLabel(planFromEvents(events(status(done), widget(done, 8)))!, run(end), false);
    expect(label(0)).toBe('计划 · 第 1 步 / 共 12 步');
    expect(label(8)).toBe('计划 · 第 9 步 / 共 12 步');
    expect(label(10, 'failed')).toBe('计划 · 停在第 11 步 / 共 12 步');
    expect(label(10, 'succeeded')).toBe('计划 · 共 12 步，打勾 10 步');
    expect(label(12)).toBe('计划 · 12 步全部完成');
  });

  it('drops the old steps when the plan is rewritten', () => {
    const plan = planFromEvents(events(listed, status(4), widget(4), { ...listed, text: '1. ☐ 新步骤' }))!;
    expect(plan.steps).toEqual([{ text: '新步骤', state: 'todo' }]);
    const shorter = planFromEvents(events(listed, status(0, 1), { method: 'setWidget', text: '☐ 新步骤' }))!;
    expect(shorter.steps).toEqual([{ text: '新步骤', state: 'doing' }]);
  });

  it('says how the run ended', () => {
    const half = planFromEvents(events(listed, status(3), widget(3)))!;
    expect(planBarLabel(half, run('failed'), false)).toBe('计划 · 停在第 4 步 / 共 12 步');
    expect(planBarLabel(half, run('cancelled'), false)).toBe('计划 · 停在第 4 步 / 共 12 步');
    expect(planBarLabel(half, run('succeeded', { cancel_requested: true }), false)).toContain('停在');
    expect(planBarLabel(half, run('succeeded'), true)).toContain('停在');
    expect(planBarLabel(half, run('succeeded'), false)).toBe('计划 · 共 12 步，打勾 3 步');
    const all = planFromEvents(events(listed, status(11), widget(11), { customType: 'plan-complete', text: '~~x~~' }))!;
    expect(planBarLabel(all, run('succeeded'), false)).toBe('计划 · 12 步全部完成');
    expect(all.steps.every((step) => step.state === 'done')).toBe(true);
  });
});
