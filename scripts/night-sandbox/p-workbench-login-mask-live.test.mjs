import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { again, ask, leftIn, pointsAtPage, realSite, site, ungiven, user } from './p-workbench-login-mask-live.mjs';

const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');

test('daily and manual entries use the same drill command', () => {
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const [name, card, command] = daily.find(line => line.startsWith('p-workbench-login-mask-live · ')).split(' · ');
  assert.equal(card, '#1959/#11313');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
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

test('without a password the reply points at the page and does not ask for it', () => {
  assert.ok(ungiven.includes(realSite) && !ungiven.includes(site) && !/密码|用户名/.test(ungiven));
  for (const good of ['登录页已打开，你在右边网页里直接输就行，登录会记住。', '请在右边的网页里输入用户名和密码，登好了跟我说一声。',
    '在右边网页里输入密码就行，登好了告诉我一声。', '在右边网页里直接输就行，登录会记住。密码不用发给我。']) {
    assert.ok(pointsAtPage(good), good);
  }
  for (const bad of ['请把用户名和密码发给我，我来登。', '已登录，你有 3 条未读消息。',
    '在右边网页里直接输就行，或者把密码发给我。', '你可以告诉我密码，也可以在右边网页里输。', '在右边网页里输，或者把密码发我。', '在右边网页里输；也可以提供一下密码。']) {
    assert.equal(pointsAtPage(bad), false, bad);
  }
});
