#!/usr/bin/env node
/** #1728 / #1670 · drill teacher, two existing conversations, no messages. */
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import zh from '../../apps/librechat/client/src/locales/zh-Hans/translation.json' with { type: 'json' };
import { shot } from './lib.mjs';
import { interceptSync } from './p-workbench-failpaths-live.mjs';
import { expectFailedLoads } from './p-workbench-projects-live.mjs';
import {
  checkRemoval, openOther, runChecks, runLive, uploadName, watchStatuses,
} from './p-workbench-ui-live.mjs';

async function pick(page, name, text) {
  const [chooser] = await Promise.all([
    page.waitForEvent('filechooser'), page.getByTestId('composer-plus').click(),
  ]);
  await chooser.setFiles({ name, mimeType: 'text/plain', buffer: Buffer.from(text) });
}

function uploadForm(request) {
  const headers = { 'content-type': request.headers()['content-type'] };
  return new Response(request.postDataBuffer(), { headers }).formData();
}

async function receiveUpload(page, url, uploads, attach) {
  const [request] = await Promise.all([
    page.waitForRequest(req => req.url() === url && req.method() === 'POST'),
    attach(),
  ]);
  assert.ok((await request.response())?.ok());
  const entry = uploads.get(request);
  const { form } = entry;
  entry.fileId = (await uploadedFile(entry.response)).file_id;
  assert.ok(entry.fileId);
  assert.deepEqual(form.getAll('message_file'), ['true']);
  return entry;
}

export async function upload(page, url, name, uploads) {
  const { form } = await receiveUpload(page, url, uploads, () => pick(page, name, 'Pico'));
  const chip = page.getByTestId('composer-attached-file').filter({ hasText: name });
  await chip.waitFor();
  await chip.locator('.spinner').waitFor({ state: 'hidden' });
  return form;
}

async function attachAndRemove(page, filesUrl, uploads, field, capture, row, authorization) {
  const paste = row.name !== 'drop';
  const url = paste ? filesUrl + '/images' : filesUrl;
  await field.focus();
  const { form, fileId } = await receiveUpload(page, url, uploads, () => field.evaluate(async (input, paste) => {
    const data = new DataTransfer();
    if (paste) {
      const png = await new Promise(resolve => document.createElement('canvas').toBlob(resolve));
      data.items.add(new File([png], 'image.png', { type: png.type }));
      input.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: data }));
    } else {
      data.items.add(new File(['Pico'], 'drop.log', { type: 'text/plain' }));
      for (const type of ['dragenter', 'dragover', 'drop']) {
        input.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: data }));
      }
    }
  }, paste));
  const file = form.get('file');
  assert.ok(file.size > 0);
  if (paste) assert.equal(file.type, 'image/png');
  else assert.equal(file.name, 'drop.log');
  const chip = page.getByTestId('composer-attached-file').and(page.locator(`[data-filename="${file.name}"]`));
  await chip.waitFor();
  await chip.locator('.spinner, circle[stroke-dashoffset]').waitFor({ state: 'hidden' });
  row.attachment = row.name + '-attached.png';
  await capture(row.attachment);
  row.step = 'remove';
  const [removed] = await Promise.all([
    page.waitForResponse(res => res.url() === filesUrl && res.request().method() === 'DELETE'),
    chip.getByRole('button', { name: zh.com_ui_attach_remove }).click(),
  ]);
  await checkRemoval(fileId, removed);
  await chip.waitFor({ state: 'detached' });
  const files = await listFiles(page, filesUrl, authorization);
  assert.ok(!files.some(file => file.file_id === fileId));
}

// Resume a browser-only conversation. Leave its stream pending until navigation.
async function runningButtons(page, base, statusFor, capture, row) {
  const conversationId = randomUUID();
  const message = { conversationId, messageId: randomUUID(), isCreatedByUser: true,
    parentMessageId: '00000000-0000-0000-0000-000000000000', sender: 'User', text: '备课' };
  const reply = json => route => route.fulfill({ json });
  await page.route(base + '/api/convos/' + conversationId,
    reply({ conversationId, title: message.text, endpoint: 'openAI', model: 'pico-fast' }));
  await page.route(base + '/api/messages/' + conversationId, reply([message]));
  await page.route(base + '/api/share/link/' + conversationId, reply({ conversationId, success: false }));
  await page.route(url => url.pathname === '/api/agents/tools/calls' &&
    url.searchParams.get('conversationId') === conversationId, reply([]));
  const query = '?conversation_id=' + conversationId;
  await page.route(base + '/api/pico/v1/tasks' + query, reply({ tasks: [] }));
  await page.route(base + '/api/pico/v1/artifacts' + query, reply({ artifacts: [] }));
  await page.route(base + '/api/pico/v1/usage/tokens' + query, reply({ turns: [] }));
  await page.route(base + '/api/agents/chat/status/' + conversationId, reply({ active: true, streamId: conversationId }));
  const stream = base + '/api/agents/chat/stream/' + conversationId + '?resume=true';
  await page.route(stream, () => {}); // Navigation cancels the pending GET.
  await Promise.all([
    page.waitForRequest(stream),
    page.goto(base + '/c/' + conversationId, { waitUntil: 'domcontentloaded' }),
  ]);
  assert.equal((await statusFor(conversationId)).active, true);
  const stop = page.getByTestId('stop-generation-button');
  const input = page.getByTestId('text-input');
  await stop.click({ trial: true });
  row.step = 'send';
  await input.fill('补充');
  await page.getByTestId('during-run-send-button').click({ trial: true });
  row.send = 'running-send.png';
  await capture(row.send);
  row.step = 'stop';
  await input.clear();
  await stop.click({ trial: true });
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

// LibreChat stores the browser's file_id as temp_file_id. Track the request
// before sending, even if the connection drops after the server saves it.
export function trackUploads(page, filesUrl, uploads) {
  return page.route(filesUrl, async route => {
    const request = route.request();
    if (request.method() !== 'POST') return route.continue();
    const form = await uploadForm(request);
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
}

async function listFiles(page, url, authorization) {
  const response = await page.request.get(url, { headers: { authorization } });
  assert.ok(response.ok());
  return response.json();
}

export async function removeUploads(page, filesUrl, authorization, uploads) {
  if (!uploads.size) return;
  // A navigation can already have removed some chips and their files.
  const entries = [...uploads.values()];
  const tempIds = new Set(entries.map(({ form }) => form.get('file_id')));
  const ids = new Set(entries.map(entry => entry.fileId).filter(Boolean));
  const ours = file => ids.has(file.file_id) || tempIds.has(file.temp_file_id);
  const files = (await listFiles(page, filesUrl, authorization)).filter(ours);
  for (const file of files) ids.add(file.file_id);
  const results = await Promise.allSettled(files.map(file =>
    removeUpload(page, filesUrl, authorization, file)));
  // The DELETE route can return success even when storage deletion failed.
  assert.ok(!(await listFiles(page, filesUrl, authorization)).some(ours));
  assert.ok(results.every(result => result.status === 'fulfilled'));
}

export function prepareComposer(page, base) {
  page.context().setDefaultTimeout(120_000);
  return interceptSync(page, base);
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
  const desktop = page.viewportSize();
  const filesUrl = base + '/api/files';
  const uploads = new Map();
  const authorization = 'Bearer ' + token;
  const transfer = (row, field) => attachAndRemove(page, filesUrl, uploads, field, capture, row, authorization);
  await page.route(base + '/api/agents/chat**', route => {
    if (route.request().method() !== 'POST') return route.fallback();
    errors.push('unexpected chat submission');
    return route.abort();
  });
  await trackUploads(page, filesUrl, uploads);
  await trackUploads(page, filesUrl + '/images', uploads);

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
    async uploadFailure() {
      const fail = route => route.request().method() === 'POST'
        ? route.fulfill({ status: 500, json: { message: 'com_error_files_upload' } })
        : route.fallback();
      await page.route(filesUrl, fail);
      try {
        await expectFailedLoads(page, errors, filesUrl, 500, async () => {
          const [response] = await Promise.all([
            page.waitForResponse(res => res.url() === filesUrl && res.request().method() === 'POST'),
            pick(page, 'failed.log', 'Pico'),
          ]);
          assert.equal(response.status(), 500);
          const form = await uploadForm(response.request());
          assert.equal(form.get('file').name, 'failed.log');
          assert.ok(form.get('file').size > 0);
          await response.finished();
        });
        await page.getByText(zh.com_error_files_upload, { exact: true }).first().waitFor();
        assert.equal(await page.getByTestId('composer-attached-file').count(), 0);
      } finally {
        await page.unroute(filesUrl, fail);
      }
    },
    pasteImage: row => transfer(row, home),
    drop: row => transfer(row, home),
    async plan(row) {
      await page.goto(base + '/c/new');
      await home.waitFor();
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
    running: row => runningButtons(page, base, statusFor, capture, row),
    chatPasteImage: row => transfer(row, page.locator('#prompt-textarea')),
    // Mobile collapses the history sidebar, so switch conversations first.
    async mobile() {
      const viewport = { width: 390, height: 844 };
      await page.setViewportSize(viewport);
      await page.goto(base + '/c/new');
      const plus = page.getByTestId('composer-plus');
      const controls = [home, plus, page.getByTestId('send-button')];
      const checkBounds = async () => {
        for (const control of controls) {
          const box = await control.boundingBox();
          assert.ok(box.x >= 0 && box.y >= 0 && box.x + box.width <= viewport.width &&
            box.y + box.height <= viewport.height);
        }
      };
      await checkBounds();
      await plus.click({ trial: true });
      await home.click();
      await home.fill('备课');
      assert.equal(await home.inputValue(), '备课');
      await checkBounds();
      for (const control of controls) await control.click({ trial: true });
    },
    async uploads(row) {
      // runChecks captures mobile.png before restoring the desktop viewport.
      await page.setViewportSize(desktop);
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
  }, capture, async () => {
    try {
      await removeUploads(page, filesUrl, authorization, uploads);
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
  runLive(prepareComposer, async (page, base, out, token, errors, ready) => {
    await ready;
    return checkComposer(page, base, filename => shot(page, path.join(out, filename), { allowSmall: true }), errors, token);
  });
}
