import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { attached } from './p-workbench-from-school-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-from-school-live.mjs', import.meta.url));
const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');

test('help works offline, a non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-from-school-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  const result = cli(['--base-url', 'https://invalid.example', '--edu-login', 'teacher',
    '--edu-school', DRILL_SCHOOL_ID], { EDU_ACCEPT_PASSWORD: 'private-value' });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /演练校/);
  assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
});

test('daily and manual entries use the same drill command', () => {
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const [name, card, command] = daily.find(line => line.startsWith('p-workbench-from-school-live · ')).split(' · ');
  assert.equal(card, '#1983/#1994');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
});

test('the attachment line is the one the import writes', () => {
  assert.ok(read('apps/librechat/api/server/services/picoTaskConversation.js')
    .includes(attached.replace('1', '${photoCount}')));
});
