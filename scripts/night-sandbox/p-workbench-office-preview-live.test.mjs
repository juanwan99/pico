import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { loadPlaywright } from './lib.mjs';
import {
  assertPreviewFrame, buildPptx, buildXlsx, copy, fixtures,
} from './p-workbench-office-preview-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-office-preview-live.mjs', import.meta.url));
const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');

function checkRegistration(dailyText) {
  const lines = dailyText.split('\n');
  const matches = lines.filter(line => line.startsWith('p-workbench-office-preview-live · '));
  assert.equal(matches.length, 1);
  const at = lines.indexOf(matches[0]);
  assert.ok(at > 0 && at < lines.findIndex(line => line.startsWith('p-workbench-ask-late-live · ')));
  const [name, card, command] = matches[0].split(' · ');
  assert.equal(card, '#1901');
  const ref = lines.find(line => line.startsWith('p-workbench-ui-live · ')).split(' · ')[2];
  assert.equal(command, ref.replace('p-workbench-ui-live', name));
}

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-office-preview-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  for (const [login, env, error] of [['drill.t701', {}, /ACCEPT_PASSWORD_DRILL_T701/],
    ['teacher', { EDU_ACCEPT_PASSWORD: 'private-value' }, /演练校/]]) {
    const result = cli(['--base-url', 'https://invalid.example', '--edu-login', login, '--edu-school', DRILL_SCHOOL_ID], env);
    assert.equal(result.status, 1);
    assert.match(result.stderr, error);
    assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
  }
});

test('daily entry uses the same drill command, ahead of ask-late, with fault counterexamples', () => {
  const daily = read('scripts/acceptance-daily.txt');
  checkRegistration(daily);
  const row = daily.split('\n').find(line => line.startsWith('p-workbench-office-preview-live · '));
  for (const bad of [
    daily.split('\n').filter(l => l !== row).join('\n'),
    `${daily.trimEnd()}\n${row}\n`,
    daily.replace('#1901', '#9999'),
    daily.replace('p-workbench-office-preview-live.mjs', 'other.mjs'),
  ]) assert.throws(() => checkRegistration(bad));
});

test('copy, limits, selectors and OOXML fixtures match product source', () => {
  const previewPy = read('services/orchestrator/pico_orchestrator/office/preview.py');
  const panelTsx = read('apps/librechat/client/src/components/Chat/ResultPanel.tsx');
  const limit = name => previewPy.match(new RegExp(`^${name} = (\\d+)$`, 'm'))?.[1];
  const [maxSlides, maxRows, maxCols] = ['_MAX_SLIDES', '_MAX_XLSX_ROWS', '_MAX_XLSX_COLS'].map(limit);
  assert.ok(maxSlides && maxRows && maxCols);
  for (const text of [
    `<aside class='deck-note'>${copy.pptxNote('{total_slides}').replace(maxSlides, '{_MAX_SLIDES}')}</aside>`,
    `<p class='preview-note'>${copy.xlsxTrunc.replace(maxRows, '{_MAX_XLSX_ROWS}').replace(maxCols, '{_MAX_XLSX_COLS}')}</p>`,
    `<p class='preview-note'>${copy.xlsxSheets('{sheet_count}')}</p>`,
    `<p>${copy.emptySheet}</p>`,
  ]) assert.ok(previewPy.includes(text), text);
  for (const text of ['data-testid="result-panel"', 'data-testid="artifact-pane-preview"',
    "data-testid={officePreview ? 'artifact-office-iframe' : 'artifact-html-iframe'}", copy.closePreview]) {
    assert.ok(panelTsx.includes(text), text);
  }
  assert.ok(read('apps/librechat/client/src/components/Chat/Messages/Content/MarkdownComponents.tsx').includes('pico-artifact-file-link'));
  assert.ok(read('apps/librechat/client/src/components/Chat/Input/ComposerPlusMenu.tsx').includes('data-testid="composer-plus"'));
  assert.equal(fixtures.length, 8);
  for (const item of fixtures) assert.equal(item.build().subarray(0, 2).toString('ascii'), 'PK', item.key);
  assert.ok(buildPptx(25).includes('ppt/slides/slide25.xml'));
  assert.ok(buildXlsx([['总表', [['a']]], ['附表一', [['b']]], ['附表二', [['c']]]]).includes('xl/worksheets/sheet3.xml'));
});

test('real Chromium iframe assertions pass valid HTML and catch missing, false-positive or script-injected HTML', async () => {
  const { chromium } = loadPlaywright();
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try {
    const page = await browser.newPage();
    const mount = async html => {
      await page.setContent('<div data-testid="artifact-pane-preview" data-kind="office"><iframe data-testid="artifact-office-iframe" sandbox=""></iframe></div>');
      await page.getByTestId('artifact-office-iframe').evaluate((el, doc) => { el.srcdoc = doc; }, html);
      const frame = page.getByTestId('artifact-office-iframe').contentFrame();
      await frame.locator('.stage').waitFor();
      return frame;
    };
    const byKey = key => fixtures.find(f => f.key === key).expect;
    const slides = n => `<div class='stage'>${Array.from({ length: n }, (_, i) => `<section class='slide' aria-label='第 ${i + 1} 页'>幻灯片-${i + 1}</section>`).join('')}`;
    const rows = Array.from({ length: 40 }, (_, i) => `<tr><td>row-${i + 1}</td><td>${i === 0 ? '&lt;script&gt;alert(1)&lt;/script&gt;' : 'ok'}</td></tr>`).join('');
    const okMulti = `<div class='stage'><article class='page'><table>${rows}</table><p class='preview-note'>${copy.xlsxTrunc}</p><p class='preview-note'>${copy.xlsxSheets(3)}</p></article></div>`;
    const okEmpty = `<div class='stage'><article class='page'><p>${copy.emptySheet}</p></article></div>`;
    for (const [key, good, bad] of [
      ['ppt25', `${slides(24)}<aside class='deck-note'>${copy.pptxNote(25)}</aside></div>`, `${slides(24)}</div>`],
      ['ppt24', `${slides(24)}</div>`, `${slides(24)}<aside class='deck-note'>${copy.pptxNote(24)}</aside></div>`],
      ['xls41Rows3Sheets', okMulti, okMulti.replace(copy.xlsxSheets(3), '')],
      ['xls41Rows3Sheets', okMulti, okMulti.replace('</article>', '<script>alert(1)</script></article>')],
      ['xlsEmpty', okEmpty, okEmpty.replace('</article>', `<p class='preview-note'>${copy.xlsxTrunc}</p></article>`)],
    ]) {
      await assertPreviewFrame(await mount(good), good, byKey(key));
      await assert.rejects(assertPreviewFrame(await mount(bad), bad, byKey(key)));
    }
  } finally {
    await browser.close();
  }
});
