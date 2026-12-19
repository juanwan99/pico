#!/usr/bin/env node
/** #1727 · switch between two freshly completed drill chats in the same tab. */
import assert from 'node:assert/strict';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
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

// These are single-turn chats. usePicoTaskLedger runs one poll round at a
// time and folds ticks that land mid-round into one more round (#1792), so
// how many rounds follow the opening one depends on how slow each round is.
// Each round reads /tasks, the files, then the run's /events. Log the reads
// after the opening round's /events and settle on the last round: it has read
// its events and no round has started for QUIET_MS, three tail intervals.
const QUIET_MS = 1500;

function watchPolls(page, api, id, pause) {
  const tasksUrl = api + '/tasks?conversation_id=' + id;
  const filesUrl = api + '/artifacts?conversation_id=' + id;
  const isTasks = url => url === tasksUrl;
  const reads = [];
  let filesRequested = false;
  let opened = false;
  const onRequest = request => {
    const url = request.url();
    const events = url.startsWith(api + '/runs/');
    if (!opened) {
      filesRequested ||= url === filesUrl;
      opened = filesRequested && events;
    } else if (isTasks(url) || url === filesUrl || events) {
      // Mark the request synchronously, before Playwright dispatches its route.
      if (pause && !pause.request && isTasks(url)) pause.request = request;
      reads.push(request);
    }
  };
  page.on('request', onRequest);
  // The first logged read from index `from` on whose URL matches. onRequest
  // was registered first, so it logs each request before waitForRequest sees it.
  const next = (from, match) => reads.slice(from).find(request => match(request.url()))
    ?? page.waitForRequest(request => reads.includes(request) && match(request.url()));
  return {
    // The first round after the opening one.
    first: () => next(0, isTasks),
    // Returns the last round's /tasks and files reads.
    async settle() {
      let last = await next(0, isTasks);
      for (;;) {
        const response = await last.response();
        assert.ok(response?.ok());
        const { tasks } = await response.json();
        const eventsUrl = api + '/runs/' + tasks[0].latest_run.id + '/events';
        const events = await (await next(reads.indexOf(last), url => url === eventsUrl)).response();
        assert.ok(events?.ok());
        assert.ok(Array.isArray((await events.json()).events));
        await delay(QUIET_MS);
        const newest = reads.findLast(request => isTasks(request.url()));
        if (newest === last) {
          return { tasks: last, files: await next(reads.indexOf(last), url => url === filesUrl) };
        }
        last = newest;
      }
    },
    stop: () => page.off('request', onRequest),
  };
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
  // `held` polls hold their first round; the caller settles them.
  const select = async (id, held) => {
    const item = page.getByTestId('sidebar-task-history').getByTestId('convo-item')
      .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') });
    const polls = held ?? watchPolls(page, api, id);
    try {
      const [, response] = await Promise.all([
        held ? held.first() : polls.settle(),
        page.waitForResponse(api + '/artifacts?conversation_id=' + id),
        openChat(page, base, id, () => item.getByTestId('convo-title').click()),
      ]);
      assert.ok(response.ok());
      const runId = deliveryRun((await response.json()).artifacts, id === a);
      await completed.waitFor();
      assert.equal(await delivered.count(), id === a ? 1 : 0);
      return runId;
    } finally {
      if (!held) polls.stop();
    }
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
      // Hold the first round after the opening one. Ticks that land meanwhile
      // fold into at most one more round; settle checks the last one.
      const url = api + '/tasks?conversation_id=' + a;
      const pause = { release: Promise.withResolvers() };
      const polls = watchPolls(page, api, a, pause);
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
        await observeSwitch(page, observations, 'B→A（手动）', () => select(a, polls));
        assert.ok(held && held === pause.request);
        row.step = 'expand';
        await toggle.click();
        await panel.waitFor();
        row.step = 'refresh';
        pause.release.resolve();
        const { files } = await polls.settle();
        const response = await files.response();
        assert.ok(response?.ok());
        assert.equal(deliveryRun((await response.json()).artifacts, true), run);
        await painted(page);
        assert.equal(page.url(), base + '/c/' + a);
        assert.ok(await panel.isVisible());
      } finally {
        pause.release.resolve();
        polls.stop();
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
