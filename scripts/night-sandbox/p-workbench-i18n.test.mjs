import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { loadPlaywright } from './lib.mjs';
import { checkLanguages } from './p-workbench-i18n.mjs';

const base = 'https://workbench.example';
let browser;
before(async () => {
  browser = await loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
});
after(async () => browser?.close());

// Serve only the anonymous login document. Observe the browser before the page writes anything.
function fixture(visits, change = '') {
  return {
    async newPage(options) {
      const page = await browser.newPage(options);
      page.setDefaultTimeout(4000);
      await page.exposeFunction('observe', (...args) => visits.push(args));
      await page.route('**/*', async route => {
        const request = route.request();
        if (request.method() !== 'GET' || request.url() !== base + '/login') {
          visits.push([request.method(), request.url()]);
          return route.abort();
        }
        await route.fulfill({ contentType: 'text/html; charset=utf-8', body: `
          <main><h1></h1><label for="email">邮箱地址</label><input id="email"></main>
          <script>
            const stored = localStorage.getItem('lang');
            const reload = performance.getEntriesByType('navigation')[0].type === 'reload';
            observe(navigator.language, stored, reload);
            const choice = stored === '"en-US"' || stored === '"fr-FR"'
              ? JSON.parse(stored) : 'zh-Hans';
            localStorage.setItem('lang', JSON.stringify(choice));
            const lang = choice === 'zh-Hans' ? 'zh-CN' : choice.slice(0, 2);
            document.documentElement.lang = lang;
            const heading = document.querySelector('h1');
            heading.textContent = { 'zh-CN': '欢迎回来', en: 'Welcome back', fr: 'Content de te revoir' }[lang];
            ${change}
          </script>` });
      });
      return page;
    },
  };
}

test('isolated bare and empty preferences, then real reloads for explicit choices', async () => {
  const visits = [];
  await checkLanguages(fixture(visits, "navigator.sendBeacon('/api/auth/refresh')"), base);
  assert.deepEqual(visits, [
    ['en', null, false],
    ['fr', null, false],
    ['fr', 'en', false],
    ['fr', '"en-US"', false],
    ['fr', '"en-US"', true],
    ['en', '"fr-FR"', false],
    ['en', '"fr-FR"', true],
  ]);
});

for (const [problem, change, reason] of [
  ['browser language overrides the default', 'document.documentElement.lang = navigator.language', 'TimeoutError'],
  ['upstream heading replaces the brand', "heading.textContent = '欢迎'", 'TimeoutError'],
  ['upstream email label with correct heading', "document.querySelector('label').textContent = '邮箱'", 'AssertionError'],
  ['raw key elsewhere on the login page', "document.body.append('com_auth_password')", 'AssertionError'],
  ['raw placeholder', `document.body.insertAdjacentHTML('beforeend', '<input placeholder="com_auth_password">')`, 'AssertionError'],
  ['stored region lost on refresh', "if (reload) localStorage.setItem('lang', JSON.stringify(lang))", 'AssertionError'],
  ['language reset on refresh', "if (reload) document.documentElement.lang = 'zh-CN'", 'TimeoutError'],
]) {
  test('rejects ' + problem, async () => {
    await assert.rejects(checkLanguages(fixture([], change), base), error => error.cause?.name === reason);
  });
}
