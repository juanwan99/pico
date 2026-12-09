const express = require('express');
const request = require('supertest');
const { EModelEndpoint, Constants } = require('librechat-data-provider');
const { getOpenAIModels } = require('@librechat/api');
const mongoose = require('mongoose');
const { version, v5: uuidv5 } = require('uuid');
const { deleteMessages, getConvo, getMessages, saveMessage } = require('~/models');

jest.mock('@librechat/api', () => ({ getOpenAIModels: jest.fn() }), { virtual: true });

jest.mock('~/models', () => ({
  deleteMessages: jest.fn(),
  getConvo: jest.fn(),
  getMessages: jest.fn(),
  saveMessage: jest.fn(),
}));

jest.mock('~/server/middleware', () => ({
  requireJwtAuth: (req, _res, next) => {
    req.user = { id: 'teacher-mongo', eduSchoolId: 'our-school', eduId: 'our-member' };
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
  let messages;
  const oldFetch = global.fetch;

  function core({
    tasks = [mobile],
    taskPages = null,
    convoTasks = null,
    uploads = [],
    olderEventsAvailable = true,
    turn2EventsAvailable = true,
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
          run: { id: runId, task_id: 'task-1', prompt: '整理备课记录', ended_at: '2026-11-27T08:30:00' },
        },
        [`/v1/runs/${runId2}`]: {
          run: { id: runId2, task_id: 'task-2', prompt: '补充重难点', ended_at: '2026-11-27T09:05:00' },
        },
        [`/v1/runs/${runId3}`]: {
          run: { id: runId3, task_id: 'task-3', prompt: '再精简成三条', ended_at: '2026-11-27T09:35:00' },
        },
        [`/v1/runs/${retryId}`]: {
          run: { id: retryId, task_id: 'task-1', prompt: '整理备课记录', ended_at: '2026-11-27T08:45:00' },
        },
        [`/v1/runs/${olderRunId}`]: {
          run: { id: olderRunId, task_id: 'task-0', prompt: '整理昨天的记录', ended_at: '2026-11-26T08:30:00' },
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
          events: [
            { type: 'message.final', payload: { text: '旧稿' } },
            { type: 'message.final', payload: { text: '备课记录已整理。' } },
            { type: 'run.status', payload: { status: 'succeeded' } },
          ],
        },
      }[key];
      if (!data) {
        throw new Error(`Unexpected core path ${key}`);
      }
      return { ok: true, json: async () => data };
    });
  }

  beforeEach(() => {
    getOpenAIModels.mockResolvedValue([model, 'other-model']);
    conversations = new Map();
    mongoose.models.Conversation = { updateOne: updateConvo };
    messages = new Map();
    batches = new Map();
    jest.spyOn(mongoose.connection, 'collection').mockReturnValue({
      findOne: async ({ _id }) => (batches.has(_id) ? { ...batches.get(_id) } : null),
      findOneAndUpdate: async ({ _id }, { $setOnInsert }) => {
        if (!batches.has(_id)) {
          batches.set(_id, { ...$setOnInsert });
        }
        return { ...batches.get(_id) };
      },
      updateOne: async ({ _id }, { $set }) => Object.assign(batches.get(_id), $set),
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
    saveMessage.mockImplementation(async ({ userId }, message) => {
      const key = `${userId}:${message.messageId}`, existing = messages.get(key);
      const gen = existing ? 0 : (oidGen.get(key) || 0) + 1;
      if (gen) oidGen.set(key, gen);
      const saved = { ...message, _id: existing?._id || (gen === 1 ? message.messageId : `${message.messageId}#${gen}`) };
      messages.set(key, saved); return saved;
    });
    deleteMessages.mockImplementation(async ({ conversationId: cid, user, messageId }) => {
      const ids = messageId?.$in || [];
      for (const mid of ids) {
        const key = `${user}:${mid}`;
        if (messages.get(key)?.conversationId === cid) {
          messages.delete(key);
        }
      }
      return { deletedCount: ids.length };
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

  it('creates only one copy across two simultaneous requests and keeps another user separate', async () => {
    conversations.set(`other-user:${conversationId}`, { title: '别人的对话' });
    core();
    let bothWriting;
    const barrier = new Promise((resolve) => {
      bothWriting = resolve;
    });
    let writes = 0;
    const arrive = async () => {
      if (++writes === 2) {
        bothWriting();
      }
      await barrier;
    };
    const upsert = updateConvo.getMockImplementation();
    updateConvo.mockImplementation(async (...args) => {
      await arrive();
      return upsert(...args);
    });

    await Promise.all([sync().expect(200), sync().expect(200)]);
    expect(updateConvo).toHaveBeenCalledTimes(2);
    expect(updateConvo.mock.calls[0][2]).toEqual({ upsert: true, timestamps: false });
    expect(conversations.size).toBe(2);
    expect(conversations.has(`teacher-mongo:${conversationId}`)).toBe(true);
    expect(messages.size).toBe(2);
    expect(Array.from(messages.values())[0].text).toBe('整理备课记录');
    expect(conversations.get(`other-user:${conversationId}`).title).toBe('别人的对话');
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

    // Mid-sync deletion drops matchedCount to 0 -> deletes newly written orphans and leaves batch incomplete.
    conversations.set(`teacher-mongo:${olderConversationId}`, { conversationId: olderConversationId, user: 'teacher-mongo', tenantId: null, messages: [] });
    updateConvo.mockImplementationOnce(async () => ({ upsertedCount: 0, matchedCount: 0, modifiedCount: 0 }));
    core({ tasks: [olderMobile] });
    await sync().expect(200, { created: 0 });
    expect(messages.has(`teacher-mongo:${uuidv5(`${olderRunId}:user`, uuidv5.URL)}`)).toBe(false);
    expect(batches.get(JSON.stringify(['teacher-mongo', olderConversationId, 'task-0']))?.completed).not.toBe(true);
  });

  it('reparents loser on concurrent first-create of distinct turns and throws on invalid pagination cursor', async () => {
    const u1 = uuidv5(`${runId}:user`, uuidv5.URL);
    const a1 = uuidv5(`${runId}:assistant`, uuidv5.URL);
    const u2 = uuidv5(`${runId2}:user`, uuidv5.URL);
    updateConvo.mockImplementationOnce(async () => {
      messages.set(`teacher-mongo:${u1}`, { _id: u1, messageId: u1, parentMessageId: Constants.NO_PARENT, conversationId });
      messages.set(`teacher-mongo:${a1}`, { _id: a1, messageId: a1, parentMessageId: u1, conversationId });
      conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: [u1, a1] });
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn2] });
    await sync().expect(200, { created: 1 });
    const a2 = uuidv5(`${runId2}:assistant`, uuidv5.URL);
    expect(messages.get(`teacher-mongo:${u2}`).parentMessageId).toBe(a1);
    expect(Array.from(messages.keys()).map((k) => k.split(':')[1])).toEqual([u1, a1, u2, a2]);

    // Retrying an unlinked turn saved with NO_PARENT/dangling parent recreates it after the current tail.
    const u3 = uuidv5(`${runId3}:user`, uuidv5.URL);
    const a3 = uuidv5(`${runId3}:assistant`, uuidv5.URL);
    const before = new Map([
      [`teacher-mongo:${u3}`, { _id: u3, messageId: u3, parentMessageId: Constants.NO_PARENT, conversationId }],
      [`teacher-mongo:${a3}`, { _id: a3, messageId: a3, parentMessageId: u3, conversationId }],
      ...messages,
    ]);
    messages = before;
    core({ tasks: [mobileTurn3] });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u3}`).parentMessageId).toBe(a2);
    expect(Array.from(messages.keys()).map((k) => k.split(':')[1]).slice(-2)).toEqual([u3, a3]);

    core({ taskPages: { '/v1/tasks?source=mobile&limit=100': { tasks: [mobile], has_more: true, next_before: null } } });
    await sync().expect(502, { error: 'pico_upstream_unavailable', created: 0 });
  });

  it('reloads existingMsgs after skipping a batch completed mid-sync or matching concurrent upsert refs', async () => {
    const u1 = uuidv5(`${runId}:user`, uuidv5.URL);
    const a1 = uuidv5(`${runId}:assistant`, uuidv5.URL);
    const u2 = uuidv5(`${runId2}:user`, uuidv5.URL);
    const a2 = uuidv5(`${runId2}:assistant`, uuidv5.URL);
    const u3 = uuidv5(`${runId3}:user`, uuidv5.URL);
    updateConvo.mockImplementationOnce(async () => {
      for (const [id, parent] of [[u1, Constants.NO_PARENT], [a1, u1], [u2, a1], [a2, u2]]) {
        messages.set(`teacher-mongo:${id}`, { _id: id, messageId: id, parentMessageId: parent, conversationId });
      }
      conversations.set(`teacher-mongo:${conversationId}`, {
        conversationId, user: 'teacher-mongo', tenantId: null, messages: [u1, a1, u2, a2],
      });
      batches.set(JSON.stringify(['teacher-mongo', conversationId, 'task-2']), { runId: runId2, completed: true });
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn3, mobileTurn2, mobile] });
    await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u3}`).parentMessageId).toBe(a2);
  });

  it('recreates orphan turn-2 after first-create, skips rebuilt linked _ids, refreshes refs[1], and invalidates cache on modifiedCount=0', async () => {
    const [u1, a1, u2, a2, u3, a3] = [`${runId}:user`, `${runId}:assistant`, `${runId2}:user`, `${runId2}:assistant`, `${runId3}:user`, `${runId3}:assistant`].map((s) => uuidv5(s, uuidv5.URL));
    const put = (id, _id, parent) => messages.set(`teacher-mongo:${id}`, { _id, messageId: id, parentMessageId: parent, conversationId });
    const reset = () => { conversations.clear(); messages.clear(); batches.clear(); };
    // 1) Orphan turn-2 saved before turn-1 is recreated after first-create of turn-1.
    put(u2, 'oid-u2-old', Constants.NO_PARENT); put(a2, 'oid-a2-old', u2);
    core({ tasks: [mobileTurn2, mobile] }); await sync().expect(200, { created: 1 });
    expect(messages.get(`teacher-mongo:${u2}`).parentMessageId).toBe(a1);
    expect(messages.get(`teacher-mongo:${u2}`)._id).not.toBe('oid-u2-old');
    expect(Array.from(messages.keys()).map((k) => k.split(':')[1])).toEqual([u1, a1, u2, a2]);
    // 2) Concurrent first-create loser checks rebuilt current _ids: skips delete/append when linked.
    reset();
    updateConvo.mockImplementationOnce(async () => {
      put(u1, 'oid-u1', Constants.NO_PARENT); put(a1, 'oid-a1', u1); put(u2, 'oid-u2-r', a1); put(a2, 'oid-a2-r', u2);
      conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: ['oid-u1', 'oid-a1', 'oid-u2-r', 'oid-a2-r'] });
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn2] }); await sync().expect(200, { created: 0 });
    expect(conversations.get(`teacher-mongo:${conversationId}`).messages).toEqual(['oid-u1', 'oid-a1', 'oid-u2-r', 'oid-a2-r']);
    // 2b) curSubtree > 2 with rebuilt assistant appends live curAsst._id instead of stale deleted ref.
    reset();
    updateConvo.mockImplementationOnce(async () => {
      put(u1, 'oid-u1', Constants.NO_PARENT); put(a1, 'oid-a1', u1); put(u2, 'oid-u2-l', Constants.NO_PARENT); put(a2, 'oid-a2-l', u2); put('desk-r', 'oid-dr', a2);
      conversations.set(`teacher-mongo:${conversationId}`, { conversationId, user: 'teacher-mongo', tenantId: null, messages: ['oid-u1', 'oid-a1'] });
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn2] }); await sync().expect(200, { created: 1 });
    expect(conversations.get(`teacher-mongo:${conversationId}`).messages).toEqual(['oid-u1', 'oid-a1', 'oid-u2-l', 'oid-a2-l']);
    // 3) appendRefs with modifiedCount=0 invalidates existingMsgs so turn-3 attaches to desktop tail.
    batches.delete(JSON.stringify(['teacher-mongo', conversationId, 'task-2']));
    conversations.get(`teacher-mongo:${conversationId}`).messages = ['oid-u1', 'oid-a1'];
    updateConvo.mockImplementationOnce(async () => {
      conversations.get(`teacher-mongo:${conversationId}`).messages.push('oid-u2-l', 'oid-a2-l', 'oid-d2'); put('desk-2', 'oid-d2', 'desk-r');
      return { upsertedCount: 0, matchedCount: 1, modifiedCount: 0 };
    });
    core({ tasks: [mobileTurn3, mobileTurn2] }); await sync().expect(200, { created: 1 });
    expect([messages.get(`teacher-mongo:${u3}`).parentMessageId, messages.get(`teacher-mongo:${a3}`).parentMessageId]).toEqual(['desk-2', u3]);
  });
});
