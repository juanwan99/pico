import fs from 'node:fs';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { Constants } from 'librechat-data-provider';
import { getSecondaryE2EUser } from '../../setup/users.mock';
import { MOCK_ENDPOINTS, NEW_CHAT_PATH, sendMessage } from './helpers';

const root = path.resolve(__dirname, '../../../../..');
const main = fs.readFileSync(path.join(root, 'services/api/app/main.py'), 'utf8');
const policy = [...main.matchAll(/extra_headers\["Content-Security-Policy"\] = \(([^)]+)\)/g)]
  .map(([, value]) => [...value.matchAll(/"([^"]+)"/g)].map(([, part]) => part).join(''))
  .find((value) => value.includes('sandbox allow-scripts'));
const pixel =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
const data = 'data:image/png;base64,' + pixel;
const external =
  '![示意图](https://outside.test/a)![](//outside.test/b)![参考图](HTTP://outside.test/c)结束';
const conversationId = 'preview';

async function watchOutside(page: Page) {
  const remote: string[][] = [];
  // The first navigation of a popup belongs to the browser context.
  await page.context().route('**://outside.test/**', (route) => {
    remote.push([route.request().url(), route.request().resourceType()]);
    return route.fulfill({ body: '', contentType: 'text/html' });
  });
  return remote;
}

async function openHistory(page: Page, reply: () => Promise<string> | string) {
  const { label: endpoint, model } = MOCK_ENDPOINTS[0];
  const conversation = {
    conversationId,
    endpoint,
    model,
    endpointType: 'custom',
    title: 'Preview',
  };
  await page.route(`**/api/convos/${conversationId}`, (route) =>
    route.fulfill({ json: conversation }),
  );
  await page.route(`**/api/messages/${conversationId}`, async (route) => {
    const text = await reply();
    const message = {
      conversationId,
      endpoint,
      model,
      messageId: 'answer',
      parentMessageId: Constants.NO_PARENT,
      isCreatedByUser: false,
      sender: 'Assistant',
      text,
      content: [{ type: 'text', text }],
    };
    await route.fulfill({ json: [message] });
  });
  await page.goto(`/c/${conversationId}`);
}

async function checkLinks(page: Page, remote: string[][]) {
  const reply = page.locator('.agent-turn .message-content');
  await expect(reply).toContainText('结束');
  await page.waitForFunction(() => [...document.images].every((img) => img.complete));
  expect(remote).toEqual([]);
  await expect(reply.locator('img')).toHaveCount(0);
  const links = reply.locator('a');
  expect(await links.allTextContents()).toEqual(['示意图', '查看图片', '参考图']);
  const urls = ['https://outside.test/a', 'http://outside.test/b', 'http://outside.test/c'];
  for (const [i, url] of urls.entries()) {
    const link = links.nth(i);
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    const [popup] = await Promise.all([page.waitForEvent('popup'), link.click()]);
    expect(popup.url()).toBe(url);
    expect(remote.splice(0)).toEqual([[url, 'document']]);
    await popup.close();
  }
}

const requests = '<img src="https://outside.test/img"><script src="//outside.test/js"></script>';
const ready =
  '<p id="ready"></p><script>onload=()=>document.querySelector("#ready").textContent="OK"</script>';
const cases = {
  'body only': '<!doctype html><body>' + requests,
  'UTF-8 signature': '\uFEFF<!doctype html><body>' + requests,
  'leading text': '\u3000<!doctype html><body>' + requests,
  comment: '<!-- <head> --><body>' + requests,
  'before head': '<!DOCTYPE html>' + requests + '<head></head>',
  'own policy':
    '<head><meta http-equiv="Content-Security-Policy" content="default-src * \'unsafe-inline\'"></head>' +
    requests,
};

async function showFiles(page: Page, sources: string[], strip: boolean) {
  const task = { id: 'lesson', conversation_id: conversationId };
  const run = { id: 'run', task_id: task.id, status: 'succeeded' };
  const artifacts = sources.map((inline, i) => {
    const file = { id: String(i), run_id: run.id, title: `lesson-${i}.html`, kind: 'html' };
    // Named HTML files open in the panel. A MIME-only HTML file uses the strip's own iframe.
    return strip ? { ...file, kind: 'file', user_label: `lesson-${i}` } : { ...file, inline };
  });
  await page.route('**/api/pico/v1/tasks?*', (route) => route.fulfill({ json: { tasks: [task] } }));
  await page.route('**/api/pico/v1/tasks/lesson/runs', (route) =>
    route.fulfill({ json: { runs: [run] } }),
  );
  await page.route('**/api/pico/v1/tasks/lesson', (route) =>
    route.fulfill({ json: { task, artifacts } }),
  );
  await page.route('**/api/pico/v1/runs/run/events', (route) =>
    route.fulfill({ json: { events: [] } }),
  );
  await page.route('**/api/pico/v1/artifacts?*', (route) => route.fulfill({ json: { artifacts } }));
  for (const [id, body] of sources.entries()) {
    await page.route(`**/api/pico/v1/artifacts/${id}/content`, (route) =>
      route.fulfill({ body, contentType: 'text/html' }),
    );
  }
  await openHistory(page, () => '课件');
  if (strip) await page.getByTestId('main-delivery-toggle').click();
}

test.describe('Workbench reply images and HTML previews', () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem('unifiedSidebarExpanded', 'false'));
    await page.route('**/api/pico/v1/tasks?*', (route) => route.fulfill({ json: { tasks: [] } }));
    const image = { body: Buffer.from(pixel, 'base64'), contentType: 'image/png' };
    await page.route('**/*.png', (route) => route.fulfill(image));
    await page.route('**/api/pico/v1/artifacts/image/content', (route) => route.fulfill(image));
  });

  test('external images during streaming', async ({ page }) => {
    const remote = await watchOutside(page);
    await page.goto(NEW_CHAT_PATH);
    await expect(page.getByTestId('text-input')).toBeVisible();
    await expect(page.locator('.message-content img, .message-content a')).toHaveCount(0);
    await sendMessage(page, 'E2E_SLOW_REPLY:' + external);
    await expect(page.locator('.agent-turn .result-streaming')).toContainText('结束');
    await checkLinks(page, remote);
  });

  test('empty, historical and revised replies across accounts', async ({ page }) => {
    const remote = await watchOutside(page);
    let text = '';
    const primary = page.waitForResponse('**/api/user');
    await openHistory(page, () => text);
    expect((await (await primary).json()).role).toBe('ADMIN');
    async function checkHistory() {
      await page
        .locator('.message-content:empty, .message-content .relative')
        .first()
        .waitFor({ state: 'attached' });
      await expect(page.locator('.message-content img, .message-content a')).toHaveCount(0);
      text = external;
      await page.reload();
      await checkLinks(page, remote);
      text = '![修订图](/images/revised.png)';
      await page.reload();
      await page.getByAltText('修订图').evaluate((img: HTMLImageElement) => img.decode());
      await expect(page.locator('.message-content a')).toHaveCount(0);
    }

    await checkHistory();
    const user = getSecondaryE2EUser();
    const { email, password } = user;
    await page.context().clearCookies();
    const register = await page.request.post('/api/auth/register', {
      data: { ...user, confirm_password: password },
    });
    await expect(register).toBeOK();
    await expect(
      await page.request.post('/api/auth/login', { data: { email, password } }),
    ).toBeOK();
    text = '';
    const secondary = page.waitForResponse('**/api/user');
    await page.reload();
    expect(await (await secondary).json()).toMatchObject({ email, role: 'USER' });
    await checkHistory();
  });

  test('same origin, uploaded, generated, data and blob pictures decode', async ({
    page,
    baseURL,
  }) => {
    await openHistory(page, async () => {
      const blob = await page.evaluate(
        async (data) => URL.createObjectURL(await (await fetch(data)).blob()),
        data,
      );
      const sources = [
        'local.png',
        baseURL + '/same.png',
        '/images/teacher/upload.png',
        '/api/pico/v1/artifacts/image/content',
      ];
      return (
        sources.map((src, i) => `![图${i}](${src})`).join(' ') +
        ` ![内嵌](${data}) ![生成](${blob})`
      );
    });
    const images = page.locator('.message-content img');
    await expect(images).toHaveCount(6);
    for (const alt of ['图0', '图1', '图2', '图3', '内嵌', '生成']) {
      const width = await page
        .getByAltText(alt, { exact: true })
        .evaluate(async (img: HTMLImageElement) => {
          await img.decode();
          return img.naturalWidth;
        });
      expect(width).toBe(1);
    }
  });

  for (const strip of [false, true]) {
    test(`${strip ? 'strip' : 'panel'} blocks external images and scripts`, async ({ page }) => {
      const remote = await watchOutside(page);
      await showFiles(
        page,
        Object.values(cases).map((source) => source + ready),
        strip,
      );
      for (const [i, [name, source]] of Object.entries(cases).entries()) {
        await test.step(name, async () => {
          const row = page
            .getByTestId(strip ? 'main-delivery-item' : 'human-delivery-chip')
            .filter({ hasText: `lesson-${i}` });
          await row.getByTestId(strip ? 'main-delivery-open' : 'artifact-open-button').click();
          const iframe = page.getByTestId(
            strip ? 'main-delivery-html-iframe' : 'artifact-html-iframe',
          );
          const frame = iframe.contentFrame();
          await expect(frame.locator('#ready')).toHaveText('OK');
          expect(remote).toEqual([]);
          const src = await iframe.getAttribute('srcdoc');
          const doctype = source.match(/^\uFEFF?(<!doctype html>)/i)?.[1] ?? '';
          expect(
            src!
              .replace(/^\uFEFF/, '')
              .startsWith(doctype + '<meta http-equiv="Content-Security-Policy"'),
          ).toBe(true);
          const meta = frame.locator('meta[http-equiv="Content-Security-Policy"]').first();
          expect(await meta.getAttribute('content')).toBe(policy);
          await expect(iframe).toHaveAttribute('sandbox', 'allow-scripts');
          await page.getByRole('button', { name: '关闭预览' }).click();
        });
      }
    });
  }

  for (const width of [1440, 390]) {
    test(`inline preview at ${width}px`, async ({ page }) => {
      await page.setViewportSize({ width, height: 850 });
      const source = `<!DOCTYPE html><html><head><style>
        body { background:#eff6ff; color:#163664; padding:5vw; font:18px sans-serif }
        h1 { border-bottom:4px solid #178578; padding-bottom:12px }
        img { width:36px; height:36px; border-radius:50%; margin:0 8px }
      </style></head><body><h1>1 + 2 = 3</h1><img src="${data}"> + <img src="${data}"><img src="${data}">${ready}</body></html>`;
      await showFiles(page, [source], false);
      if (width === 390) await page.getByTestId('result-panel-toggle').click();
      await page.getByTestId('artifact-open-button').click();
      const iframe = page.getByTestId('artifact-html-iframe');
      const frame = iframe.contentFrame();
      await expect(frame.locator('#ready')).toHaveText('OK');
      await expect(frame.locator('img').first()).toHaveJSProperty('naturalWidth', 1);
      await expect(frame.locator('body')).toHaveCSS('color', 'rgb(22, 54, 100)');
      const actual = await iframe.screenshot({
        path: path.join(root, '.gpt-out', `preview-${width}.png`),
      });
      await iframe.evaluate(
        (el: HTMLIFrameElement, source) =>
          new Promise<void>((resolve) => {
            el.addEventListener('load', () => resolve(), { once: true });
            el.srcdoc = source;
          }),
        source,
      );
      await expect(frame.locator('#ready')).toHaveText('OK');
      expect(actual.equals(await iframe.screenshot())).toBe(true);
      const [download] = await Promise.all([
        page.waitForEvent('download'),
        page.getByTestId('artifact-download-button').click(),
      ]);
      expect(fs.readFileSync(await download.path(), 'utf8')).toBe(source);
    });
  }
});
