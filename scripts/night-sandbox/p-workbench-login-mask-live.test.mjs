import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { again, ask, leftIn, site, user } from './p-workbench-login-mask-live.mjs';

const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');

test('daily and manual entries use the same drill command', () => {
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const [name, card, command] = daily.find(line => line.startsWith('p-workbench-login-mask-live · ')).split(' · ');
  assert.equal(card, '#1959');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('AGENTS.md').includes(command.replace(' --out /out', '')));
});

test('every place that still holds the typed value is named, its text is not', () => {
  const secret = 'Zq12345678';
  const chat = (said, reply, title = '打开练习登录页') => ({ title, messages: [
    { isCreatedByUser: true, text: said }, { isCreatedByUser: false, content: [{ type: 'text', text: reply }], parent: null }] });
  assert.deepEqual(leftIn(chat(ask('***'), '右上角是 Logout。'), secret), []);
  assert.deepEqual(leftIn(chat(ask(secret), `密码 ${secret} 已填`, `密码填 ${secret}`), secret),
    ['/title', '/messages/0/text', '/messages/1/content/0/text']);
  assert.ok(ask(secret).slice(0, 36).includes(secret), '标题取前 36 字，口令要落在里面');
  assert.ok(ask(secret).includes(site) && ask(secret).includes(user) && !again.includes(secret));
});
