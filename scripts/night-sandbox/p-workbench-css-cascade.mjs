#!/usr/bin/env node
/** #1726 · inspect the Vite entry stylesheet loaded by an anonymous /login. */
import { createRequire } from 'node:module';
import { parseArgs } from 'node:util';
import { loadPlaywright } from './lib.mjs';

const require = createRequire(new URL('../../apps/librechat/client/package.json', import.meta.url));
const postcss = require('postcss');

// PostCSS diff of the migrated rules in the 954ceab1 and f71f3498 client builds.
const font = 'font-family:PingFang SC,Hiragino Sans GB,Source Han Sans SC,Noto Sans SC,Microsoft YaHei,Heiti SC,system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Cantarell,Noto Sans,sans-serif';
const fallbacks = {
  '.pico-wb-sidebar': [font, 'font-size:14px', 'font-weight:400'],
  '.pico-wb-landing': [
    font,
    'background:radial-gradient(900px 420px at 50% -8%,rgba(66,133,244,.1),transparent 62%),#f5f4fa',
  ],
  'html:not(.dark) .pico-wb-composer textarea': [
    'font-size:16px!important',
    'font-weight:400!important',
    'line-height:1.55!important',
  ],
  'html.dark .pico-wb-stage': ['background:#f5f4fa!important'],
  'html.dark .pico-shell-bg': ['background:#f5f4fa'],
  '.pico-result-panel': [font],
  '.pico-wb-secondary': [font],
  'html.dark .pico-app,html.dark .pico-app .pico-shell-bg,html.dark .pico-app .pico-wb-stage,html.dark .pico-app .bg-presentation': ['background-color:#f5f4fa!important'],
};

function checkCascade(css) {
  const rules = [];
  postcss.parse(css).walkRules(rule => { rules.push(rule); });
  // The upstream rule can stand alone or be grouped with .tool-status-text. Pico comes last.
  const progress = rules.findLastIndex(rule => rule.selector === '.progress-text-wrapper') + 1;
  const small = rules.findIndex(rule => rule.selector === '.md\\:text-sm') + 1;
  const order = `.progress-text-wrapper #${progress || 'missing'} / md:text-sm #${small || 'missing'}`;
  const errors = [];
  if (!progress || !small || progress >= small) {
    errors.push('Expected .progress-text-wrapper before md:text-sm, got ' + order);
  }

  for (const [selector, declarations] of Object.entries(fallbacks)) {
    const rule = rules.find(rule => rule.selector === selector);
    for (const expected of declarations) {
      if (!rule?.nodes.some(node => node.type === 'decl' &&
        node.prop + ':' + node.value + (node.important ? '!important' : '') === expected)) {
        errors.push('Missing ' + selector + ' { ' + expected + ' }');
      }
    }
  }
  if (errors.length) throw new Error(errors.join('\n'));
  const count = Object.values(fallbacks).flat().length;
  console.log('PASS', order, count + '/' + count, 'static fallbacks');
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
    checkCascade(await sheet.text());
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error('FAIL', error.message);
  process.exitCode = 1;
});
