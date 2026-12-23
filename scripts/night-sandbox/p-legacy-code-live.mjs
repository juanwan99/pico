#!/usr/bin/env node
/** #2023 · old browsers get the legacy build: an answer with html and python code renders there, coloured as in the modern build.
 * Opens one existing chat and swaps the answer text in the browser; asks the model nothing, creates nothing. */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { shot } from './lib.mjs';
import { runChecks, runLive } from './p-workbench-ui-live.mjs';

const answer = '网页和脚本都在下面：\n\n```html\n<div class="甲">你好<b>x</b></div>\n```\n\n```python\ndef 求和(x):\n    return x + 1  # 注释\n```\n\n写完了。';

/** What a browser without import.meta.resolve runs: the nomodule scripts, none of the module ones. */
export const legacyHtml = html => html
  .replace(/<script type="module"[^>]*>[\s\S]*?<\/script>/g, '')
  .replace(/<link rel="modulepreload"[^>]*>/g, '')
  .replace(/<script nomodule/g, '<script');

export async function checkLegacyCode(page, base, token, capture, errors) {
  const list = await page.request.get(base + '/api/convos?limit=1', { headers: { authorization: 'Bearer ' + token } });
  const [chat] = (await list.json()).conversations;
  assert.ok(chat, '演练号要有一段对话');
  await page.route(/\/api\/messages\/[0-9a-f-]{30,}/, async route => {
    const response = await route.fetch();
    const messages = await response.json();
    const last = messages.filter(message => !message.isCreatedByUser).at(-1);
    Object.assign(last, { text: answer, content: [{ type: 'text', text: answer }], attachments: [] });
    return route.fulfill({ response, json: messages });
  });
  const colours = async () => {
    await page.goto(`${base}/c/${chat.conversationId}`, { waitUntil: 'domcontentloaded' });
    await page.getByText('写完了。', { exact: true }).waitFor();
    const blocks = page.locator('code.hljs');
    await blocks.nth(1).locator('.hljs-comment').waitFor();
    return blocks.evaluateAll(all => all.map(code => code.innerHTML));
  };
  let modern;
  return runChecks({
    async modernBuild() { modern = await colours(); },
    async legacyBuild(row) {
      await page.route(url => url.pathname.startsWith('/c/'), async route => {
        const response = await route.fetch();
        return route.fulfill({ response, body: legacyHtml(await response.text()) });
      });
      const legacy = await colours();
      row.scripts = await page.locator('script[src*="-legacy"]').count();
      assert.ok(row.scripts > 0, '应跑在降级包上');
      assert.deepEqual(legacy, modern);
    },
  }, capture, null, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(60_000), (page, base, out, token, errors) =>
    checkLegacyCode(page, base, token, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
