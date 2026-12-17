#!/usr/bin/env node
/** #1612 · exercise the original reply again after editing its Word document. */
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import {
  conversationFiles, normalizeArtifactLinkName,
} from '../../apps/librechat/client/src/utils/picoLatestArtifacts.ts';
import { PICO_PENDING_PREVIEW_EVENT } from '../../apps/librechat/client/src/utils/picoOpenInPane.ts';
import {
  ROOT, eduPassword, loadPlaywright, loginWithEdu, sendPrompt, shot, writeJson,
} from './lib.mjs';
import { createAuthSync } from './p-1464-open-url-live.mjs';
import {
  acquireAccount, deleteCreated, runChecks, successfulSubmission,
} from './p-workbench-ui-live.mjs';

const lesson = '单元教案.docx';
const practice = '课堂练习.docx';
const desktop = { width: 1440, height: 960 };
const narrowWidth = 900;
const fileButton = 'button[data-testid="pico-artifact-file-link"]';
const createPrompt = `请实际制作并交付两个简短的 Word 文件，分别是 ${lesson}（写一句分数教学目标）和${practice}（写一道分数练习题）。每份正文至少 30 字。回复中请写「已做好 **${lesson}** 和 \`${practice}\`」，再用粗体写一个未制作的文件名、用行内代码写一个代码片段作对照。`;

export function checkButtons(nodes, byFilename) {
  return nodes.filter(node => node.button).map(({ text }) => {
    const label = text.trim();
    const name = normalizeArtifactLinkName(label);
    assert.ok(byFilename.has(name));
    if (label.toLowerCase() !== name) {
      // Match PicoArtifactLinkContext's path rules without rejecting spaces inside directories.
      const dirs = label.split(/[\\/]/).slice(0, -1);
      assert.doesNotMatch(label, /[\r\n]|\s[\\/]|[\\/]\s/);
      assert.doesNotMatch(dirs[0],
        /^(?:请查看|已生成|python3?|node|deno|bun|tsx|bash|sh|zsh|ruby|perl|php|Rscript)\s|：/);
      for (const [index, dir] of dirs.entries()) {
        assert.ok(dir || index === 0);
        assert.ok(!byFilename.has(dir.toLowerCase()));
        assert.doesNotMatch(dir, /[^.]\.[a-z][a-z0-9]*$/i);
      }
    }
    return name;
  });
}

export async function clickForPreview(button, expectedId) {
  // A remounted panel can fetch the right file automatically, even if the click only opened it.
  const pending = await button.page().evaluateHandle(eventName => {
    let id;
    const record = event => { id = event.detail; };
    window.addEventListener(eventName, record, { once: true });
    return () => {
      window.removeEventListener(eventName, record);
      return id;
    };
  }, PICO_PENDING_PREVIEW_EVENT);
  let id;
  try {
    await button.click();
  } finally {
    id = await pending.evaluate(stop => stop());
    await pending.dispose();
  }
  assert.equal(id, expectedId);
}

export async function readBody(page) {
  return page.locator('.agent-turn .message-content')
    .locator(`${fileButton}, strong, code:not(pre *)`)
    .evaluateAll(nodes => nodes.map(node => {
      const button = node.closest('button, [role="button"]');
      return { text: (button ?? node).innerText, button: !!button };
    }));
}

export async function runBodyChecks(page, base, token, out) {
  const created = new Set();
  const initial = 'Bearer ' + token;
  const headers = { authorization: initial };
  const auth = createAuthSync(page, base, headers);
  const marker = 'PICO-' + randomBytes(8).toString('hex');
  const capture = file => shot(page, path.join(out, file), { allowSmall: true });
  const replies = page.locator('.message-render .agent-turn');
  const links = replies.first().locator('.message-content').locator(fileButton);
  const panel = page.getByTestId('result-panel');
  const preview = panel.getByTestId('artifact-pane-preview');
  let a, original, updated, firstBody, afterEdit;

  async function ledger(id) {
    await auth.waitForIdle();
    const url = base + '/api/pico/v1/artifacts?conversation_id=' + encodeURIComponent(id);
    const response = await page.request.get(url, { headers });
    assert.ok(response.ok());
    const { artifacts } = await response.json();
    assert.ok(Array.isArray(artifacts));
    return conversationFiles([], artifacts).byFilename;
  }

  async function newChat(prompt) {
    await page.locator('#pico-wb-home-input').waitFor();
    return successfulSubmission(page, () => sendPrompt(page, prompt), created);
  }

  async function finished(id, turn) {
    const timeout = 360000;
    await page.waitForURL(base + '/c/' + id);
    await replies.nth(turn).locator('.message-content').filter({ hasText: /\S/ }).first()
      .waitFor({ timeout });
    await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor({ timeout });
    await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
  }

  async function originalButtons() {
    for (const name of [lesson, practice]) {
      const link = links.filter({ hasText: name }).first();
      await link.click({ trial: true });
      assert.equal(normalizeArtifactLinkName(await link.innerText()), name);
    }
  }

  async function openLesson(button, files, expectedText) {
    // A previous preview or a model-initiated open cannot certify the click.
    if (await preview.isVisible()) {
      await preview.getByRole('button', { name: '关闭预览' }).click();
      await preview.waitFor({ state: 'hidden' });
    }
    const file = files.get(lesson);
    assert.ok(file);
    const [request] = await Promise.all([
      page.waitForRequest(req => req.url().startsWith(base + '/api/pico/v1/artifacts/') &&
        req.url().endsWith('/content?preview=1')),
      page.viewportSize().width <= narrowWidth ? clickForPreview(button, file.id) : button.click(),
    ]);
    assert.equal(request.url(), base + '/api/pico/v1/artifacts/' + file.id + '/content?preview=1');
    await panel.waitFor();
    await preview.locator('p').first().getByText(lesson, { exact: true }).waitFor();
    const office = preview.getByTestId('artifact-office-iframe');
    await office.waitFor();
    if (expectedText) {
      await office.contentFrame().getByText(expectedText).first().waitFor();
    }
  }

  async function closedPanel() {
    if (await panel.isVisible()) await panel.getByTestId('result-panel-close').click();
    await page.getByTestId('result-panel-toggle').waitFor();
    await panel.waitFor({ state: 'hidden' });
  }

  const lessonButton = links.filter({ hasText: lesson }).first();
  const actions = {
    async '01-two-files'(row) {
      row.step = 'create-A';
      a = await newChat(createPrompt);
      await finished(a, 0);
      row.step = 'both-buttons';
      await originalButtons();
      original = await ledger(a);
      firstBody = await readBody(page);
      await capture('01-before-click.png');
      row.step = 'open-first';
      await openLesson(lessonButton, original);
    },
    async '02-latest-version'(row) {
      assert.ok(original);
      row.step = 'edit-A';
      await sendPrompt(page, `请实际修改刚才的 ${lesson}，在正文第一行单独写入 ${marker}，保存并交付同名新版。回复用粗体写出文件名。`);
      await finished(a, 1);
      updated = await ledger(a);
      row.step = 'original-button-new-content';
      await openLesson(lessonButton, updated, marker);
    },
    async '03-ledger'(row) {
      assert.ok(updated);
      afterEdit = await readBody(page);
      row.step = 'before-edit';
      row.buttonsBefore = checkButtons(firstBody, original).length;
      row.step = 'after-edit';
      row.buttonsAfter = checkButtons(afterEdit, updated).length;
    },
    async '04-reload'(row) {
      assert.ok(updated);
      row.step = 'reload-A';
      await page.reload({ waitUntil: 'domcontentloaded' });
      await finished(a, 1);
      await originalButtons();
      row.step = 'all-reply-buttons';
      const restored = checkButtons(await readBody(page), updated);
      assert.deepEqual(restored.sort(), checkButtons(afterEdit, updated).sort());
      row.step = 'reopen-after-reload';
      await openLesson(lessonButton, updated, marker);
    },
    async '05-narrow'(row) {
      assert.ok(updated);
      row.step = 'closed-rail';
      await closedPanel();
      await page.setViewportSize({ width: narrowWidth, height: desktop.height });
      await closedPanel();
      row.step = 'body-button';
      await openLesson(lessonButton, updated, marker);
      await capture('05-body.png');
      row.step = 'delivery-strip';
      await closedPanel();
      await page.getByTestId('main-delivery-toggle').click();
      const item = page.getByTestId('main-delivery-item').filter({
        has: page.getByText(lesson, { exact: true }),
      });
      await openLesson(item.getByTestId('main-delivery-open'), updated, marker);
    },
    async '06-empty'(row) {
      row.step = 'create-E';
      await page.setViewportSize(desktop);
      await page.goto(base + '/c/new', { waitUntil: 'domcontentloaded' });
      const e = await newChat('只用纯文本回复一句「收到。」不要生成任何文件。');
      assert.notEqual(e, a);
      await finished(e, 0);
      row.step = 'no-files-or-buttons';
      const empty = await ledger(e);
      assert.equal(empty.size, 0);
      assert.deepEqual(checkButtons(await readBody(page), empty), []);
    },
  };

  return runChecks(actions, capture, async () => {
    try {
      if (created.size) await auth.refreshHeaders(initial);
      await deleteCreated(page.request, base, headers, created);
    } finally {
      auth.dispose();
    }
  });
}

async function main() {
  const { values } = parseArgs({ options: {
    'base-url': { type: 'string' },
    'edu-login': { type: 'string' },
    'edu-school': { type: 'string' },
  } });
  const base = new URL(values['base-url']).origin;
  const edu = {
    eduBase: 'https://edu.weiyuji.cn', loginName: values['edu-login'], school: values['edu-school'],
  };
  const out = path.join(ROOT, '.gpt-out/workbench-body-file-link-live');
  let lock, browser;
  let stage = 'drill-account';
  try {
    eduPassword(edu);
    lock = await acquireAccount(edu.loginName, out);
    stage = 'browser';
    browser = await loadPlaywright().chromium.launch({
      executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    });
    const page = await browser.newPage({ viewport: desktop, locale: 'zh-CN', colorScheme: 'light' });
    // Edu SSO to the first session refresh can take ~50 s from an overseas runner; same as p-workbench-i18n.
    page.setDefaultTimeout(120_000);
    stage = 'login';
    const token = await loginWithEdu(page, base, edu);
    stage = 'checks';
    const report = await runBodyChecks(page, base, token, out);
    for (const { status, name, step } of report.checks) console.log(status, name, step ?? '');
    console.log(report.cleanup, 'cleanup');
    stage = 'report';
    writeJson(path.join(out, 'REPORT.json'), report);
    return report.exitCode;
  } catch (error) {
    console.error('FAIL', stage, stage === 'drill-account' ? error.message : error.name);
    return 1;
  } finally {
    lock?.close();
    await browser?.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().then(status => { process.exitCode = status; }).catch(() => {
    console.error('FAIL --base-url <工作台地址> --edu-login <drill.*> --edu-school <建校演练校 id>');
    process.exitCode = 1;
  });
}
