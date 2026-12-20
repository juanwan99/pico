import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { checkCascade, picoRules } from './p-workbench-css-cascade.mjs';

const script = fileURLToPath(new URL('./p-workbench-css-cascade.mjs', import.meta.url));
const expectedGenerator = fileURLToPath(new URL('../../apps/librechat/client/scripts/picoCssExpected.mjs', import.meta.url));
const client = new URL('../../apps/librechat/client/', import.meta.url);
const require = createRequire(new URL('package.json', client));
const postcss = require('postcss');
const vite = require('vite');

// Build the real CSS entry in memory. Independently build it without the upstream
// import to enumerate deletion cases even if the checker overlooks a Pico file.
const cwd = process.cwd();
process.chdir(fileURLToPath(client));
const { build: { cssTarget } } = await vite.resolveConfig({}, 'build');
async function buildCss(plugins) {
  const { output } = await vite.build({
    configFile: false, publicDir: false, logLevel: 'error', plugins,
    build: { cssTarget, write: false, rolldownOptions: { input: 'src/style/pico-workbench.css' } },
  });
  return output.find(asset => asset.fileName.endsWith('.css')).source;
}
const css = await buildCss([]);
const pico = postcss.parse(await buildCss([{
  name: 'omit-upstream', enforce: 'pre',
  transform(code) { return code.replace("@import '../style.css';", ''); },
}]));
process.chdir(cwd);
const rules = [];
pico.walkRules(rule => { rules.push(rule); });
let declarations = 0;
pico.walkDecls(() => { declarations++; });

async function run(t, body, status = 200, env = process.env) {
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
  return promisify(execFile)(process.execPath, [script, '--base-url', base], { env });
}

test('reads the full client CSS build linked by /login', async t => {
  const { stdout } = await run(t, css);
  const totals = `${rules.length}/${rules.length} rules · ${declarations}/${declarations} declarations`;
  assert.match(stdout, new RegExp('^PASS .*' + totals));
});

for (const form of ['grouped', 'standalone']) {
  test(`earlier ${form} upstream rule cannot hide reversed Pico and md:text-sm order`, async t => {
    const progress = rules.find(rule => rule.selector === '.progress-text-wrapper').toString();
    const reversed = css.replace(progress, '') + progress;
    const body = form === 'grouped' ? reversed : reversed.replace('.tool-status-text,', '');
    await assert.rejects(run(t, body), { code: 1, stderr: /progress-text-wrapper.*md:text-sm/ });
  });
}

test('a variable and another selector cannot replace a missing sidebar fallback', async t => {
  const missing = css.replace(/(\.pico-wb-sidebar\{font-family:[^}]*?)font-size:14px;/, '$1');
  await assert.rejects(run(t, missing + '.other{font-size:14px}'), {
    code: 1, stderr: /\.pico-wb-sidebar.*font-size:14px/,
  });
});

test('losing a single non-fallback declaration fails even when the rule remains', async t => {
  const missing = css.replace('.pico-wb-composer{min-height:0;', '.pico-wb-composer{');
  await assert.rejects(run(t, missing), { code: 1, stderr: /\.pico-wb-composer.*min-height:0/ });
});

test('empty CSS reports both missing rules and missing declarations', async t => {
  await assert.rejects(run(t, ''), {
    code: 1, stderr: /progress-text-wrapper.*md:text-sm[\s\S]*font-weight:400/,
  });
});

test('a failed CSS request cannot pass even with a valid response body', async t => {
  await assert.rejects(run(t, css, 404), { code: 1, stderr: /CSS.*404/ });
});

test('a same-scope upstream :root before the Pico tokens cannot mask a complete match', async () => {
  const expected = await picoRules();
  assert.doesNotThrow(() => checkCascade(':root{color:inherit}' + css, expected));
});

test('removing each normalized Pico rule reports only the missing selector', async () => {
  const expected = await picoRules();
  assert.equal(expected.length, rules.length);
  for (const rule of rules) {
    const missing = css.replace(rule.toString(), '');
    assert.notEqual(missing, css, rule.selector);
    assert.throws(() => checkCascade(missing, expected),
      error => error.message.split('\n').every(line => line.includes(rule.selector)), rule.selector);
  }
});

test('an empty source cannot certify a full build', async () => {
  await assert.rejects(picoRules('/* empty */'), /No Pico rules/);
});

test('precompiled PICO_EXPECTED_CSS verifies source digest and checks the full build without dev compilers', async t => {
  const dir = mkdtempSync(path.join(tmpdir(), 'pico-css-expected-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const expectedFile = path.join(dir, 'pico-css-expected.css');
  await promisify(execFile)(process.execPath, [expectedGenerator, '--out', expectedFile]);

  const { stdout } = await run(t, css, 200, { ...process.env, PICO_EXPECTED_CSS: expectedFile });
  const totals = `${rules.length}/${rules.length} rules · ${declarations}/${declarations} declarations`;
  assert.match(stdout, new RegExp('^PASS .*' + totals));

  const staleFile = path.join(dir, 'stale.css');
  writeFileSync(staleFile, `/* pico-css-sha256: ${'0'.repeat(64)} */\n.pico-wb-sidebar{font-size:14px}\n`);
  await assert.rejects(run(t, css, 200, { ...process.env, PICO_EXPECTED_CSS: staleFile }), {
    code: 1, stderr: /digest mismatch/i,
  });

  const missingHeader = path.join(dir, 'no-header.css');
  writeFileSync(missingHeader, '.pico-wb-sidebar{font-size:14px}\n');
  await assert.rejects(run(t, css, 200, { ...process.env, PICO_EXPECTED_CSS: missingHeader }), {
    code: 1, stderr: /pico-css-sha256/i,
  });
});
