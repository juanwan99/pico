#!/usr/bin/env node
/** #1728 / #1670 · drill teacher, two existing conversations, no messages. */
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import zh from '../../apps/librechat/client/src/locales/zh-Hans/translation.json' with { type: 'json' };
import { shot } from './lib.mjs';
import {
  checkRemoval, openOther, runChecks, runLive, uploadName, watchStatuses,
} from './p-workbench-ui-live.mjs';

async function pick(page, name, text) {
  const [chooser] = await Promise.all([
    page.waitForEvent('filechooser'), page.getByTestId('composer-plus').click(),
  ]);
  await chooser.setFiles({ name, mimeType: 'text/plain', buffer: Buffer.from(text) });
}

async function upload(page, url, name, uploads) {
  const [request] = await Promise.all([
    page.waitForRequest(req => req.url() === url && req.method() === 'POST'),
    pick(page, name, 'Pico'),
  ]);
  assert.ok((await request.response())?.ok());
  const entry = uploads.get(request);
  const { form } = entry;
  entry.fileId = (await uploadedFile(entry.response)).file_id;
  assert.ok(entry.fileId);
  assert.deepEqual(form.getAll('message_file'), ['true']);
  const chip = page.getByTestId('composer-attached-file').filter({ hasText: name });
  await chip.waitFor();
  await chip.locator('.spinner').waitFor({ state: 'hidden' });
  return form;
}

async function uploadedFile(response) {
  return response.headers()['content-type'].startsWith('text/event-stream')
    ? JSON.parse((await response.text()).match(/^event:data\nid:.*\ndata:(.+)$/m)[1])
    : response.json();
}

async function removeUpload(page, url, authorization, { file_id, filepath, source, embedded }) {
  assert.ok(file_id && filepath);
  const [removed] = await Promise.all([
    page.waitForResponse(res => res.url() === url && res.request().method() === 'DELETE' &&
      res.request().postDataJSON().files[0].file_id === file_id),
    page.evaluate(async ({ url, authorization, file }) => {
      await fetch(url, {
        method: 'DELETE',
        headers: { 'content-type': 'application/json', authorization },
        body: JSON.stringify({ files: [file] }),
      });
    }, { url, authorization,
      file: { file_id, filepath, source, embedded } }),
  ]);
  await checkRemoval(file_id, removed);
}

export async function checkComposer(page, base, capture, errors, token) {
  const home = page.locator('#pico-wb-home-input');
  await home.waitFor();
  const stored = () => page.evaluate(() => localStorage.getItem('pico:modelMode'));
  const initial = await stored();
  const plan = page.getByTestId('composer-plan-toggle');
  const pressed = button => button.getAttribute('aria-pressed');
  const items = page.getByTestId('sidebar-task-history').getByTestId('convo-item');
  const statusFor = watchStatuses(page, base);
  const filesUrl = base + '/api/files';
  const uploads = new Map();
  const authorization = 'Bearer ' + token;
  const get = async url => {
    const response = await page.request.get(url, { headers: { authorization } });
    assert.ok(response.ok());
    return response.json();
  };
  // LibreChat stores the browser's file_id as temp_file_id. Track the request
  // before sending, even if the connection drops after the server saves it.
  await page.route(filesUrl, async route => {
    const request = route.request();
    if (request.method() !== 'POST') return route.continue();
    const headers = { 'content-type': request.headers()['content-type'] };
    const form = await new Response(request.postDataBuffer(), { headers }).formData();
    if (!form.get('file_id')) return route.abort();
    const entry = { form };
    uploads.set(request, entry);
    // Send each POST once. Let the waiting upload fail on a broken response.
    try {
      entry.response = await route.fetch();
    } catch {
      return route.abort();
    }
    await route.fulfill({ response: entry.response });
  });

  return runChecks({
    async empty(row) {
      assert.equal(await page.getByTestId('composer-materials-panel').count(), 0);
      assert.equal(await page.getByTestId('composer-attached-file').count(), 0);
      // FileFormChat mounts the FileRow wrapper immediately before the composer.
      const composer = page.getByTestId('pico-wb-home-composer');
      const rowWithFiles = composer.locator(':scope > div + [data-testid="composer-one-row"]');
      assert.equal(await rowWithFiles.count(), 0);
      row.step = 'paste';
      await home.focus();
      await home.evaluate(input => input.dispatchEvent(new ClipboardEvent('paste', {
        bubbles: true, cancelable: true, clipboardData: new DataTransfer(),
      })));
      assert.equal(await home.inputValue(), '');
    },
    async rejected() {
      await pick(page, 'empty.log', '');
      await page.getByText(zh.com_error_files_empty, { exact: true }).first().waitFor();
      assert.equal(await page.getByTestId('composer-attached-file').count(), 0);
      assert.equal(uploads.size, 0);
    },
    async mode(row) {
      const deep = page.getByTestId('composer-plus-mode-pico-deep');
      const target = await pressed(deep) === 'true' ? 'pico-fast' : 'pico-deep';
      const button = page.getByTestId('composer-plus-mode-' + target);
      await button.click();
      assert.equal(await pressed(button), 'true');
      assert.equal(await stored(), target);
      row.step = 'reload';
      await page.reload();
      await home.waitFor();
      assert.equal(await pressed(button), 'true');
      assert.equal(await stored(), target);
    },
    async plan(row) {
      row.step = 'A';
      await openOther(page, base, items, statusFor);
      await plan.click();
      assert.equal(await pressed(plan), 'true');
      row.step = 'B';
      await openOther(page, base, items, statusFor);
      assert.equal(await pressed(plan), 'false');
      // Leave B with the switch on, so a missed reset is visible.
      await plan.click();
      assert.equal(await pressed(plan), 'true');
      row.step = 'new';
      await page.getByTestId('new-chat-button').click();
      await page.waitForURL(base + '/c/new');
      await home.waitFor();
      assert.equal(await pressed(plan), 'false');
    },
    async uploads(row) {
      row.step = 'first';
      await page.goto(base + '/c/new');
      await home.waitFor();
      const first = await upload(page, filesUrl, uploadName, uploads);
      row.step = 'pending';
      const pending = first.get('conversationId');
      assert.match(pending, /^pending_.+/);
      assert.deepEqual(first.getAll('conversationId'), [pending]);
      row.step = 'reuse';
      const second = await upload(page, filesUrl, 'second.log', uploads);
      assert.deepEqual(second.getAll('conversationId'), [pending]);
      row.step = 'temporary';
      await page.keyboard.press('Control+Shift+KeyY');
      await page.waitForFunction(() => localStorage.getItem('isTemporary') === 'true');
      const temporary = await upload(page, filesUrl, 'private.log', uploads);
      assert.equal(temporary.get('isTemporary'), 'true');
      assert.equal(temporary.has('conversationId'), false);
    },
    async agent(row) {
      row.step = '未覆盖';
      const endpoints = await get(base + '/api/endpoints');
      assert.ok(endpoints.agents);
      const { data } = await get(base + '/api/agents?limit=1');
      const id = data[0]?.id;
      assert.ok(id);
      await page.goto(base + '/c/new?agent_id=' + encodeURIComponent(id));
      await home.waitFor();
      row.step = 'agent_id';
      const form = await upload(page, filesUrl, 'agent.log', uploads);
      assert.deepEqual(form.getAll('agent_id'), [id]);
    },
  }, capture, async () => {
    try {
      if (!uploads.size) return;
      // A navigation can already have removed some chips and their files.
      const entries = [...uploads.values()];
      const tempIds = new Set(entries.map(({ form }) => form.get('file_id')));
      const ids = new Set(entries.map(entry => entry.fileId).filter(Boolean));
      const ours = file => ids.has(file.file_id) || tempIds.has(file.temp_file_id);
      const files = (await get(filesUrl)).filter(ours);
      for (const file of files) ids.add(file.file_id);
      const results = await Promise.allSettled(files.map(file =>
        removeUpload(page, filesUrl, authorization, file)));
      // The DELETE route can return success even when storage deletion failed.
      assert.ok(!(await get(filesUrl)).some(ours));
      assert.ok(results.every(result => result.status === 'fulfilled'));
    } finally {
      await page.evaluate(value => {
        if (value == null) localStorage.removeItem('pico:modelMode');
        else localStorage.setItem('pico:modelMode', value);
      }, initial);
      assert.equal(await stored(), initial);
    }
  }, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.context().setDefaultTimeout(120_000), (page, base, out, token, errors) =>
    checkComposer(page, base, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors, token));
}
