import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:http';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const script = fileURLToPath(new URL('./p-workbench-css-cascade.mjs', import.meta.url));
const font = 'PingFang SC,Hiragino Sans GB,Source Han Sans SC,Noto Sans SC,Microsoft YaHei,Heiti SC,system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Cantarell,Noto Sans,sans-serif';
const fragment = `
  .tool-status-text,.progress-text-wrapper{font-size:.9rem;line-height:1.125rem}
  .pico-wb-sidebar{font-family:${font};font-size:14px;font-size:var(--pico-fs-sidebar);font-weight:400;font-weight:var(--pico-fw)}
  .pico-wb-landing{font-family:${font};background:radial-gradient(900px 420px at 50% -8%,rgba(66,133,244,.1),transparent 62%),#f5f4fa}
  html:not(.dark) .pico-wb-composer textarea{font-size:16px!important;font-weight:400!important;line-height:1.55!important}
  html.dark .pico-wb-stage{background:#f5f4fa!important}
  html.dark .pico-shell-bg{background:#f5f4fa}
  .pico-result-panel{font-family:${font}}
  .pico-wb-secondary{font-family:${font}}
  html.dark .pico-app,html.dark .pico-app .pico-shell-bg,html.dark .pico-app .pico-wb-stage,html.dark .pico-app .bg-presentation{background-color:#f5f4fa!important}
`;
const progress = '.progress-text-wrapper{font-size:.875em}';
const small = '@media (min-width:768px){.md\\:text-sm{font-size:.875rem}}';
const css = fragment + progress + small;

async function run(t, body, status = 200) {
  const server = createServer((req, res) => {
    if (req.url === '/login') {
      res.writeHead(200, { 'Content-Type': 'text/html' });
      res.end('<link rel="stylesheet" href="/assets/math-katex.test.css">' +
        '<link rel="stylesheet" href="/assets/index.test.css">');
    } else if (req.url === '/assets/index.test.css') {
      res.writeHead(status, { 'Content-Type': 'text/css' });
      res.end(body);
    } else {
      res.writeHead(200, { 'Content-Type': 'text/css' });
      res.end('.katex{display:block}');
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => server.close());
  const base = 'http://127.0.0.1:' + server.address().port;
  return promisify(execFile)(process.execPath, [script, '--base-url', base]);
}

test('reads all 13 static declarations from the main stylesheet linked by /login', async t => {
  const { stdout } = await run(t, css);
  assert.match(stdout, /PASS.*13\/13/);
});

for (const [form, upstream] of [
  ['grouped', fragment],
  ['standalone', fragment.replace('.tool-status-text,', '')],
]) {
  test(`earlier ${form} upstream rule cannot hide reversed Pico and md:text-sm order`, async t => {
    await assert.rejects(run(t, upstream + small + progress), {
      code: 1, stderr: /progress-text-wrapper.*md:text-sm/,
    });
  });
}

test('a variable and another selector cannot replace a missing sidebar fallback', async t => {
  const missing = css.replace('font-size:14px;', '') + '.other{font-size:14px}';
  await assert.rejects(run(t, missing), { code: 1, stderr: /\.pico-wb-sidebar.*font-size:14px/ });
});

test('empty CSS reports both missing rules and missing declarations', async t => {
  await assert.rejects(run(t, ''), {
    code: 1, stderr: /progress-text-wrapper.*md:text-sm[\s\S]*font-weight:400/,
  });
});

test('a failed CSS request cannot pass even with a valid response body', async t => {
  await assert.rejects(run(t, css, 404), { code: 1, stderr: /CSS.*404/ });
});
