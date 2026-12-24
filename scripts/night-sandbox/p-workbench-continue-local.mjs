#!/usr/bin/env node
// #1607. Real LibreChat, Pico API, Pi RPC and gateway. Only the model stream
// is local test data. The real wall timer (or the teacher) cuts it off.
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { randomBytes, randomUUID } from 'node:crypto';
import { once } from 'node:events';
import fs from 'node:fs';
import http from 'node:http';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { DatabaseSync } from 'node:sqlite';
import { successfulSubmission } from './p-workbench-ui-live.mjs';
import { ROOT, ensureDir, loadPlaywright, shot, writeJson } from './lib.mjs';
import {
  isBookkeepingArtifact, isDerivedArtifact, normalizeArtifactLinkName,
} from '../../apps/librechat/client/src/utils/picoLatestArtifacts.ts';

const lc = path.join(ROOT, 'apps/librechat');
const require = createRequire(path.join(lc, 'package.json'));
const wall = '先停在这里 · 到了单次时长上限';
const prompt = '请写一份春游清单，保存为清单.txt，再给出出发前的提醒。';
const reminder = '出发前请再核对人数和天气。';
const host = '127.0.0.1';
const base = port => 'http://' + host + ':' + port;

export function localApiEnv(env, modelPort) {
  return {
    ...env,
    PICO_RUNNER_URL: '', PICO_HOSTED_LOOP: '0', PICO_MODEL_PROVIDER: 'deepseek',
    PICO_EDU_BASE_URL: base(modelPort), PICO_EDU_ISS: 'local', PICO_EDU_JWT_SECRET: randomBytes(32).toString('hex'),
    DEEPSEEK_API_KEY: 'local-model', DEEPSEEK_MODEL: 'deepseek-flash',
    DEEPSEEK_BASE_URL: base(modelPort) + '/openai/v1',
  };
}

export function checkBar(state, text, buttons, disabled) {
  if (state === 'paused') {
    assert.ok(text.includes(wall) && !text.includes('已完成'), text);
    assert.deepEqual(buttons, ['继续生成', '重新运行']);
    assert.deepEqual(disabled, [], '暂停时主次按钮都应可点');
  } else if (state === 'starting' || state === 'running') {
    assert.match(text, state === 'starting' ? /云端继续中/ : /已用 /);
    assert.deepEqual(buttons, ['停止任务']);
  } else if (state === 'done') {
    assert.match(text, /已完成/);
    assert.deepEqual(buttons, ['再跑一次']);
  } else {
    assert.equal(state, 'stopped');
    assert.match(text, /已停止|已取消/);
    assert.deepEqual(buttons, []);
  }
}

export function checkContinuation(first, active, done, history, artifactId) {
  assert.notEqual(active.id, first.id);
  assert.equal(active.conversation_id, first.conversation_id);
  assert.equal(active.prompt, '继续');
  assert.equal(active.status, 'running');
  assert.equal(done.id, active.id);
  assert.equal(done.status, 'succeeded');
  assert.ok(history.some(m => m.role === 'user' && JSON.stringify(m.content).includes(first.prompt)),
    '续跑请求中没有原来的提问');
  const write = history.filter(m => m.role === 'assistant').flatMap(m => m.tool_calls ?? [])
    .find(call => call.function.name === 'workspace_write_file');
  assert.ok(write, '续跑请求中没有首轮写文件的调用');
  const result = history.find(m => m.role === 'tool' && m.tool_call_id === write.id);
  assert.ok(result, '续跑请求中没有首轮写文件的结果');
  const saved = JSON.parse(result.content);
  assert.ok(!saved.error, '首轮写文件失败');
  assert.equal(saved.run_id, first.id);
  assert.equal(saved.artifact_id, artifactId);
}

// Read all versions, before the result panel collapses files of the same name.
export function checkFiles(before, after) {
  assert.ok(before.length, '暂停前没有成品');
  assert.ok(after.length >= before.length, '成品减少');
  for (const file of before) {
    const sameName = row => normalizeArtifactLinkName(row.title) === normalizeArtifactLinkName(file.title);
    assert.deepEqual(after.filter(sameName), before.filter(sameName), '成品被重做或替换 ' + file.title);
  }
}

function modelStream() {
  const release = Promise.withResolvers();
  let history;
  const server = http.createServer(async (req, res) => {
    if (req.method === 'GET' && req.url === '/api/v1/pico/membership/allowance') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ allowance_tokens_today: null }));
      return;
    }
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const { messages, model } = JSON.parse(Buffer.concat(chunks));
    const last = messages.at(-1);
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    function send(delta, finish_reason = null) {
      const choices = [{ index: 0, delta, finish_reason }];
      res.write('data: ' + JSON.stringify({ id: 'chatcmpl-local', model, choices }) + '\n\n');
    }
    send({ role: 'assistant' });
    if (last.role === 'tool') {
      // Keep this request open. Only the Pico runtime can emit wall.stop.
      return;
    }
    if (JSON.stringify(last.content).includes(prompt)) {
      const args = { title: '清单.txt', content: '春游清单\n饮用水、遮阳帽、雨具、急救包。' };
      send({ tool_calls: [{
        index: 0, id: 'call_list', type: 'function',
        function: { name: 'workspace_write_file', arguments: JSON.stringify(args) },
      }] });
      send({}, 'tool_calls');
    } else if (JSON.stringify(last.content).includes('继续')) {
      history = messages.slice(0, -1);
      await release.promise;
      send({ content: reminder });
      send({}, 'stop');
    } else {
      // The teacher stops this one from the task bar.
      return;
    }
    res.end('data: [DONE]\n\n');
  });
  return { server, finish: release.resolve, get history() { return history; } };
}

function startService(command, args, cwd, env, log, children) {
  const fd = fs.openSync(log, 'w');
  const child = spawn(command, args, { cwd, env, stdio: ['ignore', fd, fd] });
  fs.closeSync(fd);
  children.push(child);
  return child;
}

async function ready(child, url) {
  const { expect } = require('@playwright/test');
  await expect.poll(async () => {
    if (child.exitCode !== null) throw new Error(url + ' 服务退出 ' + child.exitCode);
    try {
      return (await fetch(url + '/health')).ok;
    } catch (error) {
      if (error.cause?.code !== 'ECONNREFUSED') throw error;
      return false;
    }
  }, { timeout: 90000, message: '等待 ' + url }).toBe(true);
}

const seedMobile = `
import asyncio, sys
from datetime import datetime, UTC
from app.db import init_db, session_factory, TaskRow, append_event
from app.run_service import create_task
from app.auth import Principal
from pico_orchestrator.user_errors import wall_stop_teacher_text

async def seed():
    await init_db()
    async with session_factory()() as session:
        original = await session.get(TaskRow, sys.argv[1])
        teacher = Principal(original.school_id, original.membership_id, [], '', '', 0, {})
        _, run = await create_task(session, teacher, '手机春游任务', '整理手机拍摄的春游材料',
                                   source='mobile', conversation_id=sys.argv[2])
        run.status = 'succeeded'
        run.started_at = run.created_at
        run.ended_at = datetime.now(UTC).replace(tzinfo=None)
        await append_event(session, run.id, 'message.final', {'text': wall_stop_teacher_text(max_seconds=60)})
        await append_event(session, run.id, 'run.status', {'status': run.status, 'code': 'wall.stop'})

asyncio.run(seed())
`;

function ledger(db, id) {
  return db.prepare(`SELECT r.id, r.task_id, t.conversation_id, r.request_message_id, r.status, r.prompt,
    (SELECT json_extract(payload_json,'$.code') FROM events
      WHERE run_id=r.id AND type='run.status' ORDER BY seq DESC LIMIT 1) code
    FROM tasks t JOIN runs r ON t.id=r.task_id WHERE t.conversation_id=?
    ORDER BY r.created_at DESC`).all(id);
}

function files(db, id) {
  return db.prepare(`SELECT a.id, a.title, a.kind, a.content_sha256, a.byte_size
    FROM tasks t JOIN artifacts a ON t.id=a.task_id WHERE t.conversation_id=?
    ORDER BY a.created_at, a.id`).all(id)
    .filter(a => !isBookkeepingArtifact(a) && !isDerivedArtifact(a));
}

async function main() {
  const { MongoMemoryServer } = require('mongodb-memory-server');
  const { getFreePort } = require('mongodb-memory-server-core/lib/util/getport');
  const out = path.join(ROOT, '.gpt-out/workbench-continue-local', String(Date.now()));
  ensureDir(out);
  console.log(out);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'pico-continue-'));
  const dbPath = path.join(tmp, 'ledger.db');
  const python = process.env.UV_PROJECT_ENVIRONMENT
    ? path.join(process.env.UV_PROJECT_ENVIRONMENT, 'bin/python') : 'python3';
  const model = modelStream();
  const children = [];
  let browser, mongo, page, db;
  let step = '启动临时栈';
  const snap = name => shot(page, path.join(out, name + '.png'));
  try {
    mongo = await MongoMemoryServer.create({
      binary: { downloadDir: path.join(lc, 'node_modules/.cache/mongodb-memory-server') },
    });
    model.server.listen(0, host);
    await once(model.server, 'listening');
    const apiPort = await getFreePort();
    const port = await getFreePort();
    const url = base(port);
    const key = () => randomBytes(32).toString('hex');
    const env = {
      PATH: process.env.PATH, HOME: tmp, TMPDIR: tmp, LANG: 'C.UTF-8',
      PICO_ENV: 'development', PICO_EDU_MODE: 'fake', PICO_OPENAI_PROXY_KEY: key(),
      PICO_ALLOWED_MODELS: 'pico-fast,pico-deep,pico-agent',
    };
    const apiEnv = localApiEnv({
      ...env, PYTHONPATH: ['services', 'services/api', 'services/orchestrator']
        .map(dir => path.join(ROOT, dir)).join(path.delimiter),
      PICO_DATABASE_URL: 'sqlite+aiosqlite:///' + dbPath,
      PICO_API_PORT: String(apiPort), PICO_API_BACKEND_PORT: String(apiPort),
      PICO_RUN_DURABLE_MAX_SECONDS: '35', PICO_RUN_MAX_SECONDS: '35',
      PICO_TRUE_PI_DEFAULT: '1', PICO_TRUE_PI_BIN: process.env.PICO_TRUE_PI_BIN || 'pi',
    }, model.server.address().port);
    const api = startService(python, ['-m', 'uvicorn', 'app.main:app', '--host', host, '--port',
      String(apiPort)], ROOT, apiEnv, path.join(tmp, 'api.log'), children);
    const email = 'teacher@example.com', password = key();
    const web = startService(process.execPath, ['api/server/index.js'], lc, {
      ...env, NODE_ENV: 'production', HOST: host, PORT: String(port), MONGO_URI: mongo.getUri('LibreChat'),
      DOMAIN_CLIENT: url, DOMAIN_SERVER: url, CONFIG_PATH: path.join(ROOT, 'librechat.yaml'),
      OPENAI_API_KEY: env.PICO_OPENAI_PROXY_KEY, OPENAI_REVERSE_PROXY: base(apiPort) + '/v1',
      OPENAI_MODELS: env.PICO_ALLOWED_MODELS, ENDPOINTS: 'openAI', TITLE_CONVO: 'false',
      SEARCH: 'false', APP_TITLE: 'Pico', PICO_DEMO_SEED: '1', PICO_DEMO_EMAIL: email,
      PICO_DEMO_PASSWORD: password, ALLOW_EMAIL_LOGIN: 'true', CREDS_KEY: key(),
      CREDS_IV: key().slice(0, 32), JWT_SECRET: key(), JWT_REFRESH_SECRET: key(),
    }, path.join(tmp, 'web.log'), children);
    await Promise.all([ready(api, base(apiPort)), ready(web, url)]);
    db = new DatabaseSync(dbPath, { readOnly: true, timeout: 60_000 });
    browser = await loadPlaywright().chromium.launch({ args: ['--no-sandbox'] });
    page = await browser.newPage({ viewport: { width: 1440, height: 900 }, locale: 'zh-CN' });
    page.setDefaultTimeout(90000);
    step = '登录本地工作台';
    const login = await page.request.post(url + '/api/auth/login', { data: { email, password } });
    assert.equal(login.status(), 200);
    const bar = page.getByTestId('task-run-bar');
    const start = async text => {
      await page.goto(url + '/c/new');
      await page.locator('#pico-wb-home-input').fill(text);
      await snap(text === prompt ? '01-submit' : '07-stop-submit');
      const conversation = await successfulSubmission(
        page, () => page.getByTestId('send-button').click(), new Set(),
      );
      await bar.getByTestId('task-stop-button').waitFor();
      await bar.getByTestId('task-process-hint').filter({ hasText: '云端继续中' }).waitFor();
      await verifyBar('starting');
      assert.equal(ledger(db, conversation)[0]?.status, 'running', conversation);
      return conversation;
    };
    const verifyBar = async (state, disabled) => {
      const buttons = await bar.getByRole('button').allInnerTexts();
      checkBar(state, await bar.innerText(), buttons.map(label => label.trim()), disabled);
    };
    const paused = async () => {
      await bar.getByText(wall, { exact: false }).waitFor();
      await bar.getByTestId('task-continue-button').waitFor();
      await verifyBar('paused', await bar.getByRole('button', { disabled: true }).allInnerTexts());
      const [primary, secondary] = await bar.getByRole('button').evaluateAll(buttons =>
        buttons.map(b => getComputedStyle(b).backgroundColor));
      assert.notEqual(primary, 'rgba(0, 0, 0, 0)', '继续生成应为实心主按钮');
      assert.equal(secondary, 'rgba(0, 0, 0, 0)', '重新运行应为文字按钮');
    };

    step = '1 单次时长上限';
    const id = await start(prompt);
    await snap('02-running');
    await paused();
    await page.waitForURL(url + '/c/' + id);
    const [first] = ledger(db, id);
    assert.equal(first.code, 'wall.stop');
    const before = files(db, id);
    const original = before.find(a => a.title === '清单.txt' && a.byte_size > 0);
    assert.ok(original, '缺少原成品');
    await page.getByTestId('main-delivery-toggle').click();
    await page.getByTestId('main-delivery-item').getByText('清单.txt', { exact: true }).waitFor();
    await snap('03-paused');
    console.log('PASS', step, first.id, before);

    step = '2 原对话继续生成';
    await bar.getByTestId('task-continue-button').click();
    await page.locator('.user-turn').getByText('继续', { exact: true }).waitFor();
    await bar.getByText(/已用 /).waitFor();
    await verifyBar('running');
    const [active] = ledger(db, id);
    await snap('04-continuing');
    model.finish();
    await bar.getByText(/^已完成/).waitFor();
    await page.locator('.agent-turn').getByText(reminder, { exact: true }).waitFor();
    const runs = ledger(db, id);
    assert.equal(runs.length, 2);
    checkContinuation(first, active, runs[0], model.history, original.id);
    const after = files(db, id);
    checkFiles(before, after);
    writeJson(path.join(out, 'continuation.json'), { first, active, done: runs[0], before, after });
    console.log('PASS', step, active.id, after);
    step = '4a 正常完成';
    await verifyBar('done');
    await snap('05-done');
    console.log('PASS', step);

    step = '3 手机暂停任务在电脑打开';
    const mobile = randomUUID();
    execFileSync(python, ['-c', seedMobile, first.task_id, mobile], { cwd: ROOT, env: apiEnv });
    await page.goto(url + '/c/new');
    await page.getByTestId('sidebar-task-history').getByText('手机春游任务').click();
    await page.waitForURL(url + '/c/' + mobile);
    await paused();
    await snap('06-mobile');
    console.log('PASS', step, mobile);

    step = '4b 主动停止';
    const stopped = await start('请整理一份活动安全建议。');
    await snap('08-stopping');
    await bar.getByTestId('task-stop-button').click();
    await bar.getByText(/^已停止|^已取消/).waitFor();
    await verifyBar('stopped');
    assert.equal(ledger(db, stopped)[0].status, 'cancelled');
    await snap('09-stopped');
    console.log('PASS', step);
  } catch (error) {
    console.error('FAIL', step, '临时服务日志', tmp, error);
    if (page) {
      try {
        await snap('failed');
      } catch (screenshotError) {
        console.error('失败画面截图未保存', screenshotError);
      }
    }
    throw error;
  } finally {
    model.finish();
    model.server.close();
    model.server.closeAllConnections();
    db?.close();
    await browser?.close();
    for (const child of children) child.kill();
    await mongo?.stop();
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) await main();
