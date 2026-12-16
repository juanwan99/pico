const express = require('express');
const request = require('supertest');
const { EModelEndpoint, Constants, buildTree } = require('librechat-data-provider');
const { getOpenAIModels } = require('@librechat/api');
const mongoose = require('mongoose');
const { version, v5: uuidv5 } = require('uuid');
const { deleteMessages, getConvo, getMessages, saveMessage, updateMessage } = require('~/models');

jest.mock('@librechat/api', () => ({ getOpenAIModels: jest.fn() }), { virtual: true });

jest.mock('~/models', () => ({
  deleteMessages: jest.fn(),
  getConvo: jest.fn(),
  getMessages: jest.fn(),
  saveMessage: jest.fn(),
  updateMessage: jest.fn(),
}));

jest.mock('~/server/middleware', () => ({
  requireJwtAuth: (req, _res, next) => {
    req.user = { id: req.get('x-test-user') || 'teacher-mongo', eduSchoolId: req.get('x-test-school') || 'our-school', eduId: req.get('x-test-member') || 'our-member' };
    next();
  },
}));

const router = require('../routes/pico');

const conversationId = '12345678-1234-4234-9234-123456789abc';
const runId = '12345678-1234-4234-9234-123456789def';
const runId2 = '12345678-1234-4234-9234-123456789df2';
const runId3 = '12345678-1234-4234-9234-123456789df3';
const retryId = '12345678-1234-4234-9234-123456789eee';
const olderConversationId = '12345678-1234-4234-9234-123456789ccc';
const olderRunId = '12345678-1234-4234-9234-123456789ddd';
const mobile = {
  id: 'task-1',
  source: 'mobile',
  conversation_id: conversationId,
  title: '备课记录',
  created_at: '2026-11-27T08:15:00',
  latest_run: { id: runId, status: 'succeeded' },
};
const mobileTurn2 = {
  ...mobile,
  id: 'task-2',
  title: '续写重点',
  created_at: '2026-11-27T09:00:00',
  latest_run: { id: runId2, status: 'succeeded' },
};
const mobileTurn3 = {
  ...mobile,
  id: 'task-3',
  title: '精简版',
  created_at: '2026-11-27T09:30:00',
  latest_run: { id: runId3, status: 'succeeded' },
};
const olderMobile = {
  ...mobile,
  id: 'task-0',
  conversation_id: olderConversationId,
  created_at: '2026-11-26T08:15:00',
  latest_run: { id: olderRunId, status: 'succeeded' },
};
const model = 'workbench-default-model';

describe('Pico mobile task conversations', () => {
  const app = express();
  app.use(express.json());
  app.use('/api/pico', router);
  const sync = (body = {}) => request(app).post('/api/pico/task-conversations/sync').send(body);
  let conversations;
  let batches;
  const updateConvo = jest.fn();
  const updateTimestamp = jest.fn();
  let messages;
  const oldFetch = global.fetch;

  function core({
    tasks = [mobile],
    taskPages = null,
    convoTasks = null,
    uploads = [],
    olderEventsAvailable = true,
    turn2EventsAvailable = true,
    firstEvents = null,
    firstRunStatus = tasks.find((task) => task.latest_run?.id === runId)?.latest_run.status || 'succeeded',
    responses = {},
  } = {}) {
    global.fetch = jest.fn(async (url) => {
      const { pathname, search } = new URL(url);
      const key = pathname + search;
      const convoRows = convoTasks || tasks.filter((row) => row.conversation_id === conversationId);
      const data = {
        ...(taskPages || { '/v1/tasks?source=mobile&limit=100': { tasks } }),
        [`/v1/tasks?conversation_id=${conversationId}&limit=100`]: {
          tasks: [...(convoRows.length ? convoRows : [mobile]), ...uploads],
        },
        [`/v1/tasks?conversation_id=${olderConversationId}&limit=100`]: { tasks: [olderMobile] },
        [`/v1/runs/${runId}`]: {
          run: { id: runId, task_id: 'task-1', status: firstRunStatus, prompt: '整理备课记录', ended_at: '2026-11-27T08:30:00' },
        },
        [`/v1/runs/${runId2}`]: {
          run: { id: runId2, task_id: 'task-2', status: 'succeeded', prompt: '补充重难点', ended_at: '2026-11-27T09:05:00' },
        },
        [`/v1/runs/${runId3}`]: {
          run: { id: runId3, task_id: 'task-3', status: 'succeeded', prompt: '再精简成三条', ended_at: '2026-11-27T09:35:00' },
        },
        [`/v1/runs/${retryId}`]: {
          run: { id: retryId, task_id: 'task-1', status: 'succeeded', prompt: '整理备课记录', ended_at: '2026-11-27T08:45:00' },
        },
        [`/v1/runs/${olderRunId}`]: {
          run: { id: olderRunId, task_id: 'task-0', status: 'succeeded', prompt: '整理昨天的记录', ended_at: '2026-11-26T08:30:00' },
        },
        [`/v1/runs/${olderRunId}/events`]: olderEventsAvailable
          ? { events: [{ type: 'message.final', payload: { text: '昨天的记录已整理。' } }] }
          : undefined,
        [`/v1/runs/${runId2}/events`]: turn2EventsAvailable
          ? { events: [{ type: 'message.final', payload: { text: '已补充三条重难点。' } }] }
          : undefined,
        [`/v1/runs/${runId3}/events`]: {
          events: [{ type: 'message.final', payload: { text: '已精简为三条。' } }],
        },
        [`/v1/runs/${retryId}/events`]: {
          events: [{ type: 'message.final', payload: { text: '重跑结果' } }],
        },
        [`/v1/runs/${runId}/events`]: {
          events: firstEvents || [
            { type: 'message.final', payload: { text: '旧稿' } },
            { type: 'message.final', payload: { text: '备课记录已整理。' } },
            { type: 'run.status', payload: { status: 'succeeded' } },
          ],
        },
        ...responses,
      }[key];
      if (!data) {
        throw new Error(`Unexpected core path ${key}`);
      }
      return { ok: true, json: async () => data };
    });
  }

  // Pause the first request to `path` while `during` runs. A sync queued behind this one
  // cannot finish meanwhile, so stop waiting after `waitMs`.
  function pauseOnce(path, during, waitMs = 100) {
    const inner = global.fetch;
    let paused = false;
    global.fetch = jest.fn(async (url) => {
      if (!paused && new URL(url).pathname === path) {
        paused = true;
        let timer;
        await Promise.race([during(), new Promise((resolve) => (timer = setTimeout(resolve, waitMs)))]);
        clearTimeout(timer);
      }
      return inner(url);
    });
  }

  function expectSingleChain() {
    const list = Array.from(messages.entries())
      .filter(([k, msg]) => k.startsWith('teacher-mongo:') && msg.conversationId === conversationId)
      .map(([, msg]) => msg);
    const ids = new Set(list.map((msg) => msg.messageId));
    const parents = list.map((msg) => msg.parentMessageId);
    expect(parents.filter((id) => id === Constants.NO_PARENT)).toHaveLength(1);
    expect(parents.every((id) => id === Constants.NO_PARENT || ids.has(id))).toBe(true);
    expect(new Set(parents).size).toBe(parents.length);
    const refs = conversations.get(`teacher-mongo:${conversationId}`).messages.map(String);
    expect([...refs].sort()).toEqual(list.map((msg) => String(msg._id)).sort());
  }

  function expectVisibleChain(ids) {
    const refs = conversations.get(`teacher-mongo:${conversationId}`).messages.map(String);
    const ordered = Array.from(messages.values()).filter((msg) => refs.includes(String(msg._id)))
      .sort((a, b) => a.createdAt - b.createdAt || String(a._id).localeCompare(String(b._id)));
    expect(ordered.map((msg) => msg.messageId)).toEqual(ids);
    const roots = buildTree({ messages: ordered });
    expect(roots).toHaveLength(1);
    let children = roots;
    for (const id of ids) {
      expect(children).toHaveLength(1);
      expect(children[0].messageId).toBe(id);
      children = children[0].children;
    }
    expect(children).toHaveLength(0);
    expectSingleChain();
  }

  beforeEach(() => {
    getOpenAIModels.mockResolvedValue([model, 'other-model']);
    conversations = new Map();
    mongoose.models.Conversation = { updateOne: updateConvo };
    mongoose.models.Message = { updateOne: updateTimestamp };
    messages = new Map();
    batches = new Map();
    jest.spyOn(mongoose.connection, 'collection').mockReturnValue({
      find: ({ _id }) => ({
        toArray: async () => _id.$in.filter((id) => batches.has(id))
          .map((id) => ({ _id: id, ...batches.get(id) })),
      }),
      findOne: async ({ _id }) => (batches.has(_id) ? { ...batches.get(_id) } : null),
      findOneAndUpdate: async ({ _id }, { $setOnInsert }) => {
        if (!batches.has(_id)) {
          batches.set(_id, { ...$setOnInsert });
        }
        return { ...batches.get(_id) };
      },
      updateOne: async ({ _id }, { $set, $setOnInsert, $unset }, options) => {
        if (!batches.has(_id) && options?.upsert) batches.set(_id, { ...$setOnInsert });
        for (const key of Object.keys($unset || {})) delete batches.get(_id)[key];
        return Object.assign(batches.get(_id), $set);
      },
    });
    getConvo.mockImplementation(async (user, id) => {
      const row = conversations.get(`${user}:${id}`);
      return row ? { ...row, messages: row.messages ? [...row.messages] : undefined } : undefined;
    });
    getMessages.mockImplementation(async ({ conversationId: cid, user }) =>
      Array.from(messages.entries())
        .filter(([k, msg]) => k.startsWith(`${user}:`) && msg.conversationId === cid)
        .map(([, msg]) => ({ ...msg })),
    );
    const oidGen = new Map();
    let messageClock = Date.parse('2026-12-01T00:00:00Z');
    saveMessage.mockImplementation(async ({ userId }, message) => {
      const key = `${userId}:${message.messageId}`, existing = messages.get(key);
      const gen = existing ? 0 : (oidGen.get(key) || 0) + 1;
      if (gen) oidGen.set(key, gen);
      // saveMessage uses Mongoose timestamps: caller-supplied createdAt is ignored.
      const saved = { ...existing, ...message, createdAt: existing?.createdAt || new Date(messageClock++), _id: existing?._id || (gen === 1 ? message.messageId : `${message.messageId}#${gen}`) };
      messages.set(key, saved); return saved;
    });
    updateTimestamp.mockImplementation(async ({ _id, user, conversationId: cid }, { $set }, options) => {
      expect(options).toEqual({ timestamps: false, overwriteImmutable: true });
      const message = Array.from(messages.entries()).find(([key, row]) =>
        key.startsWith(`${user}:`) && row._id === _id && row.conversationId === cid)?.[1];
      if (!message) return { matchedCount: 0 };
      Object.assign(message, $set);
      return { matchedCount: 1 };
    });
    updateMessage.mockImplementation(async (user, update) => {
      const message = messages.get(`${user}:${update.messageId}`);
      if (!message) throw new Error('Message not found or user not authorized.');
      Object.assign(message, update);
      return { ...message };
    });
    deleteMessages.mockImplementation(async ({ conversationId: cid, user, _id }) => {
      let deletedCount = 0;
      for (const [key, msg] of messages) {
        if (key.startsWith(`${user}:`) && msg.conversationId === cid && _id.$in.includes(msg._id)) {
          messages.delete(key);
          deletedCount++;
        }
      }
      return { deletedCount };
    });
    updateConvo.mockImplementation(async (key, update) => {
      expect(key).toEqual({
        conversationId: expect.any(String),
        user: 'teacher-mongo',
        tenantId: null,
      });
      const id = `${key.user}:${key.conversationId}`;
      const existing = conversations.get(id);
      if (update.$setOnInsert) {
        if (existing) {
          return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
        }
        conversations.set(id, {
          ...key,
          ...update.$setOnInsert,
          messages: [...(update.$setOnInsert.messages || [])],
        });
        return { upsertedCount: 1, matchedCount: 0, modifiedCount: 0 };
      }
      if (!existing) {
        return { upsertedCount: 0, matchedCount: 0, modifiedCount: 0 };
      }
      let modified = false;
      const list = Array.isArray(existing.messages) ? [...existing.messages] : [];
      for (const ref of update.$addToSet?.messages?.$each || []) {
        if (!list.some((item) => String(item) === String(ref))) {
          list.push(ref);
          modified = true;
        }
      }
      existing.messages = list;
      if (update.$max?.updatedAt) {
        const next = update.$max.updatedAt;
        if (!existing.updatedAt || next > existing.updatedAt) {
          existing.updatedAt = next;
          modified = true;
        }
      }
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: modified ? 1 : 0 };
    });
  });

  afterEach(() => {
    global.fetch = oldFetch;
    delete mongoose.models.Conversation;
    delete mongoose.models.Message;
  });

  it.each([
    ['failed', 'output.truncated', { text: '半截正文' }, true],
    ['failed', 'true_pi.stream_closed', { text: '中断正文' }, false],
    ['failed', null, { text: '旧失败正文' }, false],
    ['cancelled', 'output.truncated', { text: '停止正文' }, false],
    ['failed', 'output.truncated', { text: ' \t\n\u3000' }, false],
    ['failed', 'output.truncated', {}, false],
    ['failed', 'output.truncated', { text: '失败提示', kind: 'error' }, false],
    ['succeeded', null, { text: '正常正文' }, true],
  ])('syncs only recoverable bodies: %s / %s / %j', async (status, code, payload, recover) => {
    core({
      tasks: [{ ...mobile, latest_run: { id: runId, status, code } }],
      firstEvents: [
        { type: 'message.final', payload },
        { type: 'run.status', payload: { status, code, user_message: '失败提示' } },
      ],
    });
    await sync().expect(200, { created: recover ? 1 : 0 });
    expect(messages.size).toBe(recover ? 2 : 0);
    if (recover) {
      expect(Array.from(messages.values()).at(-1).text).toBe(payload.text);
      expectSingleChain();
    }
    const reads = global.fetch.mock.calls.length;
    await sync().expect(200, { created: 0 });
    expect(global.fetch.mock.calls.length - reads).toBe(1);
    expect(saveMessage).toHaveBeenCalledTimes(recover ? 2 : 0);
  });

  it.each([0, 60])('does not probe events for %i unrecoverable failed tasks', async (count) => {
    const failed = Array.from({ length: count }, (_, i) => ({
      ...mobile, id: `failed-${i}`, conversation_id: `failed-conv-${i}`,
      latest_run: { id: `failed-run-${i}`, status: 'failed', code: 'true_pi.stream_closed' },
    }));
    core({ tasks: [mobile, ...failed] });
    await sync().expect(200, { created: 1 });
    expect(global.fetch).toHaveBeenCalledTimes(4);
    expect(global.fetch.mock.calls.filter(([url]) => new URL(url).pathname.endsWith('/events')))
      .toHaveLength(1);
    expect(global.fetch.mock.calls.some(([url]) => url.includes('failed-run-'))).toBe(false);
    await sync().expect(200, { created: 0 });
    expect(global.fetch).toHaveBeenCalledTimes(5);
  });

  it('keeps an imported truncation once, appends the next turn and preserves the continuation chain', async () => {
    const cut = { ...mobile, latest_run: { id: runId, status: 'failed', code: 'output.truncated' } };
    core({ tasks: [cut], firstEvents: [{ type: 'message.final', payload: { text: '半截正文' } }] });
    await sync().expect(200, { created: 1 });
    core({ tasks: [mobileTurn2, { ...mobile, latest_run: { id: retryId, status: 'succeeded' } }] });
    await sync().expect(200, { created: 1 });
    expect(saveMessage).toHaveBeenCalledTimes(4);
    expect(messages.get(`teacher-mongo:${uuidv5(`${runId}:assistant`, uuidv5.URL)}`).text)
      .toBe('半截正文');
    expect(messages.get(`teacher-mongo:${uuidv5(`${runId2}:user`, uuidv5.URL)}`).parentMessageId)
      .toBe(uuidv5(`${runId}:assistant`, uuidv5.URL));
    expectSingleChain();
  });

  it('imports a successful retry after a truncation with no body was skipped', async () => {
    core({
      tasks: [{ ...mobile, latest_run: { id: runId, status: 'failed', code: 'output.truncated' } }],
      firstEvents: [{ type: 'message.final', payload: { text: '错误提示', kind: 'error' } }],
    });
    await sync().expect(200, { created: 0 });
    core({ tasks: [{ ...mobile, latest_run: { id: retryId, status: 'succeeded' } }] });
    await sync().expect(200, { created: 1 });
    expect(Array.from(messages.values()).at(-1).text).toBe('重跑结果');
    expectSingleChain();
  });

  it.each([
    { text: '失败提示', kind: 'error' }, { text: ' \t\n\u3000' }, {},
  ])('review 1: imports the new run after the old batch read failed: %j', async (payload) => {
    const cut = { ...mobile, latest_run: { id: runId, status: 'failed', code: 'output.truncated' } };
    core({ tasks: [cut], responses: { [`/v1/runs/${runId}/events`]: undefined } });
    await sync().expect(502, { error: 'pico_upstream_unavailable', created: 0 });
    core({
      tasks: [{ ...mobile, latest_run: { id: retryId, status: 'succeeded' } }],
      firstRunStatus: 'failed', firstEvents: [{ type: 'message.final', payload }],
    });
    await sync().expect(200, { created: 1 });
    expect(Array.from(messages.values()).map((message) => message.text))
      .toEqual(['整理备课记录', '重跑结果']);
    expect(batches.get(JSON.stringify(['teacher-mongo', conversationId, mobile.id])))
      .toEqual({ runId: retryId, completed: true });
    await sync().expect(200, { created: 0 });
    expect(saveMessage).toHaveBeenCalledTimes(2);
  });

  it.each(['current', 'legacy', 'desktop', 'relink-error', 'retried-successor', 'timestamp-error'])(
    'review 2: backfills the old truncation before imported successors (%s)', async (mode) => {
      core({ tasks: [mobileTurn2, mobileTurn3] });
      await sync().expect(200, { created: 1 });
      if (mode === 'legacy') {
        batches.delete(JSON.stringify(['teacher-mongo', conversationId, mobileTurn2.id]));
        batches.set(JSON.stringify(['teacher-mongo', conversationId]), { runId: runId2, completed: true });
      }
      const ids = [runId, runId2, runId3].flatMap((id) => [
        uuidv5(`${id}:user`, uuidv5.URL), uuidv5(`${id}:assistant`, uuidv5.URL),
      ]);
      const convo = conversations.get(`teacher-mongo:${conversationId}`);
      const title = convo.title, updatedAt = convo.updatedAt;
      if (mode === 'desktop') {
        messages.set('teacher-mongo:desk-tail', {
          _id: 'desk-tail', messageId: 'desk-tail', conversationId,
          parentMessageId: ids[5], text: '电脑接着聊', createdAt: new Date('2026-12-02'),
        });
        convo.messages.push('desk-tail');
      }
      const cut = { ...mobile, latest_run: { id: runId, status: 'failed', code: 'output.truncated' } };
      const successor = mode === 'retried-successor' ? {
        ...mobileTurn2, latest_run: { id: 'b-new-run', status: 'failed', code: 'true_pi.stream_closed' },
      } : mobileTurn2;
      core({ tasks: [mobileTurn3, cut, successor], firstEvents: [
        { type: 'message.final', payload: { text: '半截正文' } },
      ] });
      if (mode === 'relink-error') {
        updateMessage.mockRejectedValueOnce(new Error('relink failed'));
        await sync().expect(500);
      }
      if (mode === 'timestamp-error') {
        updateTimestamp.mockRejectedValueOnce(new Error('timestamp write failed'));
        await sync().expect(500);
      }
      await sync().expect(200, { created: 1 });
      for (let i = 0; i < ids.length; i++) {
        expect(messages.get(`teacher-mongo:${ids[i]}`).parentMessageId)
          .toBe(i ? ids[i - 1] : Constants.NO_PARENT);
      }
      const ordered = Array.from(messages.values()).sort((a, b) => a.createdAt - b.createdAt);
      expect(ordered.map((message) => message.messageId))
        .toEqual(mode === 'desktop' ? [...ids, 'desk-tail'] : ids);
      if (mode === 'current') {
        // Exercise the real upstream timestamp/immutable middleware without a database connection.
        const isolated = new mongoose.Mongoose();
        const TimestampModel = isolated.model('BackfillTimestamp', new isolated.Schema({
          user: String, conversationId: String,
        }, { timestamps: true }));
        TimestampModel.collection.updateOne = jest.fn().mockResolvedValue({ matchedCount: 1 });
        const [filter, update, options] = updateTimestamp.mock.calls[0];
        await TimestampModel.updateOne({ ...filter, _id: new isolated.Types.ObjectId() }, update, options);
        expect(TimestampModel.collection.updateOne.mock.calls[0][1].$set.createdAt)
          .toEqual(update.$set.createdAt);
      }
      expect(convo.title).toBe(title);
      expect(convo.updatedAt).toEqual(updatedAt);
      expectSingleChain();
      expect(global.fetch.mock.calls.some(([url]) => url.includes('/v1/runs/b-new-run'))).toBe(false);
      const writes = saveMessage.mock.calls.length;
      await sync().expect(200, { created: 0 });
      expect(saveMessage).toHaveBeenCalledTimes(writes);
    },
  );

  it.each(['current', 'desktop', 'timestamp-error', 'relink-error'])(
    'second review 1: keeps P -> A -> B visible after backfill (%s)', async (mode) => {
      const prior = { ...olderMobile, conversation_id: conversationId };
      core({ tasks: [prior, mobileTurn2] });
      await sync().expect(200, { created: 1 });
      const ids = [olderRunId, runId, runId2].flatMap((id) => [
        uuidv5(`${id}:user`, uuidv5.URL), uuidv5(`${id}:assistant`, uuidv5.URL),
      ]);
      const convo = conversations.get(`teacher-mongo:${conversationId}`);
      const priorDates = ids.slice(0, 2).map((id) => messages.get(`teacher-mongo:${id}`).createdAt);
      if (mode === 'desktop') {
        messages.set('teacher-mongo:desk-tail', {
          _id: 'desk-tail', messageId: 'desk-tail', conversationId,
          parentMessageId: ids[5], text: '继续', createdAt: new Date('2026-12-01T00:00:00.004Z'),
        });
        convo.messages.push('desk-tail');
      }
      core({ tasks: [mobileTurn2, prior, {
        ...mobile, latest_run: { id: runId, status: 'failed', code: 'output.truncated' },
      }], firstEvents: [{ type: 'message.final', payload: { text: '半截正文' } }] });
      if (mode === 'timestamp-error') {
        const write = updateTimestamp.getMockImplementation();
        updateTimestamp.mockImplementationOnce(write).mockRejectedValueOnce(new Error('date failed'));
        await sync().expect(500);
      }
      if (mode === 'relink-error') {
        updateMessage.mockRejectedValueOnce(new Error('link failed'));
        await sync().expect(500);
      }
      await sync().expect(200, { created: 1 });
      expectVisibleChain(mode === 'desktop' ? [...ids, 'desk-tail'] : ids);
      expect(ids.slice(0, 2).map((id) => messages.get(`teacher-mongo:${id}`).createdAt))
        .toEqual(priorDates);
      await sync().expect(200, { created: 0 });
      expectVisibleChain(mode === 'desktop' ? [...ids, 'desk-tail'] : ids);
      expect(saveMessage).toHaveBeenCalledTimes(mode === 'timestamp-error' ? 8 : 6);
    },
  );

  it.each(['current', 'legacy', 'retried-successor'])(
    'second review 2: inserts before a linked but unfinished successor (%s)', async (mode) => {
      core({ tasks: [mobileTurn2, mobileTurn3] });
      await sync().expect(200, { created: 1 });
      const key = JSON.stringify(['teacher-mongo', conversationId, mobileTurn2.id]);
      batches.set(key, { runId: runId2 }); // Interrupted after linking refs, before completed.
      if (mode === 'legacy') {
        batches.delete(key);
        batches.set(JSON.stringify(['teacher-mongo', conversationId]), { runId: runId2 });
      }
      const successor = mode === 'retried-successor' ? {
        ...mobileTurn2, latest_run: { id: retryId, status: 'succeeded' },
      } : mobileTurn2;
      core({ tasks: [mobileTurn3, successor, {
        ...mobile, latest_run: { id: runId, status: 'failed', code: 'output.truncated' },
      }], firstEvents: [{ type: 'message.final', payload: { text: '半截正文' } }] });
      const ids = [runId, runId2, runId3].flatMap((id) => [
        uuidv5(`${id}:user`, uuidv5.URL), uuidv5(`${id}:assistant`, uuidv5.URL),
      ]);
      await sync().expect(200, { created: 1 });
      expectVisibleChain(ids);
      expect(batches.get(key)).toEqual({ runId: runId2, completed: true });
      await sync().expect(200, { created: 0 });
      expectVisibleChain(ids);
      expect(saveMessage).toHaveBeenCalledTimes(6);
    },
  );

  it.each([1, 60])('review 3: remembers %i empty/error truncations until their run changes', async (count) => {
    const tasks = [], responses = {};
    for (let i = 0; i < count; i++) {
      const rid = `empty-run-${i}`;
      tasks.push({ ...mobile, id: `empty-task-${i}`, latest_run: { id: rid, status: 'failed', code: 'output.truncated' } });
      responses[`/v1/runs/${rid}`] = { run: {
        id: rid, task_id: `empty-task-${i}`, status: 'failed', prompt: '手机问题',
        ended_at: '2026-11-27T08:30:00',
      } };
      responses[`/v1/runs/${rid}/events`] = { events: [
        { type: 'message.final', payload: i % 2 ? { text: '失败提示', kind: 'error' } : { text: '' } },
      ] };
    }
    core({ tasks, responses });
    await sync().expect(200, { created: 0 });
    expect(messages.size).toBe(0);
    for (const task of tasks) {
      expect(batches.get(JSON.stringify(['teacher-mongo', conversationId, task.id])))
        .toEqual({ runId: task.latest_run.id, completed: false });
    }
    for (let i = 0; i < 3; i++) {
      const requests = global.fetch.mock.calls.length;
      await sync().expect(200, { created: 0 });
      expect(global.fetch.mock.calls.length - requests).toBe(1);
    }
    expect(saveMessage).not.toHaveBeenCalled();
    core({ tasks: [{ ...tasks[0], latest_run: { id: retryId, status: 'succeeded' } }], responses: {
      [`/v1/runs/${retryId}`]: { run: {
        id: retryId, task_id: tasks[0].id, status: 'succeeded', prompt: '手机问题',
        ended_at: '2026-11-27T08:45:00',
      } },
    } });
    await sync().expect(200, { created: 1 });
    expect(Array.from(messages.values()).at(-1).text).toBe('重跑结果');
    await sync().expect(200, { created: 0 });
    expect(saveMessage).toHaveBeenCalledTimes(2);
  });

  it.each([
    ['other-teacher', 'our-school', 'other-member'],
    ['other-school-teacher', 'other-school', 'our-member'],
  ])('forwards the identity for %s and imports no owner tasks', async (user, school, member) => {
    core({ tasks: [] });
    await sync().set('x-test-user', user).set('x-test-school', school)
      .set('x-test-member', member).expect(200, { created: 0 });
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(global.fetch.mock.calls[0][1].headers['X-Pico-Membership-Id']).toBe(`${school}:${member}`);
    expect(messages.size).toBe(0);
    expect(batches.size).toBe(0);
  });

  it('imports the final answer and original prompt with an attachment count, then skips repeats', async () => {
    core({
      uploads: [
        { title: 'edu-read · a.png', latest_run: null },
        { title: 'edu-read · b.jpg', latest_run: null },
      ],
    });
    await sync().expect(200, { created: 1 });

    const convo = conversations.get(`teacher-mongo:${conversationId}`);
    expect(convo).toEqual(
      expect.objectContaining({
        conversationId,
        title: mobile.title,
        endpoint: EModelEndpoint.openAI,
        model,
      }),
    );
    const [user, assistant] = Array.from(messages.values());
    expect(user).toMatchObject({
      conversationId,
      parentMessageId: Constants.NO_PARENT,
      isCreatedByUser: true,
      text: '整理备课记录\n\n（手机拍了 2 张照片）',
    });
    expect(assistant).toMatchObject({
      conversationId,
      parentMessageId: user.messageId,
      isCreatedByUser: false,
      text: '备课记录已整理。',
    });
    expect(version(user.messageId)).toBe(5);
    expect(version(assistant.messageId)).toBe(5);
    expect(assistant.messageId).toBe(uuidv5(`${runId}:assistant`, uuidv5.URL));
    expect(convo.messages).toEqual([user._id, assistant._id]);
    await sync().expect(200, { created: 0 });
    expect(updateConvo).toHaveBeenCalledTimes(1);
    expect(saveMessage).toHaveBeenCalledTimes(2);

    conversations.clear();
    messages.clear();
    await sync().expect(200, { created: 0 });
    expect(messages.size).toBe(0);
  });

  it('appends follow-up mobile turns in chronological order without duplicating prior turns or photos', async () => {
    const uploads = [
      { id: 'u1', title: 'edu-read · a.png', latest_run: null, created_at: '2026-11-27T08:14:00' },
      { id: 'u2', title: 'edu-read · b.png', latest_run: null, created_at: '2026-11-27T09:29:00' },
    ];
    core({ tasks: [mobile], uploads: [uploads[0]] });
    await sync().expect(200, { created: 1 });

    core({ tasks: [mobileTurn3, mobileTurn2, mobile], uploads });
    await sync().expect(200, { created: 1 });

    const convo = conversations.get(`teacher-mongo:${conversationId}`);
    const list = Array.from(messages.values());
    expect(list).toHaveLength(6);
    expect(list.map((m) => m.text)).toEqual([
      '整理备课记录\n\n（手机拍了 1 张照片）',
      '备课记录已整理。',
      '补充重难点',
      '已补充三条重难点。',
      '再精简成三条\n\n（手机拍了 1 张照片）',
      '已精简为三条。',
    ]);
    expect(list[0].parentMessageId).toBe(Constants.NO_PARENT);
    for (let i = 1; i < list.length; i++) {
      expect(list[i].parentMessageId).toBe(list[i - 1].messageId);
    }
    expect(convo.messages).toEqual(list.map((m) => m._id));
    expect(convo.title).toBe(mobile.title);
    expect(convo.createdAt).toEqual(new Date('2026-11-27T08:15:00Z'));
    expect(convo.updatedAt).toEqual(new Date('2026-11-27T09:35:00Z'));

    // Repeat sync is strictly idempotent.
    await sync().expect(200, { created: 0 });
    expect(saveMessage).toHaveBeenCalledTimes(6);
  });

  it('imports all turns in ascending order across paginated /v1/tasks on first sync', async () => {
    core({
      tasks: [mobileTurn3, mobileTurn2, mobile],
      taskPages: {
        '/v1/tasks?source=mobile&limit=100': {
          tasks: [mobileTurn3, mobileTurn2],
          has_more: true,
          next_before: 'task-2',
        },
        '/v1/tasks?source=mobile&limit=100&before=task-2': {
          tasks: [mobile],
          has_more: false,
          next_before: null,
        },
      },
    });
    await sync().expect(200, { created: 1 });

    const list = Array.from(messages.values());
    expect(list.map((m) => m.text)).toEqual([
      '整理备课记录',
      '备课记录已整理。',
      '补充重难点',
      '已补充三条重难点。',
      '再精简成三条',
      '已精简为三条。',
    ]);
    expect(list[0].parentMessageId).toBe(Constants.NO_PARENT);
    expect(list[2].parentMessageId).toBe(list[1].messageId);
    expect(list[4].parentMessageId).toBe(list[3].messageId);
    const convo = conversations.get(`teacher-mongo:${conversationId}`);
    expect(convo.createdAt).toEqual(new Date('2026-11-27T08:15:00Z'));
    expect(convo.updatedAt).toEqual(new Date('2026-11-27T09:35:00Z'));
  });

  it('resumes a failed follow-up turn without self-looping parentMessageId', async () => {
    core({ tasks: [mobileTurn2, mobile], turn2EventsAvailable: false });
    await sync().expect(502, { error: 'pico_upstream_unavailable', created: 1 });
    expect(messages.size).toBe(2);

    // Simulate Conversation.updateOne failing after turn 2 messages were already saved.
    core({ tasks: [mobileTurn2, mobile], turn2EventsAvailable: true });
    updateConvo.mockRejectedValueOnce(new Error('mongo timeout'));
    await sync().expect(500, { error: 'pico_task_conversations_sync_failed', created: 0 });
    expect(messages.size).toBe(4);

    await sync().expect(200, { created: 1 });
    const u2Id = uuidv5(`${runId2}:user`, uuidv5.URL);
    const a1Id = uuidv5(`${runId}:assistant`, uuidv5.URL);
    const a2Id = uuidv5(`${runId2}:assistant`, uuidv5.URL);
    expect(messages.get(`teacher-mongo:${u2Id}`).parentMessageId).toBe(a1Id);
    expect(messages.get(`teacher-mongo:${a2Id}`).parentMessageId).toBe(u2Id);
    expect(conversations.get(`teacher-mongo:${conversationId}`).messages).toHaveLength(4);
  });

  it('appends after existing desktop messages without overwriting title or newer updatedAt', async () => {
    const deskUser = {
      _id: 'desk-u1',
      messageId: 'desk-u1',
      conversationId,
      parentMessageId: Constants.NO_PARENT,
      text: '电脑端先聊了一句',
    };
    const deskAsst = {
      _id: 'desk-a1',
      messageId: 'desk-a1',
      conversationId,
      parentMessageId: 'desk-u1',
      text: '电脑端回复',
    };
    messages.set('teacher-mongo:desk-u1', deskUser);
    messages.set('teacher-mongo:desk-a1', deskAsst);
    const desktopUpdatedAt = new Date('2026-11-28T10:00:00Z');
    conversations.set(`teacher-mongo:${conversationId}`, {
      conversationId,
      user: 'teacher-mongo',
      tenantId: null,
      title: '电脑改过的标题',
      messages: ['desk-u1', 'desk-a1'],
      updatedAt: desktopUpdatedAt,
    });
    core({
      tasks: [
        mobile,
        { ...mobile, id: 't-run', conversation_id: 'running', latest_run: { id: 'rr', status: 'running' } },
        { ...mobile, id: 't-fail', conversation_id: 'failed', latest_run: { id: 'rf', status: 'failed' } },
        { ...mobile, id: 't-desk', source: null, conversation_id: 'desktop' },
        { ...mobile, id: 't-none', conversation_id: null },
      ],
    });
    await sync().expect(200, { created: 1 });
    const convo = conversations.get(`teacher-mongo:${conversationId}`);
    expect(convo.title).toBe('电脑改过的标题');
    expect(convo.updatedAt).toEqual(desktopUpdatedAt);
    const u1Id = uuidv5(`${runId}:user`, uuidv5.URL);
    const a1Id = uuidv5(`${runId}:assistant`, uuidv5.URL);
    expect(convo.messages).toEqual(['desk-u1', 'desk-a1', u1Id, a1Id]);
    expect(messages.get(`teacher-mongo:${u1Id}`).parentMessageId).toBe('desk-a1');
    expect(messages.get('teacher-mongo:desk-u1').text).toBe('电脑端先聊了一句');
  });

  it('respects legacy per-conversation completed batch and only appends newer turns', async () => {
    const u1Id = uuidv5(`${runId}:user`, uuidv5.URL);
    const a1Id = uuidv5(`${runId}:assistant`, uuidv5.URL);
    batches.set(JSON.stringify(['teacher-mongo', conversationId]), { runId, completed: true });
    messages.set(`teacher-mongo:${u1Id}`, { _id: u1Id, messageId: u1Id, conversationId, text: '旧一轮' });
    messages.set(`teacher-mongo:${a1Id}`, { _id: a1Id, messageId: a1Id, conversationId, text: '旧一轮答' });
    conversations.set(`teacher-mongo:${conversationId}`, {
      conversationId,
      user: 'teacher-mongo',
      tenantId: null,
      title: '老对话',
      messages: [u1Id, a1Id],
      updatedAt: new Date('2026-11-27T08:30:00Z'),
    });
    core({ tasks: [mobileTurn2, mobile] });
    await sync().expect(200, { created: 1 });
    expect(saveMessage).toHaveBeenCalledTimes(2);
    const u2Id = uuidv5(`${runId2}:user`, uuidv5.URL);
    expect(messages.get(`teacher-mongo:${u2Id}`).parentMessageId).toBe(a1Id);
    expect(conversations.get(`teacher-mongo:${conversationId}`).messages).toHaveLength(4);
  });

  it('serializes concurrent syncs of one user so each turn is imported once', async () => {
    conversations.set(`other-user:${conversationId}`, { title: '别人的对话' });
    core({ tasks: [mobileTurn2, mobile] });
    let second;
    pauseOnce(`/v1/runs/${runId}`, () => (second = sync().then((res) => res)));
    await sync().expect(200, { created: 1 });
    expect((await second).body).toEqual({ created: 0 });
    expect(saveMessage).toHaveBeenCalledTimes(4);
    expect(updateConvo).toHaveBeenCalledTimes(2);
    expect(updateConvo.mock.calls[0][2]).toEqual({ upsert: true, timestamps: false });
    expectSingleChain();
    expect(conversations.get(`other-user:${conversationId}`).title).toBe('别人的对话');
  });

  it('does not make another user wait behind a running sync', async () => {
    core();
    let otherDone = false;
    pauseOnce(`/v1/runs/${runId}`, async () => {
      core({ tasks: [] });
      await sync().set('x-test-user', 'other-user').expect(200, { created: 0 });
      otherDone = true;
    }, 5000);
    await sync().expect(200, { created: 1 });
    expect(otherDone).toBe(true);
  });

  it('keeps one root when a newer sync imports the earlier turn while the first waits on Pico', async () => {
    core({ tasks: [mobileTurn2] }); // Turn 1 is still running when the first sync lists tasks.
    let second;
    pauseOnce(`/v1/runs/${runId2}`, () => {
      core({ tasks: [mobileTurn2, mobile] });
      return (second = sync().then((res) => res));
    });
    await sync().expect(200);
    expect((await second).status).toBe(200);
    expect(messages.size).toBe(4);
    expectSingleChain();
  });

  it('re-reads the tree each turn so a desktop reply sent mid-sync is not forked', async () => {
    const [u1, a1, a2, u3] = [`${runId}:user`, `${runId}:assistant`, `${runId2}:assistant`, `${runId3}:user`].map((s) => uuidv5(s, uuidv5.URL));
    messages.set(`teacher-mongo:${u1}`, { _id: u1, messageId: u1, parentMessageId: Constants.NO_PARENT, conversationId });
    messages.set(`teacher-mongo:${a1}`, { _id: a1, messageId: a1, parentMessageId: u1, conversationId });
    conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: [u1, a1] });
    batches.set(JSON.stringify(['teacher-mongo', conversationId, 'task-1']), { runId, completed: true });
    core({ tasks: [mobileTurn3, mobileTurn2, mobile] });
    pauseOnce(`/v1/runs/${runId3}`, () => {
      messages.set('teacher-mongo:desk-1', { _id: 'desk-1', messageId: 'desk-1', parentMessageId: a2, conversationId });
      conversations.get(`teacher-mongo:${conversationId}`).messages.push('desk-1');
    });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u3}`).parentMessageId).toBe('desk-1');
    expectSingleChain();
  });

  it('creates nothing when the membership has no tasks', async () => {
    core({ tasks: [] });
    await sync().expect(200, { created: 0 });
    expect(updateConvo).not.toHaveBeenCalled();
    expect(saveMessage).not.toHaveBeenCalled();
  });

  it('surfaces an unreachable core as a proxy failure', async () => {
    global.fetch = jest.fn().mockRejectedValue(new Error('ECONNREFUSED'));
    await sync().expect(502, { error: 'pico_upstream_unavailable', created: 0 });
    expect(updateConvo).not.toHaveBeenCalled();
  });

  it('reports conversations already created when a later run cannot be read', async () => {
    core({ tasks: [mobile, olderMobile], olderEventsAvailable: false });
    await sync().expect(502, { error: 'pico_upstream_unavailable', created: 1 });
    expect(conversations.has(`teacher-mongo:${conversationId}`)).toBe(true);
    expect(conversations.size).toBe(1);
    core({ tasks: [mobile, olderMobile] });
    await sync().expect(200, { created: 1 });
    expect(conversations.size).toBe(2);
    expect(messages.size).toBe(4);
  });

  it('preserves the ledger UTC dates for conversations imported together', async () => {
    core({ tasks: [mobile, olderMobile] });
    await sync().expect(200, { created: 2 });
    expect(conversations.get(`teacher-mongo:${conversationId}`)).toMatchObject({
      createdAt: new Date('2026-11-27T08:15:00Z'),
      updatedAt: new Date('2026-11-27T08:30:00Z'),
    });
    expect(conversations.get(`teacher-mongo:${olderConversationId}`)).toMatchObject({
      createdAt: new Date('2026-11-26T08:15:00Z'),
      updatedAt: new Date('2026-11-26T08:30:00Z'),
    });
  });

  it('resumes the original import when a newer run succeeds after a failed save', async () => {
    core();
    updateConvo.mockRejectedValueOnce(new Error('Error saving conversation'));
    await sync().expect(500);
    expect(conversations.size).toBe(0);
    core({ tasks: [{ ...mobile, latest_run: { id: retryId, status: 'succeeded' } }] });
    await sync().expect(200, { created: 1 });
    expect(messages.size).toBe(2);
    expect(Array.from(messages.values()).at(-1).text).toBe('备课记录已整理。');
  });

  it('uses the configured model selected for new desktop conversations', async () => {
    core();
    await sync({ model: 'other-model' }).expect(200, { created: 1 });
    expect(conversations.get(`teacher-mongo:${conversationId}`).model).toBe('other-model');
  });

  it('forwards validated limit and offset on /v1/artifacts and drops out-of-range values', async () => {
    const urls = [];
    global.fetch = jest.fn(async (url) => {
      urls.push(String(url));
      return { ok: true, status: 200, headers: { get: () => 'application/json' }, text: async () => '{"artifacts":[]}' };
    });
    await request(app).get('/api/pico/v1/artifacts?mine=true&limit=200&offset=400').expect(200);
    await request(app).get('/api/pico/v1/artifacts?mine=true&limit=9999&offset=-1').expect(200);
    expect(urls[0]).toMatch(/\/v1\/artifacts\?mine=true&limit=200&offset=400$/);
    expect(urls[1]).toMatch(/\/v1\/artifacts\?mine=true$/);
  });

  it('buckets uploads against all non-upload tasks and drops future/desktop uploads', async () => {
    const runningTurn2 = { ...mobileTurn2, latest_run: { id: runId2, status: 'running' } };
    const deskTask = {
      id: 'desk-t', source: null, conversation_id: conversationId,
      created_at: '2026-11-27T08:40:00', latest_run: { id: 'dr', status: 'succeeded' },
    };
    core({
      tasks: [mobile],
      convoTasks: [mobile, deskTask, runningTurn2],
      uploads: [
        { id: 'u-desk', title: 'edu-read · doc.pdf', latest_run: null, created_at: '2026-11-27T08:39:00' },
        { id: 'u-t2', title: 'edu-read · p2.png', latest_run: null, created_at: '2026-11-27T08:59:00' },
        { id: 'u-late', title: 'edu-read · p3.png', latest_run: null, created_at: '2026-11-27T09:59:00' },
      ],
    });
    await sync().expect(200, { created: 1 });
    expect(Array.from(messages.values())[0].text).toBe('整理备课记录');
  });

  it('matches legacy batches by task_id across retries and filtered earlier turns', async () => {
    batches.set(JSON.stringify(['teacher-mongo', conversationId]), { runId, completed: true });
    core({ tasks: [{ ...mobile, latest_run: { id: retryId, status: 'succeeded' } }] });
    await sync().expect(200, { created: 0 });
    expect(messages.size).toBe(0);
    expect(batches.get(JSON.stringify(['teacher-mongo', conversationId, 'task-1']))).toEqual({
      runId, completed: true,
    });

    batches.clear();
    batches.set(JSON.stringify(['teacher-mongo', conversationId]), { runId, completed: false });
    core({ tasks: [mobileTurn2] });
    await sync().expect(200, { created: 1 });
    expect(Array.from(messages.values())[0].text).toBe('补充重难点');
  });

  it('avoids cycles with desktop replies, preserves leaf order, and cleans orphans on mid-sync delete', async () => {
    const u1 = uuidv5(`${runId}:user`, uuidv5.URL);
    const a1 = uuidv5(`${runId}:assistant`, uuidv5.URL);
    const u2 = uuidv5(`${runId2}:user`, uuidv5.URL);
    const a2 = uuidv5(`${runId2}:assistant`, uuidv5.URL);
    // Out-of-order same-ms messages plus desktop reply under unlinked turn 2.
    messages.set(`teacher-mongo:${a1}`, { _id: a1, messageId: a1, parentMessageId: u1, conversationId });
    messages.set(`teacher-mongo:${u1}`, { _id: u1, messageId: u1, parentMessageId: Constants.NO_PARENT, conversationId });
    messages.set(`teacher-mongo:${u2}`, { _id: u2, messageId: u2, parentMessageId: a1, conversationId });
    messages.set(`teacher-mongo:${a2}`, { _id: a2, messageId: a2, parentMessageId: u2, conversationId });
    messages.set('teacher-mongo:desk-u', { _id: 'desk-u', messageId: 'desk-u', parentMessageId: a2, conversationId });
    conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: [u1, a1] });
    batches.set(JSON.stringify(['teacher-mongo', conversationId, 'task-1']), { runId, completed: true });
    core({ tasks: [mobileTurn3, mobileTurn2, mobile] });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u2}`).parentMessageId).toBe(a1);
    const u3 = uuidv5(`${runId3}:user`, uuidv5.URL);
    expect(messages.get(`teacher-mongo:${u3}`).parentMessageId).toBe('desk-u');
    expect(getMessages).toHaveBeenCalledWith(
      { conversationId, user: 'teacher-mongo' },
      'messageId parentMessageId _id createdAt',
      { sort: { createdAt: 1, _id: 1 } },
    );

    // Mid-sync deletion drops matchedCount to 0 -> deletes newly written orphans and retires the turn.
    conversations.set(`teacher-mongo:${olderConversationId}`, { conversationId: olderConversationId, user: 'teacher-mongo', tenantId: null, messages: [] });
    updateConvo.mockImplementationOnce(async () => ({ upsertedCount: 0, matchedCount: 0, modifiedCount: 0 }));
    core({ tasks: [olderMobile] });
    await sync().expect(200, { created: 0 });
    expect(messages.has(`teacher-mongo:${uuidv5(`${olderRunId}:user`, uuidv5.URL)}`)).toBe(false);
    expect(batches.get(JSON.stringify(['teacher-mongo', olderConversationId, 'task-0']))?.completed).toBe(true);
  });

  it('lets every listed turn go with a conversation deleted mid-sync instead of rebuilding it', async () => {
    conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: [] });
    updateConvo.mockImplementationOnce(async () => {
      conversations.delete(`teacher-mongo:${conversationId}`);
      return { upsertedCount: 0, matchedCount: 0, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn2, mobile] });
    await sync().expect(200, { created: 0 });
    expect(messages.size).toBe(0);
    for (const key of ['task-1', 'task-2']) expect(batches.get(JSON.stringify(['teacher-mongo', conversationId, key]))?.completed).toBe(true);
    // The next sync must not recreate the deleted conversation rooted at a later turn.
    await sync().expect(200, { created: 0 });
    expect(conversations.has(`teacher-mongo:${conversationId}`)).toBe(false);
  });

  it('relinks after the tail when a conversation appears during first create or an unlinked turn is retried', async () => {
    const [u1, a1, u2, a2, u3, a3] = [`${runId}:user`, `${runId}:assistant`, `${runId2}:user`, `${runId2}:assistant`, `${runId3}:user`, `${runId3}:assistant`].map((s) => uuidv5(s, uuidv5.URL));
    const put = (id, parent) => messages.set(`teacher-mongo:${id}`, { _id: id, messageId: id, parentMessageId: parent, conversationId });
    const order = () => Array.from(messages.values()).map((msg) => msg.messageId);
    // A conversation created outside the sync between its read and the insert fails the turn.
    updateConvo.mockImplementationOnce(async () => {
      put(u1, Constants.NO_PARENT); put(a1, u1);
      conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: [u1, a1] });
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn2] });
    await sync().expect(500, { error: 'pico_task_conversations_sync_failed', created: 0 });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u2}`).parentMessageId).toBe(a1);
    expect(order()).toEqual([u1, a1, u2, a2]);
    expectSingleChain();

    // Retrying an unlinked turn saved with NO_PARENT recreates it after the current tail.
    messages = new Map([
      [`teacher-mongo:${u3}`, { _id: 'oid-u3-old', messageId: u3, parentMessageId: Constants.NO_PARENT, conversationId }],
      [`teacher-mongo:${a3}`, { _id: 'oid-a3-old', messageId: a3, parentMessageId: u3, conversationId }],
      ...messages,
    ]);
    core({ tasks: [mobileTurn3] });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u3}`).parentMessageId).toBe(a2);
    expect(messages.get(`teacher-mongo:${u3}`)._id).not.toBe('oid-u3-old');
    expect(order().slice(-2)).toEqual([u3, a3]);
    expectSingleChain();

    core({ taskPages: { '/v1/tasks?source=mobile&limit=100': { tasks: [mobile], has_more: true, next_before: null } } });
    await sync().expect(502, { error: 'pico_upstream_unavailable', created: 0 });
  });

  it('recreates an orphan turn 2 saved before turn 1 after the first create', async () => {
    const [u1, a1, u2, a2] = [`${runId}:user`, `${runId}:assistant`, `${runId2}:user`, `${runId2}:assistant`].map((s) => uuidv5(s, uuidv5.URL));
    messages.set(`teacher-mongo:${u2}`, { _id: 'oid-u2-old', messageId: u2, parentMessageId: Constants.NO_PARENT, conversationId });
    messages.set(`teacher-mongo:${a2}`, { _id: 'oid-a2-old', messageId: a2, parentMessageId: u2, conversationId });
    core({ tasks: [mobileTurn2, mobile] });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u2}`).parentMessageId).toBe(a1);
    expect(messages.get(`teacher-mongo:${u2}`)._id).not.toBe('oid-u2-old');
    expect(Array.from(messages.values()).map((msg) => msg.messageId)).toEqual([u1, a1, u2, a2]);
    expectSingleChain();
  });
});
