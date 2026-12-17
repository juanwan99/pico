#!/usr/bin/env node
/** #1689 · exercise the home page language picker without sending a message. */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import en from '../../apps/librechat/client/src/locales/pico/en.override.json' with { type: 'json' };
import zh from '../../apps/librechat/client/src/locales/pico/zh-Hans.brand.json' with { type: 'json' };
import { shot } from './lib.mjs';
import { hasRawKey, runChecks, runLive, watchPopups } from './p-workbench-ui-live.mjs';

async function selectLanguage(page, locale) {
  await page.getByTestId('nav-user').click();
  await page.getByTestId('nav-settings').click();
  await page.locator('button[aria-labelledby~="language-selector-label"]').click();
  await page.locator(`[role="option"][data-theme="${locale}"]`).click();
  await page.waitForFunction(value => localStorage.getItem('lang') === JSON.stringify(value), locale);
  await page.keyboard.press('Escape');
  await page.getByRole('dialog').waitFor({ state: 'hidden' });
}

export async function checkLanguages(page, capture, errors) {
  const home = page.locator('#pico-wb-home-input');
  await home.waitFor();
  const preference = () => page.evaluate(() => ({
    locale: JSON.parse(localStorage.getItem('lang')),
    lang: document.documentElement.lang,
  }));
  const initial = await preference();
  const copy = {};
  await watchPopups(page, copy);

  const dialog = page.getByRole('dialog');
  const checkHome = async (row, translations) => {
    assert.equal(new URL(page.url()).pathname, '/c/new');
    assert.ok(!hasRawKey(await page.locator('body').innerText()));

    // PicoLanding has a fixed placeholder. The home shortcuts dialog uses the
    // same translated stop label as the in-chat button, even with no history.
    row.step = 'shortcuts';
    await page.keyboard.press('Control+Shift+Slash');
    await dialog.getByText(translations.com_nav_stop_generating, { exact: true }).waitFor();
    assert.ok(!hasRawKey(await dialog.innerText()));
  };

  return runChecks({
    async english(row) {
      row.rawPopupKeys = copy.rawPopupKeys;
      row.step = 'settings';
      await selectLanguage(page, 'en-US');
      row.step = 'reload';
      await page.reload();
      await home.waitFor();
      assert.deepEqual(await preference(), { locale: 'en-US', lang: 'en' });
      await checkHome(row, en);
    },
    async chinese(row) {
      copy.rawPopupKeys = [];
      row.rawPopupKeys = copy.rawPopupKeys;
      row.step = 'settings';
      await page.keyboard.press('Escape');
      await dialog.waitFor({ state: 'hidden' });
      await selectLanguage(page, 'zh-Hans');
      // Check the live update before a reload could mask a stale translation.
      await checkHome(row, zh);
    },
  }, capture, async () => {
    // Reload closes any dialog left open by a failed check.
    await page.reload();
    await home.waitFor();
    if ((await preference()).locale !== initial.locale) {
      await selectLanguage(page, initial.locale);
      await page.reload();
      await home.waitFor();
    }
    assert.deepEqual(await preference(), initial);
    const cookies = await page.context().cookies(page.url());
    assert.equal(cookies.find(cookie => cookie.name === 'lang')?.value, initial.locale);
  }, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkLanguages(page, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors));
}
