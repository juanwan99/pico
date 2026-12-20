#!/usr/bin/env node
/** Single source of truth for compiling and digest-verifying expected Pico CSS (#1726 / #1886). */
import { createHash } from 'node:crypto';
import { readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

const DEFAULT_CLIENT_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const HEADER_RE = /^\/\*\s*pico-css-sha256:\s*([0-9a-f]{64})\s*\*\/\r?\n/;

function sourceFiles(clientDir) {
  const styleDir = path.join(clientDir, 'src/style');
  const picoStyles = readdirSync(styleDir)
    .filter(name => /^pico-.*\.css$/.test(name))
    .sort()
    .map(name => `src/style/${name}`);
  return ['postcss.config.cjs', 'tailwind.config.cjs', 'vite.config.ts', ...picoStyles];
}

export function sourceDigest(clientDir = DEFAULT_CLIENT_DIR) {
  const hash = createHash('sha256');
  for (const rel of sourceFiles(clientDir)) {
    hash.update(rel);
    hash.update('\0');
    hash.update(readFileSync(path.join(clientDir, rel)));
    hash.update('\0');
  }
  return hash.digest('hex');
}

export async function compilePicoCss(clientDir = DEFAULT_CLIENT_DIR, source) {
  const entry = path.join(clientDir, 'src/style/pico-workbench.css');
  const cssSource = source === undefined ? readFileSync(entry, 'utf8') : source;
  const require = createRequire(path.join(clientDir, 'package.json'));
  const postcss = require('postcss');

  // Expand only Pico imports in the same PostCSS pass as the overrides. The client's
  // preset-env generates static fallbacks before Tailwind and autoprefixer run.
  const plugins = require('./postcss.config.cjs').plugins.map(plugin => {
    if (plugin === require('postcss-import')) {
      return plugin({ filter: file => path.basename(file).startsWith('pico-') });
    }
    if (plugin === require('tailwindcss')) return plugin(require.resolve('./tailwind.config.cjs'));
    return plugin;
  });
  const result = await postcss(plugins).process(cssSource, { from: entry });

  // Use Vite's resolved legacy target (e.g. chrome61 -> chrome 61). Minify the whole
  // sheet together so values, shorthands and split/merged selectors match the build.
  const { build } = await require('vite').resolveConfig({ root: clientDir }, 'build');
  const { browserslistToTargets, transform } = require('lightningcss');
  const targets = browserslistToTargets([build.cssTarget.replace(/\d/, ' $&')]);
  const { code } = transform({
    filename: entry, code: Buffer.from(result.css), minify: true, targets,
  });
  return { css: code.toString('utf8'), sha256: sourceDigest(clientDir) };
}

export function readVerifiedExpectedCss(expectedPath, clientDir = DEFAULT_CLIENT_DIR) {
  const raw = readFileSync(expectedPath, 'utf8');
  const match = raw.match(HEADER_RE);
  if (!match) throw new Error('Missing pico-css-sha256 header in ' + expectedPath);
  const actual = sourceDigest(clientDir);
  if (match[1] !== actual) {
    throw new Error(`Expected CSS digest mismatch in ${expectedPath}: file=${match[1]} source=${actual}`);
  }
  const css = raw.slice(match[0].length);
  if (!css.trim()) throw new Error('No Pico rules in ' + expectedPath);
  return css;
}

async function main() {
  const { values } = parseArgs({ options: { out: { type: 'string' } } });
  if (!values.out) throw new Error('Usage: picoCssExpected.mjs --out <path>');
  const { css, sha256 } = await compilePicoCss(DEFAULT_CLIENT_DIR);
  if (!css.trim()) throw new Error('Compiled Pico CSS is empty');
  writeFileSync(values.out, `/* pico-css-sha256: ${sha256} */\n${css}\n`);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
