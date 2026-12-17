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

async function observeSwitch(page, observations, name, navigate) {
  const monitor = await page.evaluateHandle(() => {
    const selector = '[data-testid="result-panel"]';
    const from = location.pathname;
    let seen = false;
    // A retained panel can survive a route change without any DOM mutation.
    const outgoing = document.querySelector(selector);
    let frame;
    const watchOutgoing = () => {
      if (!outgoing?.isConnected) return;
      if (location.pathname !== from) seen = true;
      else frame = requestAnimationFrame(watchOutgoing);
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
      return seen;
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
  const select = async id => {
    const item = page.getByTestId('sidebar-task-history').getByTestId('convo-item')
      .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') });
    const [response] = await Promise.all([
      page.waitForResponse(base + '/api/pico/v1/artifacts?conversation_id=' + id),
      openChat(page, base, id, () => item.getByTestId('convo-title').click()),
    ]);
    assert.ok(response.ok());
    const runId = deliveryRun((await response.json()).artifacts, id === a);
    await completed.waitFor();
    assert.equal(await delivered.count(), id === a ? 1 : 0);
    return runId;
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
    async manual(row) {
      row.step = 'expand';
      assert.ok(run);
      assert.equal(page.url(), base + '/c/' + a);
      await toggle.click();
      await panel.waitFor();
      row.step = 'refresh';
      // usePicoTaskLedger ends each poll with the selected run's events.
      const request = await page.waitForRequest(base + '/api/pico/v1/runs/' + run + '/events');
      const response = await request.response();
      assert.ok(response?.ok());
      assert.ok(Array.isArray((await response.json()).events));
      await painted(page);
      assert.equal(page.url(), base + '/c/' + a);
      assert.ok(await panel.isVisible());
    },
    async viaHome(row) {
      row.step = 'A→首页→B';
      assert.equal(page.url(), base + '/c/' + a);
      assert.ok(await panel.isVisible());
      await observeSwitch(page, observations, row.step, async () => {
        await landing();
        await select(b);
      });
    },
    async noFlash(row) {
      row.observations = observations;
      assert.equal(Object.keys(observations).length, 4);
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
  } });
  const base = new URL(values['base-url']).origin;
  const edu = {
    eduBase: 'https://edu.weiyuji.cn', loginName: values['edu-login'], school: values['edu-school'],
  };
  const out = path.join(ROOT, '.gpt-out/workbench-result-switch-live');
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
