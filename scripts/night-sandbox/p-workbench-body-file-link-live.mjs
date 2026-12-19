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
  acquireAccount, deleteCreated, openChat, prepareCleanup, runChecks, successfulSubmission,
} from './p-workbench-ui-live.mjs';

const lesson = '单元教案.docx';
const practice = '课堂练习.docx';
const desktop = { width: 1440, height: 960 };
const narrowWidth = 900;
const fileButton = 'button[data-testid="pico-artifact-file-link"]';
const own = '本会话对照.docx';
const derived = [
  { title: '计划.md', kind: 'plan' }, { title: '回复摘要', kind: 'doc' },
  { title: '资料全文.txt', kind: 'kb_text' }, { title: '教材摘录.txt', kind: 'edu_excerpt' },
];
// 60 files stay below the 80-item conversation page, so no older task is read.
const many = Array.from({ length: 60 }, (_, i) =>
  `长任务文件-${i + 1}.${['docx', 'xlsx', 'pptx', 'md'][i % 4]}`);
// Every name must be a button within one ledger poll (LIVE_POLL_MS = 2000 in usePicoTaskLedger),
// counted from the last rewritten response before that, so network and server time are excluded.
const RENDER_LIMIT_MS = 2000;
const plainPrompt = '只用纯文本回复一句「收到。」不要生成任何文件。';
const createPrompt = `请实际制作并交付两个简短的 Word 文件，分别是 ${lesson}（写一句分数教学目标）和${practice}（写一道分数练习题）。每份正文至少 30 字。回复中请写「已做好 **${lesson}** 和 \`${practice}\`」（文件名不要加链接），再用粗体写一个未制作的文件名、用行内代码写一个代码片段作对照。`;

// The runner delivers from /workspace/outputs/. Keep all directories below that root.
function outputPath(value) {
  return value.trim().toLowerCase().replaceAll('\\', '/').replace(/^(?:\/workspace\/)?outputs\//, '');
}

export function checkButtons(nodes, byFilename) {
  return nodes.filter(node => node.button).map(({ text }) => {
    const name = normalizeArtifactLinkName(text);
    const file = byFilename.get(name);
    assert.ok(file);
    if (text.trim().toLowerCase() !== name) {
      assert.equal(outputPath(text), outputPath(file.user_label || file.title));
    }
    return name;
  });
}

export function parseOptions(args) {
  const { values } = parseArgs({ args, options: {
    'base-url': { type: 'string' },
    'edu-login': { type: 'string' },
    'edu-login2': { type: 'string', default: 'drill.t702' },
    'edu-school': { type: 'string' },
    out: { type: 'string', default: path.join(ROOT, '.gpt-out/workbench-body-file-link-live') },
  } });
  const edu = {
    eduBase: 'https://edu.weiyuji.cn', loginName: values['edu-login'], school: values['edu-school'],
  };
  const edu2 = { ...edu, loginName: values['edu-login2'] };
  return { base: new URL(values['base-url']).origin, edu, edu2, out: values.out };
}

export function rewriteKind(base, target, method, href) {
  const url = new URL(href);
  if (method !== 'GET' || url.origin !== base) return null;
  if (url.pathname === '/api/messages/' + target) return 'messages';
  if (url.pathname === '/api/share/' + target) return 'share';
  const query = '?' + new URLSearchParams({ conversation_id: target });
  return url.pathname === '/api/pico/v1/artifacts' && url.search === query ? 'artifacts' : null;
}

function withReply(messages, text) {
  const index = messages.findLastIndex(message => !message.isCreatedByUser);
  assert.ok(index >= 0);
  return messages.with(index, { ...messages[index], text, content: [{ type: 'text', text }] });
}

// Fixture files exist from the first read and belong to no run, so nothing opens by itself.
export function rewriteBody(kind, body, { reply, files }) {
  if (kind === 'share') return { ...body, messages: withReply(body.messages, reply) };
  if (kind === 'messages') return withReply(body, reply);
  const fake = files.map((file, i) => {
    const { title, kind = title.split('.').pop() } = typeof file === 'string' ? { title: file } : file;
    return { id: 'link-check-' + i, kind, title, run_id: null };
  });
  return { ...body, artifacts: [...fake, ...body.artifacts] };
}

// Only the named reads of one conversation or share are rewritten; everything else goes on.
export async function rewrite(page, base, target, fixture) {
  const seen = {};
  const match = url => !!rewriteKind(base, target, 'GET', url.href);
  const handle = async route => {
    const kind = rewriteKind(base, target, route.request().method(), route.request().url());
    if (!kind) return route.fallback();
    const response = await route.fetch();
    if (!response.ok()) return route.fulfill({ response });
    const json = rewriteBody(kind, await response.json(), fixture);
    await route.fulfill({ status: response.status(), json });
    (seen[kind] ??= { at: [], body: json }).at.push(performance.now());
  };
  await page.route(match, handle);
  return { seen, stop: () => page.unroute(match, handle) };
}

const linked = seen => conversationFiles([], seen.artifacts.body.artifacts).byFilename;

export function mention(names) {
  return names.map((name, i) => i % 2 ? `- \`${name}\`` : `- **${name}**`).join('\n');
}

export function checkMentions(nodes, buttons, plain) {
  const found = name => nodes.filter(({ text }) =>
    normalizeArtifactLinkName(text) === normalizeArtifactLinkName(name));
  for (const name of buttons) assert.ok(found(name).some(node => node.button), name);
  for (const name of plain) {
    assert.ok(found(name).length && found(name).every(node => !node.button), name);
  }
}

// A finished chat reads again on its short tail and drops a read the next one replaced,
// so start from the last response each kind delivered before every name showed.
export function renderMs(seen, done) {
  assert.ok(seen.messages && seen.artifacts);
  const last = ({ at }) => Math.max(...at.filter(time => time <= done));
  return done - Math.max(last(seen.messages), last(seen.artifacts));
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

// Signing out makes the page check its session once more. Wait for that reply here,
// or the next sign-in can take it for its own session check.
export async function signOut(page, base) {
  await page.getByTestId('nav-user').click();
  const [logout] = await Promise.all([
    page.waitForResponse(res => res.url() === base + '/api/auth/logout'),
    page.waitForResponse(res => res.url() === base + '/api/auth/refresh' && res.request().method() === 'POST'),
    page.getByRole('menuitem', { name: /^(退出登录|注销)$/ }).click(),
  ]);
  assert.ok(logout.ok());
}

export async function runBodyChecks(page, base, token, out, edu2) {
  const created = new Set();
  const createdB = new Set();
  const initial = 'Bearer ' + token;
  const headers = { authorization: initial };
  const auth = createAuthSync(page, base, headers);
  const marker = 'PICO-' + randomBytes(8).toString('hex');
  const capture = file => shot(page, path.join(out, file), { allowSmall: true });
  const replies = page.locator('.message-render .agent-turn');
  const links = replies.first().locator('.message-content').locator(fileButton);
  const panel = page.getByTestId('result-panel');
  const preview = panel.getByTestId('artifact-pane-preview');
  const buttonFor = name => page.locator('.agent-turn .message-content').locator(fileButton)
    .filter({ hasText: name }).first();
  const sidebarTitle = id => page.getByTestId('sidebar-task-history').locator('.ReactVirtualized__List')
    .getByTestId('convo-item').filter({ has: page.locator('[id="conversation-menu-' + id + '"]') })
    .getByTestId('convo-title');
  const switchTo = id => openChat(page, base, id, () => sidebarTitle(id).click());
  let a, e, original, updated, firstBody, afterEdit, cleanedA, cleanupB;

  async function ledger(id) {
    await auth.waitForIdle();
    const url = base + '/api/pico/v1/artifacts?conversation_id=' + encodeURIComponent(id);
    const response = await page.request.get(url, { headers });
    assert.ok(response.ok());
    const { artifacts } = await response.json();
    assert.ok(Array.isArray(artifacts));
    return conversationFiles([], artifacts).byFilename;
  }

  async function newChat(prompt, ids = created) {
    await page.locator('#pico-wb-home-input').waitFor();
    return successfulSubmission(page, () => sendPrompt(page, prompt), ids);
  }

  // A must be gone before its teacher logs out; the share goes with the conversation.
  const cleanupA = () => cleanedA ??= (async () => {
    try {
      if (created.size) await auth.refreshHeaders(initial);
      await deleteCreated(page.request, base, headers, created);
    } finally {
      auth.dispose();
    }
  })();

  // The reply names `names` and `own`; only `own` (plus `files`) is in this conversation's ledger.
  async function plainNames(target, names, files = []) {
    const { seen, stop } = await rewrite(page, base, target, {
      reply: mention([...names, own]), files: [...files, own],
    });
    try {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await buttonFor(own).waitFor();
      const nodes = await readBody(page);
      checkMentions(nodes, [own], names);
      checkButtons(nodes, linked(seen));
    } finally {
      await stop();
    }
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
      e = await newChat(plainPrompt);
      assert.notEqual(e, a);
      await finished(e, 0);
      row.step = 'no-files-or-buttons';
      const empty = await ledger(e);
      assert.equal(empty.size, 0);
      assert.deepEqual(checkButtons(await readBody(page), empty), []);
    },
    async '07-multi-session'(row) {
      assert.ok(a && e);
      const { seen, stop } = await rewrite(page, base, e, {
        reply: mention([lesson, practice, own]), files: [own],
      });
      try {
        row.step = 'A-buttons';
        await switchTo(a);
        await originalButtons();
        row.step = 'B-plain';
        await switchTo(e);
        await buttonFor(own).waitFor();
        const nodes = await readBody(page);
        checkMentions(nodes, [own], [lesson, practice]);
        checkButtons(nodes, linked(seen));
        await capture('07-multi-session-B.png');
        row.step = 'A-buttons-again';
        await switchTo(a);
        await originalButtons();
      } finally {
        await stop();
      }
    },
    async '08-derived'(row) {
      assert.ok(a);
      row.step = 'derived-plain';
      await plainNames(a, derived.map(file => file.title), derived);
    },
    async '09-many-files'(row) {
      assert.ok(e);
      const { seen, stop } = await rewrite(page, base, e, { reply: mention(many), files: many });
      try {
        row.step = 'all-buttons';
        const [done] = await Promise.all([
          page.waitForFunction(names => {
            const shown = new Set(Array.from(document.querySelectorAll(
              '.agent-turn .message-content button[data-testid="pico-artifact-file-link"]',
            ), node => node.innerText.trim()));
            return names.every(name => shown.has(name));
          }, many, { polling: 'raf' }).then(() => performance.now()),
          switchTo(e),
        ]);
        row.renderMs = Math.round(renderMs(seen, done));
        assert.ok(row.renderMs <= RENDER_LIMIT_MS);
        const nodes = await readBody(page);
        checkMentions(nodes, many, []);
        checkButtons(nodes, linked(seen));
      } finally {
        await stop();
      }
    },
    async '10-share'(row) {
      assert.ok(a);
      const errors = [];
      const record = error => errors.push(error.name);
      let share, stop;
      try {
        row.step = 'create-share';
        await auth.waitForIdle();
        const response = await page.request.post(base + '/api/share/' + a, { headers, data: {} });
        assert.ok(response.ok());
        ({ shareId: share } = await response.json());
        assert.ok(share);
        ({ stop } = await rewrite(page, base, share, { reply: mention([lesson, practice]) }));
        page.on('pageerror', record);
        row.step = 'open-share';
        await page.goto(base + '/share/' + share, { waitUntil: 'domcontentloaded' });
        await page.locator('.agent-turn .message-content').getByText(lesson).first().waitFor();
        row.step = 'plain-names';
        checkMentions(await readBody(page), [], [lesson, practice]);
        assert.equal(await page.locator(fileButton).count(), 0);
        assert.deepEqual(errors, []);
      } finally {
        page.off('pageerror', record);
        await stop?.();
        if (share) {
          await auth.waitForIdle();
          assert.ok((await page.request.delete(base + '/api/share/' + share, { headers })).ok());
        }
      }
    },
    async '11-identity'(row) {
      row.step = 'clean-A';
      await cleanupA();
      row.step = 'logout-A';
      await page.goto(base + '/c/new', { waitUntil: 'domcontentloaded' });
      await signOut(page, base);
      row.step = 'login-B';
      const tokenB = await loginWithEdu(page, base, edu2);
      cleanupB = prepareCleanup(page, base, tokenB, createdB);
      row.step = 'create-B';
      const b = await newChat(plainPrompt, createdB);
      await finished(b, 0);
      row.step = 'A-names-plain';
      await plainNames(b, [lesson, practice]);
    },
  };

  return runChecks(actions, capture, async () => {
    try {
      await cleanupA();
    } finally {
      await cleanupB?.();
    }
  });
}

async function main() {
  const { base, edu, edu2, out } = parseOptions(process.argv.slice(2));
  let lock, lock2, browser;
  let stage = 'drill-account';
  try {
    eduPassword(edu);
    eduPassword(edu2);
    lock = await acquireAccount(edu.loginName, out);
    // acquireAccount also locks its directory, so the second teacher locks a subdirectory.
    lock2 = await acquireAccount(edu2.loginName, path.join(out, 'edu-login2'));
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
    const report = await runBodyChecks(page, base, token, out, edu2);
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
    lock2?.close();
    await browser?.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().then(status => { process.exitCode = status; }).catch(() => {
    console.error('FAIL --base-url <工作台地址> --edu-login <drill.*> --edu-school <建校演练校 id> [--edu-login2 <drill.*>] [--out <目录>]');
    process.exitCode = 1;
  });
}
