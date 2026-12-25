import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { ASK_TIMEOUT_SEC, askTimeout, copy, options, prompt, steered } from './p-workbench-ask-late-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-ask-late-live.mjs', import.meta.url));
const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
const client = file => read('apps/librechat/client/src/' + file);
const orchestrator = file => read('services/orchestrator/pico_orchestrator/' + file);

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-ask-late-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  const args = login => ['--base-url', 'https://invalid.example', '--edu-login', login,
    '--edu-school', DRILL_SCHOOL_ID];
  for (const [login, env, error] of [['drill.t701', {}, /ACCEPT_PASSWORD_DRILL_T701/],
    ['teacher', { EDU_ACCEPT_PASSWORD: 'private-value' }, /演练校/]]) {
    const result = cli(args(login), env);
    assert.equal(result.status, 1);
    assert.match(result.stderr, error);
    assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
  }
});

test('daily and manual entries use the same drill command', () => {
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const lines = daily.filter(line => line.startsWith('p-workbench-ask-late-live · '));
  assert.equal(lines.length, 1);
  const [name, card, command] = lines[0].split(' · ');
  assert.equal(card, '#1606');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
});

test('card, task bar and step box copy, selectors and the real timeout match the product source', () => {
  const pins = {
    [client('components/Chat/PicoAskBar.tsx')]: [`'${copy.title}'`, `'${copy.lateTitle}'`, `'${copy.lateNote}'`,
      'data-testid="pico-ask-main"', 'data-testid="pico-ask-option"'],
    [client('components/Chat/TaskRunBar.tsx')]: ['data-testid="task-waiting-ask"', `\n            ${copy.waiting}\n`,
      'data-testid="task-process-hint"', 'data-testid="task-stop-button"'],
    [client('hooks/Pico/usePicoTaskLedger.ts')]: ["const cloud = '云端继续中';"],
    [client('components/Chat/Messages/PicoThinkingChain.tsx')]: ['data-testid="pico-thinking-chain-body"',
      '`▸ ${line}`'],
    [orchestrator('ask_user.py')]: [`ASK_TIMEOUT_SEC = ${ASK_TIMEOUT_SEC}.0`, `"text": "${copy.received}",`,
      '老师回答了你前面的问题「{begin.payload[\'text\']}」：{answer}。'],
    [orchestrator('true_pi/runtime.py')]: ['payload["ask_event_id"] = choice.event_id',
      'await emit("run.steer", payload)'],
    [read('services/api/app/main.py')]: ['return {"ok": True, "run_id": run_id, "late": True}'],
  };
  for (const [source, texts] of Object.entries(pins)) {
    for (const text of texts) assert.ok(source.includes(text), text);
  }
  assert.match(prompt, /ask_user/);
  for (const option of options) assert.ok(prompt.includes('「' + option + '」'), option);
});

test('only a steer for the answered question that carries the choice counts', () => {
  const steer = (payload, type = 'run.steer') => [{ type, payload }];
  const said = '老师回答了你前面的问题「讲义用哪种纸张版式？」：A3 横版。按老师的答案调整。';
  assert.ok(steered(steer({ text: said, ask_event_id: 'e1', answer: 'A3 横版' }), 'e1', 'A3 横版'));
  for (const events of [[], steer({ text: said, ask_event_id: 'e2' }), steer({ text: said }),
    steer({ text: said.replace('A3 横版', 'A4 竖版'), ask_event_id: 'e1' }),
    steer({ text: said, ask_event_id: 'e1' }, 'ui.prompt.end')]) {
    assert.equal(steered(events, 'e1', 'A3 横版'), false, JSON.stringify(events));
  }
});

test('the wait is timed on the server, from the question to its own pending end', () => {
  const event = (seq, type, at, payload = {}) => ({ seq, type, payload, created_at: '2026-12-17T21:' + at });
  const events = [event(1, 'ui.prompt.begin', '00:00.5', { options }),
    event(2, 'ui.prompt.end', '01:00', { pending: true }),
    event(3, 'ui.prompt.begin', '05:00.250000', { options }), event(4, 'tool.call', '06:00'),
    event(5, 'ui.prompt.end', '08:00.250000', { pending: true }), event(6, 'ui.prompt.end', '09:00', { late: true })];
  assert.deepEqual(askTimeout(events), { asked: events[2].created_at, waited: ASK_TIMEOUT_SEC });
  assert.throws(() => askTimeout(events.slice(0, 1)), TypeError);
});
