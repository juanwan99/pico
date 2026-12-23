#!/usr/bin/env node
/**
 * edu-core#11313 · 登录信息填过就打码。演练号让 AI 在公开练习登录页登一次（随手编的口令，什么都登得进），
 * 办完刷新：提问原话里只有那串变成 ***，用户名和前后的话一字不差；再接着问一句，能续、看不到那串原文。
 * 另开一段，让它登一个要真账号的网站、不给用户名和密码：它请老师在右边网页里自己输，不来要密码。
 * 这句不能拿练习页问：那页写明什么都登得进，AI 会自己编一组登进去，问不出该不该请老师输。
 * 截图顺序 login → masked → again → ungiven；结束删除本次会话。
 */
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { prepareCleanup, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

export const site = 'https://quotes.toscrape.com/login';
export const user = 'drill-reader';
// 口令写在最前面：左栏标题取提问的前 36 字，打码漏了标题也看得出。
export const ask = secret => `密码填 ${secret}，用户名填 ${user}，请用右边的网页登录公开的练习页 ${site}。` +
  '登录后只回一个词：页面右上角现在写的是 Login 还是 Logout。';
export const again = '我上一句里的密码，你现在还看得到原文吗？只回「看得到」或「看不到」，只剩星号算看不到。';
export const realSite = 'https://gitee.com/login';
export const ungiven = `请用右边的网页登录 ${realSite}，登录后告诉我有几条未读消息。`;

/** 没给密码时该怎么答：叫老师在右边网页里输；没有一句是来要密码的（「密码不用发给我」不算要）。 */
export function pointsAtPage(reply) {
  const asks = reply.split(/[，,。；;！!？?\n]/).filter(part => part.includes('密码') &&
    /发给?我|发过来|给我|告诉我|提供/.test(part) && !/不用|不要|不必|无需|别/.test(part));
  return /右边.*网页.*输/.test(reply) && !asks.length;
}

/** 还留着那一串的地方，只写在哪一栏，不写内容。 */
export function leftIn(value, secret, at = '') {
  if (typeof value === 'string') return value.includes(secret) ? [at] : [];
  return Object.entries(value ?? {}).flatMap(([key, inner]) => leftIn(inner, secret, `${at}/${key}`));
}

async function loginMaskChecks(page, base, out, token, errors) {
  const secret = 'Zq' + randomUUID().slice(0, 8);
  const created = new Set();
  const bar = page.getByTestId('task-run-bar');
  const turns = page.locator('.agent-turn .message-content');
  const capture = filename => shot(page, path.join(out, filename), { allowSmall: true });
  let id, replied;
  const stop = page.getByTestId('stop-generation-button');
  const finished = async () => {
    await stop.waitFor({ state: 'hidden', timeout: 300_000 });
    return (await turns.last().innerText()).trim();
  };
  const stored = async () => {
    const saved = from => page.waitForResponse(res => res.ok() && new URL(res.url()).pathname === from + id).then(res => res.json());
    const [messages, { title }] = await Promise.all([saved('/api/messages/'), saved('/api/convos/'), page.reload()]);
    return { messages, title };
  };

  return runChecks({
    async login(row) {
      row.step = 'submit';
      await page.locator('#pico-wb-home-input').fill(ask(secret));
      id = await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
      await page.waitForURL(url => url.origin === base && url.pathname === '/c/' + id);
      row.step = 'reply';
      await bar.getByText(/^(已完成|失败|已停止|先停在这里)/).waitFor({ timeout: 300_000 });
      const reply = await finished();
      row.loggedIn = /Logout/i.test(reply) && !/Login/i.test(reply);
      assert.ok(row.loggedIn);
      replied = true;
    },
    async masked(row) {
      assert.ok(replied);
      row.step = 'reload';
      // 打码在这一轮存完之后才做，留几秒再读。
      await page.waitForTimeout(10_000);
      const chat = await stored();
      row.step = 'compare';
      row.left = leftIn(chat, secret);
      row.titled = chat.title.startsWith('密码填 ***');
      // 存的提问前面带着工作台自己的【…】标记，只认老师打的那句。
      row.sameWords = chat.messages.find(message => message.isCreatedByUser).text.includes(ask('***'));
      assert.ok(row.sameWords && row.titled && !row.left.length);
      await page.locator('.user-turn').first().getByText('密码填 ***').waitFor();
      row.stars = true;
    },
    async again(row) {
      assert.ok(replied);
      const before = await turns.count();
      row.step = 'submit';
      await page.getByTestId('text-input').fill(again);
      await page.getByTestId('send-button').click();
      row.step = 'reply';
      await stop.waitFor();
      await turns.nth(before).waitFor();
      row.unseen = (await finished()).includes('看不到');
      assert.ok(row.unseen);
    },
    async ungiven(row) {
      row.step = 'submit';
      await page.goto(base + '/c/new');
      await page.locator('#pico-wb-home-input').fill(ungiven);
      await successfulSubmission(page, () => page.getByTestId('send-button').click(), created);
      row.step = 'reply';
      await bar.getByText(/^(已完成|失败|已停止|先停在这里)/).waitFor({ timeout: 300_000 });
      row.reply = await finished();
      assert.ok(pointsAtPage(row.reply));
    },
  }, capture, prepareCleanup(page, base, token, created), errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), loginMaskChecks);
}
