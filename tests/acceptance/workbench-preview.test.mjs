// Run after building LibreChat's data-provider and client packages.
import assert from 'node:assert/strict';
import { mkdirSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { resolve } from 'node:path';
import { after, before, test } from 'node:test';

const root = resolve('apps/librechat/client');
const output = resolve('.gpt-out');
mkdirSync(output, { recursive: true });
const main = readFileSync('services/api/app/main.py', 'utf8');
const policy = [...main.matchAll(/extra_headers\["Content-Security-Policy"\] = \(([^)]+)\)/g)]
  .map(([, value]) => [...value.matchAll(/"([^"]+)"/g)].map(([, part]) => part).join(''))
  .find(value => value.includes('sandbox allow-scripts'));
process.chdir(root);
const require = createRequire(root + '/package.json');
const { chromium } = require('playwright');
const { createServer } = require('vite');
const user = { id: 'teacher', role: 'USER' };
const admin = { id: 'another', role: 'ADMIN' };
const remote = [];
const pixel = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
const data = 'data:image/png;base64,' + pixel;
let server, browser, page, html;

before(async () => {
  server = await createServer({
    root,
    cacheDir: resolve(tmpdir(), 'preview-vite'),
    server: { host: '127.0.0.1', port: 0, hmr: false },
    plugins: [{
      name: 'preview-fixture',
      enforce: 'pre',
      load(id) {
        if (id === root + '/src/main.jsx') {
          return readFileSync(new URL('./workbench-preview.jsx', import.meta.url), 'utf8');
        }
      },
    }],
  });
  await server.listen();
  const base = server.resolvedUrls.local[0];
  browser = await chromium.launch();
  const context = await browser.newContext();
  await context.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.hostname === 'outside.test') {
      remote.push([url.href, route.request().resourceType()]);
      return route.fulfill({ body: '', contentType: 'text/html' });
    }
    if (!url.href.startsWith(base)) return route.abort();
    if (url.pathname.endsWith('.png') || url.pathname === '/api/pico/v1/artifacts/image/content') {
      return route.fulfill({ body: Buffer.from(pixel, 'base64'), contentType: 'image/png' });
    }
    if (url.pathname.endsWith('/content')) {
      return route.fulfill({ body: html, contentType: 'text/plain' });
    }
    if (url.pathname.startsWith('/api/')) return route.fulfill({ json: { files: [] } });
    return route.continue();
  });
  page = await context.newPage();
  page.on('pageerror', error => console.error(error.message));
  page.setDefaultTimeout(5000);
  await page.goto(base, { timeout: 90000 });
  await page.waitForFunction(() => window.show, null, { timeout: 30000 });
});

after(async () => {
  await browser?.close();
  await server?.close();
});

const show = props => page.evaluate(input => window.show(input), { user, ...props });
const external = '![示意图](https://outside.test/a) ![](//outside.test/b) ![参考图](HTTP://outside.test/c)';

for (const [label, streaming, account] of [
  ['stream', true, user], ['history', false, user], ['switch account', false, admin],
]) {
  test(label, async () => {
    await show({ text: '', streaming, user: account });
    await page.locator('.message-content:empty, .message-content .relative').first().waitFor({ state: 'attached' });
    assert.equal(await page.locator('.message-content img, .message-content a').count(), 0);
    remote.length = 0;
    if (streaming) {
      await show({ text: external.slice(0, 20), streaming });
      await page.locator('.result-streaming').waitFor();
    }
    await show({ text: external + ' 结束', streaming, user: account });
    await page.getByText('结束').waitFor();
    await page.waitForFunction(() => [...document.images].every(img => img.complete));
    assert.deepEqual([...remote], []);
    assert.equal(await page.locator('.message-content img').count(), 0);
    const links = page.locator('.message-content a');
    assert.deepEqual(await links.allTextContents(), ['示意图', '查看图片', '参考图']);
    for (const [i, url] of ['https://outside.test/a', 'http://outside.test/b', 'http://outside.test/c'].entries()) {
      const link = links.nth(i);
      assert.equal(await link.getAttribute('rel'), 'noopener noreferrer');
      const [popup] = await Promise.all([page.waitForEvent('popup'), link.click()]);
      assert.equal(popup.url(), url);
      assert.deepEqual(remote.splice(0), [[url, 'document']]);
      await popup.close();
    }
    if (!streaming) {
      await show({ text: '![修订图](/images/revised.png)', user: account });
      await page.getByAltText('修订图').evaluate(img => img.decode());
      assert.equal(await links.count(), 0);
    }
  });
}

test('same origin, uploaded and generated pictures decode', async () => {
  const sources = ['local.png', page.url() + 'same.png', '/images/teacher/upload.png', '/api/pico/v1/artifacts/image/content'];
  await show({ text: sources.map((src, i) => `![图${i}](${src})`).join(' ') });
  await page.getByAltText('图3').waitFor({ state: 'attached' });
  assert.deepEqual(await page.locator('.message-content img').evaluateAll(images =>
    Promise.all(images.map(async img => {
      await img.decode();
      return img.naturalWidth;
    }))), [1, 1, 1, 1]);
});

test('data and blob pictures decode', async () => {
  const blob = await page.evaluate(async data => URL.createObjectURL(await (await fetch(data)).blob()), data);
  await show({ text: `![内嵌](${data}) ![生成](${blob})` });
  for (const alt of ['内嵌', '生成']) {
    await page.getByAltText(alt).evaluate(img => img.decode());
  }
});

let sequence = 0;
async function openPreview(source, strip, account = user) {
  html = source;
  const file = { id: String(++sequence), title: 'lesson.html', kind: 'html' };
  if (!strip) file.inline = source;
  await show({ file, strip, user: account });
  if (strip) await page.getByTestId('main-delivery-toggle').click();
  await page.getByTestId(strip ? 'main-delivery-open' : 'artifact-open-button').click();
  const iframe = page.getByTestId(strip ? 'main-delivery-html-iframe' : 'artifact-html-iframe');
  await iframe.contentFrame().locator('#ready').waitFor();
  return iframe;
}

const requests = '<img src="https://outside.test/img"><script src="//outside.test/js"></script>';
const ready = '<p id="ready"></p><script>onload=()=>document.querySelector("#ready").textContent="OK"</script>';
const cases = {
  'body only': '<!doctype html><body>' + requests,
  'UTF-8 signature': '\uFEFF<!doctype html><body>' + requests,
  'leading text': '\u3000<!doctype html><body>' + requests,
  'comment': '<!-- <head> --><body>' + requests,
  'before head': '<!DOCTYPE html>' + requests + '<head></head>',
  'own policy': '<head><meta http-equiv="Content-Security-Policy" content="default-src * \'unsafe-inline\'"></head>' + requests,
};
for (const strip of [false, true]) {
  for (const [name, source] of Object.entries(cases)) {
    test(`${strip ? 'strip' : 'panel'}: ${name}`, async () => {
      remote.length = 0;
      const iframe = await openPreview(source + ready, strip, strip ? admin : user);
      assert.deepEqual([...remote], []);
      assert.equal(await iframe.contentFrame().locator('#ready').innerText(), 'OK');
      const src = await iframe.getAttribute('srcdoc');
      const doctype = source.match(/^\uFEFF?(<!doctype html>)/i)?.[1] ?? '';
      assert.ok(src.replace(/^\uFEFF/, '').startsWith(doctype + '<meta http-equiv="Content-Security-Policy"'));
      const meta = iframe.contentFrame().locator('meta[http-equiv="Content-Security-Policy"]').first();
      assert.equal(await meta.getAttribute('content'), policy);
      assert.equal(await iframe.getAttribute('sandbox'), 'allow-scripts');
    });
  }
}

for (const width of [1440, 390]) {
  test(`inline preview at ${width}px`, async () => {
    await page.setViewportSize({ width, height: 850 });
    const source = `<!DOCTYPE html><html><head><style>
      body { background:#eff6ff; color:#163664; padding:5vw; font:18px sans-serif }
      h1 { border-bottom:4px solid #178578; padding-bottom:12px }
      img { width:36px; height:36px; border-radius:50%; margin:0 8px }
    </style></head><body><h1>1 + 2 = 3</h1><img src="${data}"> + <img src="${data}"><img src="${data}">${ready}</body></html>`;
    const iframe = await openPreview(source, false);
    const frame = iframe.contentFrame();
    assert.equal(await frame.locator('#ready').innerText(), 'OK');
    assert.equal(await frame.locator('img').first().evaluate(img => img.naturalWidth), 1);
    assert.equal(await frame.locator('body').evaluate(body => getComputedStyle(body).color), 'rgb(22, 54, 100)');
    const actual = await iframe.screenshot({ path: `${output}/preview-${width}.png` });
    await iframe.evaluate((el, source) => new Promise(resolve => {
      el.addEventListener('load', () => resolve(), { once: true });
      el.srcdoc = source;
    }), source);
    await frame.getByText('OK').waitFor();
    assert.ok(actual.equals(await iframe.screenshot()));
    const [download] = await Promise.all([
      page.waitForEvent('download'), page.getByTestId('artifact-download-button').click(),
    ]);
    assert.equal(readFileSync(await download.path(), 'utf8'), source);
  });
}
