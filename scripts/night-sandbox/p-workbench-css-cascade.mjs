#!/usr/bin/env node
/** #1726 · inspect the Vite entry stylesheet loaded by an anonymous /login. */
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { ROOT, loadPlaywright } from './lib.mjs';

const client = path.join(ROOT, 'apps/librechat/client');
const require = createRequire(path.join(client, 'package.json'));
const postcss = require('postcss');
const entry = path.join(client, 'src/style/pico-workbench.css');

function rulesOf(css) {
  const rules = [];
  postcss.parse(css).walkRules(rule => { rules.push(rule); });
  return rules;
}

export async function picoRules(source = readFileSync(entry, 'utf8')) {
  // Expand only Pico imports in the same PostCSS pass as the overrides. The client's
  // preset-env generates static fallbacks before Tailwind and autoprefixer run.
  const plugins = require('./postcss.config.cjs').plugins.map(plugin => {
    if (plugin === require('postcss-import')) {
      return plugin({ filter: file => path.basename(file).startsWith('pico-') });
    }
    if (plugin === require('tailwindcss')) return plugin(require.resolve('./tailwind.config.cjs'));
    return plugin;
  });
  const result = await postcss(plugins).process(source, { from: entry });

  // Use Vite's resolved legacy target (e.g. chrome61 -> chrome 61). Minify the whole
  // sheet together so values, shorthands and split/merged selectors match the build.
  const { build } = await require('vite').resolveConfig({ root: client }, 'build');
  const { browserslistToTargets, transform } = require('lightningcss');
  const targets = browserslistToTargets([build.cssTarget.replace(/\d/, ' $&')]);
  const { code } = transform({
    filename: entry, code: Buffer.from(result.css), minify: true, targets,
  });
  const rules = rulesOf(code);
  if (!rules.length) throw new Error('No Pico rules in ' + entry);
  return rules;
}

function declarations(rule) {
  return rule.nodes.filter(node => node.type === 'decl')
    .map(node => node.prop + ':' + node.value + (node.important ? '!important' : ''));
}

function missingDeclarations(actual, expected) {
  let start = 0;
  return expected.filter(property => {
    const position = actual.indexOf(property, start);
    if (position < 0) return true;
    start = position + 1;
    return false;
  });
}

function scope(rule) {
  const parents = [];
  for (let node = rule.parent; node.type === 'atrule'; node = node.parent) {
    parents.push('@' + node.name + ' ' + node.params);
  }
  return parents.reverse().join(' ');
}

export function checkCascade(css, expected) {
  const rules = rulesOf(css);
  // The upstream rule can stand alone or be grouped with .tool-status-text. Pico comes last.
  const progress = rules.findLastIndex(rule => rule.selector === '.progress-text-wrapper') + 1;
  const small = rules.findIndex(rule => rule.selector === '.md\\:text-sm') + 1;
  const order = `.progress-text-wrapper #${progress || 'missing'} / md:text-sm #${small || 'missing'}`;
  const errors = [];
  if (!progress || !small || progress >= small) {
    errors.push('Expected .progress-text-wrapper before md:text-sm, got ' + order);
  }

  // Match in order, keeping repeated selectors and fallback/var pairs distinct.
  let next = 0;
  let count = 0;
  for (const rule of expected) {
    const properties = declarations(rule);
    count += properties.length;
    const context = scope(rule);
    // A partial match can explain missing declarations, but must not consume a rule.
    let missing = properties;
    for (let i = next; i < rules.length; i++) {
      const actual = rules[i];
      if (actual.selector !== rule.selector || scope(actual) !== context) continue;
      const absent = missingDeclarations(declarations(actual), properties);
      if (absent.length < missing.length) missing = absent;
      if (!absent.length) {
        next = i + 1;
        break;
      }
    }
    if (missing.length === properties.length) {
      const label = [context, rule.selector].filter(Boolean).join(' ');
      errors.push(`Missing or misplaced ${label} { ${properties.join('; ')} }`);
    } else {
      for (const property of missing) errors.push(`Missing ${rule.selector} { ${property} }`);
    }
  }
  if (errors.length) throw new Error(errors.join('\n'));
  return `PASS ${order} ${expected.length}/${expected.length} rules · ${count}/${count} declarations`;
}

async function main() {
  const { values } = parseArgs({ options: {
    'base-url': { type: 'string', default: 'https://pico.aivia.asia' },
  } });
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try {
    const page = await browser.newPage({ javaScriptEnabled: false });
    // CSSOM drops duplicate properties. Read the original response without a second fetch.
    const sheets = new Map();
    page.on('response', response => {
      if (response.request().resourceType() === 'stylesheet') sheets.set(response.url(), response);
    });
    const login = await page.goto(new URL('/login', values['base-url']).href);
    if (!login.ok()) throw new Error('/login HTTP ' + login.status());
    const href = await page.locator('link[rel="stylesheet"]').evaluateAll(links =>
      links.find(link => /\/index\..+\.css$/.test(new URL(link.href).pathname))?.href);
    const sheet = sheets.get(href);
    if (!sheet) throw new Error('Main CSS not loaded on /login');
    if (!sheet.ok()) throw new Error('Main CSS HTTP ' + sheet.status() + ' ' + href);
    console.log(checkCascade(await sheet.text(), await picoRules()));
  } finally {
    await browser.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().catch(error => {
    console.error('FAIL', error.message);
    process.exitCode = 1;
  });
}
