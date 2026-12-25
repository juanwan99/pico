import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { copy } from './p-workbench-copy-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-copy-live.mjs', import.meta.url));
const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
const json = file => JSON.parse(read(file));

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-copy-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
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
  const at = daily.findIndex(line => line.startsWith('p-workbench-copy-live · '));
  assert.ok(at > 0);
  const [name, card, command] = daily[at].split(' · ');
  assert.equal(card, '#1808');
  const shell = daily[at + 1]?.split(' · ')[0] === 'p-workbench-ask-late-live'
    ? 'p-workbench-ask-late-live' : 'p-workbench-i18n-live';
  assert.equal(command, daily.find(line => line.startsWith(shell + ' · '))
    .split(' · ')[2].replace(shell, name));
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
});

test('copy matches the Chinese locale truth and the old mixed strings are gone', () => {
  const zh = json('apps/librechat/client/src/locales/zh-Hans/translation.json');
  const brand = json('apps/librechat/client/src/locales/pico/zh-Hans.brand.json');
  const back = json('apps/librechat/client/src/locales/pico/zh-Hans.upstream-backfill.json');
  assert.equal(copy.emptyProjectChats, back.com_ui_no_project_chats);
  assert.equal(copy.clearChats, brand.com_nav_clear_all_chats);
  assert.equal(copy.clearChats, back.com_ui_settings_label_clear_chats);
  assert.equal(copy.dataTab, back.com_ui_settings_tab_data);
  assert.ok(!Object.values({ zh, brand, back }).some(table =>
    Object.values(table).includes(copy.oldEmptyProjectChats) ||
    Object.values(table).includes(copy.oldClearChats)));
});
