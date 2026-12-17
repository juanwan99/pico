import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import en from '../../apps/librechat/client/src/locales/pico/en.override.json' with { type: 'json' };
import zh from '../../apps/librechat/client/src/locales/pico/zh-Hans.brand.json' with { type: 'json' };
import { loadPlaywright } from './lib.mjs';
import { checkLanguages } from './p-workbench-i18n-live.mjs';

let browser;
before(async () => {
  browser = await loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
});
after(async () => browser?.close());

test('uses the drill-only login gate before visiting the workbench', () => {
  const script = fileURLToPath(new URL('./p-workbench-i18n-live.mjs', import.meta.url));
  const run = spawnSync(process.execPath, [script, '--base-url', 'https://workbench.example',
    '--edu-login', 'teacher', '--edu-school', 'other'], { encoding: 'utf8', env: {} });
  assert.equal(run.status, 1);
  assert.match(run.stderr, /演练校/);
});

async function exercise(t, change = '', initial = 'fr-FR') {
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(1500);
  const visits = [];
  await page.exposeFunction('observe', (...args) => visits.push(args));
  await page.route('**/*', route => route.fulfill({
    contentType: 'text/html; charset=utf-8',
    body: `
      <textarea id="pico-wb-home-input"></textarea>
      <button data-testid="nav-user" onclick="menu.hidden=false">Account</button>
      <button id="menu" hidden data-testid="nav-settings" onclick="settings.showModal()">Settings</button>
      <dialog id="settings">
        <button aria-labelledby="language-selector-label" onclick="options.hidden=false">Language</button>
        <div id="options" role="listbox" hidden>
          <button role="option" data-theme="en-US">English</button>
          <button role="option" data-theme="zh-Hans">中文</button>
          <button role="option" data-theme="fr-FR">Français</button>
        </div>
      </dialog>
      <dialog id="shortcuts"><span id="label"></span></dialog>
      <script>
        const initial = ${JSON.stringify(initial)};
        const reload = performance.getEntriesByType('navigation')[0].type === 'reload';
        function apply(value) {
          localStorage.setItem('lang', JSON.stringify(value));
          document.cookie = 'lang=' + value + '; path=/';
          document.documentElement.lang = value === 'zh-Hans' ? 'zh-CN' : value.slice(0, 2);
          label.textContent = value === 'en-US'
            ? ${JSON.stringify(en.com_nav_stop_generating)} : ${JSON.stringify(zh.com_nav_stop_generating)};
          ${change}
        }
        const saved = JSON.parse(localStorage.getItem('lang')) ?? initial;
        observe('visit', saved, reload);
        apply(saved);
        options.onclick = event => {
          const choice = event.target.dataset.theme;
          observe('select', choice);
          apply(choice);
          options.hidden = true;
        };
        document.onkeydown = event => {
          if (event.ctrlKey && event.shiftKey && event.code === 'Slash') shortcuts.showModal();
        };
      </script>`,
  }));
  await page.route('**/login', route => route.fulfill({
    contentType: 'text/html',
    body: `<main>Login</main><script>
      const locale = JSON.parse(localStorage.lang);
      observe('login', locale, document.cookie);
      document.documentElement.lang = locale.slice(0, 2);
    </script>`,
  }));
  await page.goto('https://workbench.example/c/new');
  const report = await checkLanguages(page, async () => {});
  const stored = await page.evaluate(() => [JSON.parse(localStorage.lang), document.cookie]);
  return { visits, report, stored };
}

test('chooses English in settings, reloads, switches back, then restores the previous locale', async t => {
  const { visits, report, stored } = await exercise(t);
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.deepEqual(report.checks.map(row => row.status), ['PASS', 'PASS']);
  assert.deepEqual(visits.filter(([kind]) => kind === 'select'), [
    ['select', 'en-US'], ['select', 'zh-Hans'],
  ]);
  assert.ok(visits.some(([kind, value, reload]) => kind === 'visit' && value === 'en-US' && reload));
  assert.deepEqual(stored, ['fr-FR', 'lang=fr-FR']);
});

test('expired login on English reload fails the check but restores both preferences before reload', async t => {
  const { visits, report, stored } = await exercise(t, `
    if (reload && saved === 'en-US') {
      document.querySelector('#pico-wb-home-input').remove();
      location.replace('/login');
    }
  `);
  assert.equal(report.checks[0].status, 'FAIL');
  assert.equal(report.exitCode, 1);
  assert.deepEqual(stored, ['fr-FR', 'lang=fr-FR']);
  assert.deepEqual(visits.filter(([kind]) => kind === 'login'), [
    ['login', 'en-US', 'lang=en-US'], ['login', 'fr-FR', 'lang=fr-FR'],
  ]);
  assert.equal(report.cleanup, 'PASS');
});

test('a Chinese start ends in Chinese', async t => {
  const { report, stored } = await exercise(t, '', 'zh-Hans');
  assert.equal(report.exitCode, 0, JSON.stringify(report));
  assert.deepEqual(stored, ['zh-Hans', 'lang=zh-Hans']);
});

for (const [name, change, index] of [
  ['raw key on English home', "if (value === 'en-US') document.body.append('com_auth_password')", 0],
  ['raw placeholder', "if (value === 'en-US') document.querySelector('textarea').placeholder = 'com_ui_task_input_placeholder'", 0],
  ['upstream English after reload', "if (reload && value === 'en-US') label.textContent = 'Stop generating'", 0],
  ['English remains after switching back', `if (value === 'zh-Hans' && saved === 'en-US') label.textContent = ${JSON.stringify(en.com_nav_stop_generating)}`, 1],
]) {
  test('rejects ' + name + ' and still restores the previous language', async t => {
    const { report, stored } = await exercise(t, change);
    assert.equal(report.exitCode, 1);
    assert.equal(report.checks[index].status, 'FAIL');
    assert.equal(report.cleanup, 'PASS');
    assert.deepEqual(stored, ['fr-FR', 'lang=fr-FR']);
  });
}

test('lost restoration fails the run despite two successful language checks', async t => {
  const { report } = await exercise(t, `
    if (reload && saved === initial) localStorage.setItem('lang', '"zh-Hans"');
  `);
  assert.deepEqual(report.checks.map(row => row.status), ['PASS', 'PASS']);
  assert.equal(report.cleanup, 'FAIL');
  assert.equal(report.exitCode, 1);
});
