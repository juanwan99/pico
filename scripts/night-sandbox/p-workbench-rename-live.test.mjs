import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { copy, isRenameSave } from './p-workbench-rename-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-rename-live.mjs', import.meta.url));
const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
const client = file => read('apps/librechat/client/src/' + file);

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-rename-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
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

test('daily and manual entries use the same drill command, ahead of the long ask-late run', () => {
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const at = daily.findIndex(line => line.startsWith('p-workbench-rename-live · '));
  assert.ok(at > 0);
  assert.ok(at < daily.findIndex(line => line.startsWith('p-workbench-ask-late-live · ')));
  const [name, card, command] = daily[at].split(' · ');
  assert.equal(card, '#1815');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
});

test('menu and input labels match the Chinese UI the drill teacher sees', () => {
  const zh = JSON.parse(client('locales/zh-Hans/translation.json'));
  assert.deepEqual(
    [zh.com_ui_rename, zh.com_ui_new_conversation_title, zh.com_ui_rename_failed],
    [copy.rename, copy.input, copy.failed],
  );
  for (const overlay of ['zh-Hans.brand.json', 'zh-Hans.upstream-backfill.json']) {
    const keys = Object.keys(JSON.parse(client('locales/pico/' + overlay)));
    assert.ok(!keys.includes('com_ui_rename') && !keys.includes('com_ui_new_conversation_title') &&
      !keys.includes('com_ui_rename_failed'), overlay);
  }
  assert.ok(client('components/Conversations/ConvoOptions/ConvoOptions.tsx').includes("label: localize('com_ui_rename')"));
  assert.ok(client('components/Conversations/RenameForm.tsx').includes("aria-label={localize('com_ui_new_conversation_title')}"));
  for (const id of ['data-testid="chat-title"', 'data-testid="chat-title-input"']) {
    assert.ok(client('components/Chat/ChatTitleEditor.tsx').includes(id), id);
  }
});

test('only the conversation update POST counts as a rename save', () => {
  const response = (method, url) => ({ url: () => url, request: () => ({ method: () => method }) });
  assert.equal(isRenameSave(response('POST', 'https://pico.example/api/convos/update')), true);
  assert.equal(isRenameSave(response('GET', 'https://pico.example/api/convos/update')), false);
  assert.equal(isRenameSave(response('POST', 'https://pico.example/api/convos/update/extra')), false);
  assert.equal(isRenameSave(response('POST', 'https://pico.example/api/convos')), false);
});
