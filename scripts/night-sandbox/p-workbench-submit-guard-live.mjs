#!/usr/bin/env node
/** #1686 · submit guards on the live workbench: project context, stale project, unknown JSON errors;
 *  #1776 · a chat started with project context is titled with the teacher's words. */
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { ROOT, gotoRetry, sendPrompt, shot } from './lib.mjs';
import { deleteProjects } from './p-workbench-sidebar-live.mjs';
import { deleteCreated, prepareCleanupWith, runChecks, runLive, successfulSubmission } from './p-workbench-ui-live.mjs';

export const skill = '演练周报';
export const expert = 'password: 演练假值';
const prompt = '只回复一个字：好';
const chatPost = /^\/api\/agents\/chat\/[^/]+$/;
const stream = '/api/agents/chat/stream/';
const spec = 'apps/librechat/client/src/utils/__tests__/picoChatError.spec.ts';

// Raw text -> copy, as pinned by the it.each rows and the unknown-JSON case of the spec.
export function pinnedCopy(source = readFileSync(path.join(ROOT, spec), 'utf8')) {
  const pins = new Map([...source.matchAll(/\['([^']+)', '([^']+)'\]/g)].map(m => m.slice(1)));
  const [, raw, copy] = source.match(/\{ message: '([^']+)' \}.*?\.toBe\(\s*'([^']+)'/s);
  return pins.set(raw, copy);
}

// One field per case; each raw value is pinned to a different copy.
export const errorCases = [['message', 'terminated'], ['info', 'network error'], ['error', '403 status code (no body)']];

// picoSubmitPrompt.ts opens the block with its header and closes it with the tool-use line.
export function projectContext(text) {
  return text.match(/【项目上下文（可审计）】\n[\s\S]*?\n仅可使用本会话中已真实配置并授权的工具/)?.[0] ?? '';
}

export const filtered = text => projectContext(text).includes(`绑定技能：${skill}（`) && !/演练假值|password/i.test(text);
export const isolated = text => !text.includes('【项目上下文') && !text.includes(skill);
export const humanized = (bubble, page, raw, copy) => bubble === copy && !page.includes(raw);
// #1776: the first-turn title is what the teacher typed, none of the project block.
export const teacherTitle = (title, words) => title === words;
// The client saves a first-turn title as soon as a chat starts; for a faked chat that save would create it.
export const fakeTitle = (body, fakes) => fakes.has(body.arg.conversationId);
// A faked chat the server knows reached it anyway: it goes on the cleanup list and fails cleanup.
export function leaked(status) {
  assert.ok([200, 404].includes(status));
  return status === 200;
}

export async function submitGuards(page, base, out, token, errors) {
  const created = new Set();
  const fakes = new Set();
  const projects = new Set();
  const bodies = [];
  const headers = { authorization: 'Bearer ' + token };
  // Cleanup runs on the sign-in the page keeps refreshed: a run past the token lifetime still cleans up.
  const cleanup = prepareCleanupWith(page, base, token, projects, async (request, origin, fresh, ids) => {
    const stray = [];
    const sweep = async () => {
      for (const id of fakes) {
        if (leaked((await request.get(origin + '/api/convos/' + id, { headers: fresh })).status())) stray.push(id);
      }
      stray.forEach(id => created.add(id));
    };
    const results = await Promise.allSettled([
      sweep().finally(() => deleteCreated(request, origin, fresh, created)),
      deleteProjects(request, origin, fresh, ids),
    ]);
    assert.ok(results.every(result => result.status === 'fulfilled'));
    assert.deepEqual(stray, []);
  });
  let payload, name, project, chat;
  const isChat = req => req.method() === 'POST' && chatPost.test(new URL(req.url()).pathname);
  await page.route(url => chatPost.test(url.pathname), route => {
    if (!isChat(route.request())) return route.fallback();
    bodies.push(route.request().postDataJSON());
    if (!payload) return route.fallback();
    const id = randomUUID();
    fakes.add(id);
    return route.fulfill({ json: { streamId: id, conversationId: id } });
  });
  const fakeAt = prefix => url => url.pathname.startsWith(prefix) && fakes.has(url.pathname.slice(prefix.length));
  await page.route(fakeAt(stream),
    route => route.fulfill({ contentType: 'text/event-stream', body: `event: error\ndata: ${JSON.stringify(payload)}\n\n` }));
  await page.route(url => url.pathname === '/api/convos/update', route => {
    const body = route.request().postDataJSON();
    return fakeTitle(body, fakes) ? route.fulfill({ status: 201, json: body.arg }) : route.fallback();
  });
  // The server has no faked chat: answer its history as an empty chat, not a 404.
  await page.route(fakeAt('/api/messages/'), route => route.fulfill({ json: [] }));

  const home = page.locator('#pico-wb-home-input');
  const bubble = page.locator('.agent-turn [role="alert"]').last();
  const open = async (url, ready) => {
    await gotoRetry(page, base + url);
    await ready.waitFor();
  };
  const fakeSend = async reply => {
    payload = reply;
    const sent = bodies.length;
    await sendPrompt(page, prompt);
    await bubble.waitFor();
    assert.equal(bodies.length, sent + 1);
    return bodies.at(-1);
  };

  const actions = {
    async secret() {
      name = '演练 #1686 ' + Date.now();
      const res = await page.request.post(base + '/api/projects', { headers, data: { name } });
      assert.equal(res.status(), 201);
      project = (await res.json())._id;
      projects.add(project);
      await page.evaluate(([id, bindings]) => {
        localStorage.setItem('pico:projectBindings:' + id, JSON.stringify(bindings));
        sessionStorage.setItem('pico:activeProjectId', id);
      }, [project, { skill, expert }]);
      await open('/c/new?projectId=' + project, page.locator('#project-landing-select').filter({ hasText: name }));
      assert.ok(filtered((await fakeSend({ message: 'terminated' })).text));
    },
    async staleNew() {
      // sessionStorage still names the project; the address bar names none.
      assert.ok(project);
      payload = null;
      await open('/c/new', home);
      chat = await successfulSubmission(page, () => sendPrompt(page, prompt), created);
      assert.ok(isolated(bodies.at(-1).text));
      await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor({ timeout: 120000 });
    },
    async staleOpen() {
      // Address bar and sessionStorage agree on the project; only the opened chat keeps it out.
      assert.ok(chat);
      await open(`/c/${chat}?projectId=${project}`, page.locator('.user-turn').filter({ hasText: prompt }));
      const sent = await fakeSend({ message: 'terminated' });
      assert.equal(sent.conversationId, chat);
      assert.ok(isolated(sent.text));
    },
    async projectTitle(row) {
      // #1776: a real first turn sent with the project context; the project folder lists it under the teacher's words.
      assert.ok(project);
      payload = null;
      await open('/c/new?projectId=' + project, page.locator('#project-landing-select').filter({ hasText: name }));
      const id = await successfulSubmission(page, () => sendPrompt(page, prompt), created);
      assert.ok(filtered(bodies.at(-1).text));
      await page.getByTestId('task-run-bar').getByText(/^已完成/).waitFor({ timeout: 120000 });
      await gotoRetry(page, base + '/c/' + id);
      const folder = page.getByTestId('sidebar-task-history').getByRole('button', { name, exact: true });
      if (await folder.getAttribute('aria-expanded') === 'false') await folder.click();
      const shown = page.getByTestId('project-chats-' + project).getByTestId('convo-item')
        .filter({ has: page.locator('[id="conversation-menu-' + id + '"]') }).getByTestId('convo-title');
      row.sidebarTitle = (await shown.innerText()).trim();
      assert.ok(teacherTitle(row.sidebarTitle, prompt));
    },
  };
  const pins = pinnedCopy();
  for (const [field, raw] of errorCases) {
    actions['json-' + field] = async row => {
      await open('/c/new', home);
      await fakeSend({ [field]: raw });
      row.text = (await bubble.innerText()).trim();
      assert.ok(humanized(row.text, await page.locator('body').innerText(), raw, pins.get(raw)));
    };
  }

  return runChecks(actions, filename => shot(page, path.join(out, filename), { allowSmall: true }), cleanup, errors);
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  runLive(page => page.setDefaultTimeout(60_000), submitGuards);
}
