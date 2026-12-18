#!/usr/bin/env node
/** #1727 · switch between two freshly completed drill chats in the same tab. */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { isBookkeepingArtifact, latestOriginals } from '../../apps/librechat/client/src/utils/picoLatestArtifacts.ts';
import {
  ROOT, eduPassword, loadPlaywright, loginWithEdu, sendPrompt, shot, writeJson,
} from './lib.mjs';
import {
  acquireAccount, openChat, prepareCleanup, runChecks, successfulSubmission,
} from './p-workbench-ui-live.mjs';

export function deliveryRun(artifacts, expectFile) {
  const files = latestOriginals(artifacts).filter(item => !isBookkeepingArtifact(item));
  assert.equal(files.length > 0, expectFile);
  if (expectFile) {
    assert.ok(files[0].run_id);
    return files[0].run_id;
  }
}

const painted = page => page.evaluate(() => new Promise(resolve =>
  requestAnimationFrame(() => requestAnimationFrame(resolve))));

// These are single-turn chats. usePicoTaskLedger selects the run and starts
// its first events read before scheduling one immediate and two timed polls.
// Count task reads: a newer tick can cancel a slow poll before /events.
async function lastPoll(page, api, id, pause) {
  const tasksUrl = api + '/tasks?conversation_id=' + id;
  let artifactsRequested = false;
  let polls;
  const last = await page.waitForRequest(request => {
    const url = request.url();
    if (url === api + '/artifacts?conversation_id=' + id) artifactsRequested = true;
    if (artifactsRequested && url.startsWith(api + '/runs/')) polls ??= 0;
    if (polls == null || url !== tasksUrl || ++polls !== 3) return false;
    // Mark the request synchronously, before Playwright dispatches its route.
    if (pause) pause.request = request;
    return true;
  });
  if (pause) return last;
  await finishRead(page, api, last);
}

async function finishRead(page, api, last) {
  const events = await page.waitForRequest(async request => {
    if (!request.url().startsWith(api + '/runs/')) return false;
    const response = await last.response();
    assert.ok(response?.ok());
    const { tasks } = await response.json();
    return request.url() === api + '/runs/' + tasks[0].latest_run.id + '/events';
  });
  const response = await events.response();
  assert.ok(response?.ok());
  assert.ok(Array.isArray((await response.json()).events));
}

async function observeSwitch(page, observations, name, navigate) {
  const monitor = await page.evaluateHandle(() => {
    const selector = '[data-testid="result-panel"]';
    const from = location.pathname;
    let seen = false;
    // The URL can lead the whole view. Keep sampling until the old panel
    // unmounts, including frames with no child-list mutation.
    const outgoing = document.querySelector(selector);
    const alongside = new Set();
    let frame;
    const watchOutgoing = () => {
      if (!outgoing?.isConnected) return;
      // The landing page has no message IDs and can disappear before B renders.
      if (document.getElementById('pico-wb-home-input')) seen = true;
      if (location.pathname !== from) {
        for (const message of document.querySelectorAll('.message-render')) {
          alongside.add(message.id);
        }
      }
      frame = requestAnimationFrame(watchOutgoing);
    };
    watchOutgoing();
    const observer = new MutationObserver(records => {
      // Inspect the added nodes even if they were removed in the same batch.
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (node.matches?.(selector) || node.querySelector?.(selector)) seen = true;
        }
      }
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      // openChat verifies the rendered message IDs against the destination.
      return seen || Array.from(document.querySelectorAll('.message-render'))
        .some(message => alongside.has(message.id));
    };
  });
  try {
    const result = await navigate();
    await painted(page);
    assert.equal(await page.getByTestId('result-panel').count(), 0);
    return result;
  } finally {
    observations[name] = await monitor.evaluate(stop => stop());
    await monitor.dispose();
  }
}

export async function checkSwitches(page, base, token, capture) {
  const api = base + '/api/pico/v1';
  const created = new Set();
  const observations = {};
  const panel = page.getByTestId('result-panel');
  const toggle = page.getByTestId('result-panel-toggle');
  const home = page.locator('#pico-wb-home-input');
  const delivered = page.getByTestId('main-delivery-toggle');
  const completed = page.getByTestId('task-run-bar').getByText(/^已完成/);
  let a, b, run;
  const create = async prompt => {
    await home.waitFor();
    const id = await successfulSubmission(page, () => sendPrompt(page, prompt), created);
    await page.waitForURL(base + '/c/' + id);
    await completed.waitFor({ timeout: 120000 });
    await page.getByTestId('stop-generation-button').waitFor({ state: 'hidden' });
    await page.locator('.agent-turn .message-content').filter({ hasText: /\S/ }).last().waitFor();
    return id;
  };
  const landing = async () => {
    await page.getByTestId('new-chat-button').click();
    await page.waitForURL(base + '/c/new');
    await home.waitFor();
    assert.equal(await panel.count(), 0);
  };
  const select = async (id, pause) => {
    const item = page.getByTestId('sidebar-task-history').getByTestId('convo-item')
      .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') });
    const [pending, response] = await Promise.all([
      lastPoll(page, api, id, pause),
      page.waitForResponse(api + '/artifacts?conversation_id=' + id),
      openChat(page, base, id, () => item.getByTestId('convo-title').click()),
    ]);
    assert.ok(response.ok());
    const runId = deliveryRun((await response.json()).artifacts, id === a);
    await completed.waitFor();
    assert.equal(await delivered.count(), id === a ? 1 : 0);
    return pause ? pending : runId;
  };

  return runChecks({
    async direct(row) {
      row.step = 'createB';
      b = await create('请只用纯文本回复一句“收到”，不要生成文件。');
      assert.equal(await delivered.count(), 0);
      await observeSwitch(page, observations, 'B→首页', landing);
      row.step = 'createA';
      a = await create('请写一个可下载的小文件 通知.txt，内容只有一行“明天上午九点开会”。');
      await delivered.waitFor();
      if (!await panel.isVisible()) await toggle.click();
      await panel.waitFor();
      row.step = 'A→B';
      await observeSwitch(page, observations, row.step, () => select(b));
    },
    async noAutoOpen(row) {
      row.step = 'B→A';
      assert.ok(a);
      assert.equal(page.url(), base + '/c/' + b);
      run = await observeSwitch(page, observations, row.step, () => select(a));
    },
    async viaHome(row) {
      row.step = 'A→首页→B';
      assert.equal(page.url(), base + '/c/' + a);
      await toggle.click();
      await panel.waitFor();
      await observeSwitch(page, observations, row.step, async () => {
        await landing();
        await select(b);
      });
    },
    async manual(row) {
      // Revisit A independently: noAutoOpen must observe the entire first
      // visit, even when the screenshot takes longer than the polling tail.
      assert.ok(run);
      assert.equal(page.url(), base + '/c/' + b);
      row.step = 'refresh';
      // Files are published before /events. Hold the whole final poll.
      const url = api + '/tasks?conversation_id=' + a;
      const pause = { release: Promise.withResolvers() };
      let held;
      const hold = async route => {
        if (route.request() === pause.request) {
          held = route.request();
          await pause.release.promise;
        }
        await route.fallback();
      };
      await page.route(url, hold);
      try {
        const pending = await observeSwitch(page, observations, 'B→A（手动）', () => select(a, pause));
        assert.ok(held === pending);
        row.step = 'expand';
        await toggle.click();
        await panel.waitFor();
        row.step = 'refresh';
        const refresh = Promise.all([
          page.waitForRequest(api + '/artifacts?conversation_id=' + a),
          finishRead(page, api, pending),
        ]);
        pause.release.resolve();
        const [files] = await refresh;
        const response = await files.response();
        assert.ok(response?.ok());
        assert.equal(deliveryRun((await response.json()).artifacts, true), run);
        await painted(page);
        assert.equal(page.url(), base + '/c/' + a);
        assert.ok(await panel.isVisible());
      } finally {
        pause.release.resolve();
        await page.unroute(url, hold);
      }
    },
    async noFlash(row) {
      row.observations = observations;
      assert.equal(Object.keys(observations).length, 5);
      for (const [name, seen] of Object.entries(observations)) {
        row.step = name;
        assert.equal(seen, false);
      }
    },
  }, capture, prepareCleanup(page, base, token, created));
}

async function main() {
  const { values } = parseArgs({ options: {
    'base-url': { type: 'string' },
    'edu-login': { type: 'string' },
    'edu-school': { type: 'string' },
    out: { type: 'string', default: path.join(ROOT, '.gpt-out/workbench-result-switch-live') },
  } });
  const base = new URL(values['base-url']).origin;
  const edu = {
    eduBase: 'https://edu.weiyuji.cn', loginName: values['edu-login'], school: values['edu-school'],
  };
  const out = values.out;
  let lock, browser;
  let stage = 'account';
  try {
    eduPassword(edu);
    lock = await acquireAccount(edu.loginName, out);
    stage = 'browser';
    browser = await loadPlaywright().chromium.launch({
      executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
    });
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, locale: 'zh-CN' });
    // Edu SSO to the first session refresh can take ~50 s from an overseas runner; same as p-workbench-i18n.
    page.setDefaultTimeout(120_000);
    stage = 'login';
    const token = await loginWithEdu(page, base, edu);
    stage = 'checks';
    const report = await checkSwitches(page, base, token,
      name => shot(page, path.join(out, name), { allowSmall: true }));
    for (const { name, status, step } of report.checks) {
      console.log(status, name, step ?? '');
    }
    console.log(report.cleanup, 'cleanup');
    stage = 'report';
    writeJson(path.join(out, 'REPORT.json'), report);
    return report.exitCode;
  } catch (error) {
    console.error('FAIL', stage, stage === 'account' ? error.message : error.name);
    return 1;
  } finally {
    lock?.close();
    await browser?.close();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().then(code => { process.exitCode = code; }).catch(error => {
    console.error('FAIL', error.name);
    process.exitCode = 1;
  });
}
