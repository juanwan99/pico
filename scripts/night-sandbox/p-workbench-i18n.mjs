#!/usr/bin/env node
/** #1689 · anonymous workbench login page, fresh browser storage for each case. */
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import en from '../../apps/librechat/client/src/locales/en/translation.json' with { type: 'json' };
import fr from '../../apps/librechat/client/src/locales/fr/translation.json' with { type: 'json' };
import brand from '../../apps/librechat/client/src/locales/pico/zh-Hans.brand.json' with { type: 'json' };
import { loadPlaywright } from './lib.mjs';
import { hasRawKey, watchPopups } from './p-workbench-ui-live.mjs';

const live = process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url;
const cases = [
  { locale: 'en' },
  { locale: 'fr' },
  { locale: 'fr', stored: 'en' },
  { locale: 'fr', stored: 'en-US', language: 'en', translations: en },
  { locale: 'en', stored: 'fr-FR', language: 'fr', translations: fr },
];

export async function checkLanguages(browser, base) {
  const { origin, href } = new URL('/login', base);
  for (const { locale, stored, language = 'zh-CN', translations = brand } of cases) {
    const choice = language === 'zh-CN' ? 'zh-Hans' : stored;
    const label = `browser=${locale} stored=${stored ?? 'empty'} expected=${choice}`;
    // Seed once. An init script would reset the preference on reload and mask lost writes.
    const value = stored === 'en' ? stored : JSON.stringify(stored);
    const page = await browser.newPage({
      locale,
      storageState: {
        cookies: [],
        origins: stored ? [{ origin, localStorage: [{ name: 'lang', value }] }] : [],
      },
    });
    // Loading the production bundle from a distant runner can take ~25 s.
    if (live) page.setDefaultTimeout(120_000);
    try {
      const copy = {};
      await watchPopups(page, copy);
      // The login page normally attempts a silent refresh even in a fresh context.
      await page.route('**/*', route =>
        ['GET', 'HEAD'].includes(route.request().method()) ? route.fallback() : route.abort());
      const check = async () => {
        const heading = page.locator(`html[lang="${language}"] main h1`);
        await heading.and(page.getByText(translations.com_auth_welcome_back, { exact: true })).waitFor();
        if (language === 'zh-CN') {
          const emailLabel = page.locator('main label[for="email"]');
          await emailLabel.waitFor();
          assert.equal(await emailLabel.innerText(), brand.com_auth_email_address);
        }
        assert.equal(await page.evaluate(() => localStorage.getItem('lang')), JSON.stringify(choice));
        assert.ok(!hasRawKey(await page.locator('body').innerText()), 'visible untranslated key');
        assert.deepEqual(copy.rawPopupKeys, [], 'untranslated login labels');
      };
      await page.goto(href);
      await check();
      if (language !== 'zh-CN') {
        await page.reload();
        await check();
      }
      console.log('PASS', label);
    } catch (error) {
      throw new Error('FAIL ' + label, { cause: error });
    } finally {
      await page.close();
    }
  }
}

if (live) {
  const { values } = parseArgs({ options: { 'base-url': { type: 'string' } } });
  const base = new URL(values['base-url']);
  const browser = await loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  try {
    await checkLanguages(browser, base);
  } finally {
    await browser.close();
  }
}
