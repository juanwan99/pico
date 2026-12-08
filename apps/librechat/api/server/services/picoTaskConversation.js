const mongoose = require('mongoose');
const { v5: uuidv5 } = require('uuid');
const { Constants, EModelEndpoint } = require('librechat-data-provider');
const { getOpenAIModels } = require('@librechat/api');
const { logger } = require('~/config');
const { getConvo, getMessages, saveMessage } = require('~/models');

const endpoint = EModelEndpoint.openAI;
const MAX_TASK_PAGES = 200;

class PicoUpstreamError extends Error {}

function parseUtcDate(raw) {
  const value = String(raw || '');
  return new Date(/[zZ]|[+-]\d{2}:?\d{2}$/.test(value) ? value : `${value}Z`);
}

function compareIsoAsc(a, b) {
  const sa = String(a || '');
  const sb = String(b || '');
  if (sa === sb) {
    return 0;
  }
  const ma = sa ? parseUtcDate(sa).getTime() : Number.NaN;
  const mb = sb ? parseUtcDate(sb).getTime() : Number.NaN;
  if (Number.isFinite(ma) && Number.isFinite(mb) && ma !== mb) {
    return ma < mb ? -1 : 1;
  }
  return sa < sb ? -1 : 1;
}

function compareTasksAsc(a, b) {
  const timeCmp = compareIsoAsc(a.created_at, b.created_at);
  if (timeCmp !== 0) {
    return timeCmp;
  }
  const ia = String(a.id || '');
  const ib = String(b.id || '');
  return ia < ib ? -1 : ia > ib ? 1 : 0;
}

async function readPico(base, headers, path) {
  try {
    const response = await fetch(`${base}${path}`, { headers });
    if (!response.ok) {
      throw new Error(`Pico returned HTTP ${response.status}`);
    }
    return await response.json();
  } catch (cause) {
    throw new PicoUpstreamError(`Pico task sync could not read ${path}`, { cause });
  }
}

async function readAllTasks(read, basePath) {
  const out = [];
  const seenIds = new Set();
  const seenCursors = new Set();
  let cursor = null;
  for (let page = 0; page < MAX_TASK_PAGES; page++) {
    const sep = basePath.includes('?') ? '&' : '?';
    const path = cursor ? `${basePath}${sep}before=${encodeURIComponent(cursor)}` : basePath;
    const data = await read(path);
    const rows = Array.isArray(data?.tasks) ? data.tasks : [];
    for (const row of rows) {
      if (row?.id) {
        if (seenIds.has(row.id)) {
          continue;
        }
        seenIds.add(row.id);
      }
      out.push(row);
    }
    const next =
      typeof data?.next_before === 'string' && data.next_before ? data.next_before : null;
    if (!data?.has_more || !next || seenCursors.has(next)) {
      break;
    }
    seenCursors.add(next);
    cursor = next;
  }
  return out;
}

function countPhotosByTask(conversationTasks, mobileTasks) {
  const counts = new Array(mobileTasks.length).fill(0);
  if (!mobileTasks.length) {
    return counts;
  }
  const uploads = conversationTasks.filter(
    (row) =>
      row.latest_run === null &&
      typeof row.title === 'string' &&
      row.title.startsWith('edu-read · '),
  );
  if (mobileTasks.length === 1) {
    counts[0] = uploads.length;
    return counts;
  }
  for (const upload of uploads) {
    const ts = String(upload.created_at || '');
    if (!ts) {
      counts[0]++;
      continue;
    }
    const idx = mobileTasks.findIndex((task) => compareIsoAsc(task.created_at, ts) >= 0);
    counts[idx === -1 ? mobileTasks.length - 1 : idx]++;
  }
  return counts;
}

function hasMessageRef(convo, messageObjectId) {
  return (
    Array.isArray(convo?.messages) &&
    convo.messages.some((ref) => String(ref) === String(messageObjectId))
  );
}

async function importConversation(read, user, conversationId, rawTasks, preferredModel, onChanged) {
  const tasks = [...rawTasks].sort(compareTasksAsc);
  const ctx = { userId: user.id };
  const convoKey = { conversationId, user: ctx.userId, tenantId: user.tenantId ?? null };
  const batches = mongoose.connection.collection('pico_task_conversation_imports');
  const legacy = await batches.findOne({ _id: JSON.stringify([user.id, conversationId]) });

  let metaLoaded = false;
  let model;
  let photoCounts;
  let existingConvo = null;
  let existingMsgs = null;
  let lastWrittenId = null;
  let notified = false;
  const markChanged = () => {
    if (!notified) {
      notified = true;
      onChanged?.();
    }
  };

  for (let i = 0; i < tasks.length; i++) {
    const task = tasks[i];
    if (legacy?.completed && legacy.runId === task.latest_run.id) {
      continue;
    }
    const taskKey = task.id || task.latest_run.id;
    const filter = { _id: JSON.stringify([user.id, conversationId, taskKey]) };
    // Resume a failed single-run legacy import if it never reached completed=true.
    const seedRunId =
      !legacy?.completed && legacy?.runId && i === 0
        ? legacy.runId
        : task.latest_run.id;
    // A retry resumes the same run's message upserts even if Pico has run the task again.
    const { runId, completed } = await batches.findOneAndUpdate(
      filter,
      { $setOnInsert: { runId: seedRunId } },
      { upsert: true, returnDocument: 'after' },
    );
    if (completed) {
      continue;
    }

    if (!metaLoaded) {
      const [conversationTasks, models, loadedConvo] = await Promise.all([
        readAllTasks(read, `/v1/tasks?conversation_id=${encodeURIComponent(conversationId)}`),
        getOpenAIModels({ user: user.id, userObject: user }),
        getConvo(ctx.userId, conversationId),
      ]);
      model = models.includes(preferredModel) ? preferredModel : models[0];
      photoCounts = countPhotosByTask(conversationTasks, tasks);
      existingConvo = loadedConvo || null;
      metaLoaded = true;
    }

    const [{ run }, { events }] = await Promise.all([
      read(`/v1/runs/${runId}`),
      read(`/v1/runs/${runId}/events`),
    ]);
    const finalText = events.findLast((event) => event.type === 'message.final')?.payload?.text;
    if (typeof finalText !== 'string') {
      throw new PicoUpstreamError(`Pico run ${runId} is missing its final answer`);
    }

    const userMessageId = uuidv5(`${runId}:user`, uuidv5.URL);
    const assistantMessageId = uuidv5(`${runId}:assistant`, uuidv5.URL);
    let parentMessageId = lastWrittenId;
    if (parentMessageId === null) {
      if (existingConvo) {
        if (existingMsgs === null) {
          existingMsgs =
            (await getMessages(
              { conversationId, user: ctx.userId },
              'messageId _id createdAt',
            )) ?? [];
        }
        // Exclude this run's own messages so retrying after a failed Conversation update never loops.
        const prior = existingMsgs.filter(
          (msg) => msg.messageId !== userMessageId && msg.messageId !== assistantMessageId,
        );
        parentMessageId = prior.at(-1)?.messageId ?? Constants.NO_PARENT;
      } else {
        parentMessageId = Constants.NO_PARENT;
      }
    }

    const photoCount = photoCounts[i];
    const text = photoCount ? `${run.prompt}\n\n（手机拍了 ${photoCount} 张照片）` : run.prompt;
    const prevUser = existingMsgs?.find((msg) => msg.messageId === userMessageId);
    const prevAssistant = existingMsgs?.find((msg) => msg.messageId === assistantMessageId);
    const alreadyLinked =
      prevUser &&
      prevAssistant &&
      hasMessageRef(existingConvo, prevUser._id) &&
      hasMessageRef(existingConvo, prevAssistant._id);

    if (!alreadyLinked) {
      // Write messages first so the sidebar only sees complete turns.
      const userMessage = await saveMessage(ctx, {
        conversationId,
        endpoint,
        messageId: userMessageId,
        parentMessageId,
        isCreatedByUser: true,
        sender: 'User',
        text,
      });
      const assistantMessage = await saveMessage(ctx, {
        conversationId,
        endpoint,
        model,
        messageId: assistantMessageId,
        parentMessageId: userMessageId,
        isCreatedByUser: false,
        sender: model,
        text: finalText,
      });
      if (!userMessage || !assistantMessage) {
        throw new Error(`Could not save messages for mobile task conversation ${conversationId}`);
      }
      const endedAt = parseUtcDate(run.ended_at);
      if (!existingConvo) {
        // Match the entire unique index. saveConvo omits tenantId for accounts without a tenant.
        const saved = await mongoose.models.Conversation.updateOne(
          convoKey,
          {
            $setOnInsert: {
              title: task.title,
              endpoint,
              model,
              messages: [userMessage._id, assistantMessage._id],
              createdAt: parseUtcDate(task.created_at),
              updatedAt: endedAt,
            },
          },
          { upsert: true, timestamps: false },
        );
        if (saved.upsertedCount === 1) {
          markChanged();
          existingConvo = { conversationId, messages: [userMessage._id, assistantMessage._id] };
        } else {
          const concurrent = await getConvo(ctx.userId, conversationId);
          existingConvo = concurrent || { conversationId, messages: [] };
          if (
            !hasMessageRef(existingConvo, userMessage._id) ||
            !hasMessageRef(existingConvo, assistantMessage._id)
          ) {
            const appended = await mongoose.models.Conversation.updateOne(
              convoKey,
              {
                $addToSet: { messages: { $each: [userMessage._id, assistantMessage._id] } },
                $max: { updatedAt: endedAt },
              },
              { timestamps: false },
            );
            if (appended.modifiedCount === 1) {
              markChanged();
            }
          }
        }
      } else {
        const appended = await mongoose.models.Conversation.updateOne(
          convoKey,
          {
            $addToSet: { messages: { $each: [userMessage._id, assistantMessage._id] } },
            $max: { updatedAt: endedAt },
          },
          { timestamps: false },
        );
        if (appended.modifiedCount === 1) {
          markChanged();
        }
      }
    }

    await batches.updateOne(filter, { $set: { completed: true } });
    lastWrittenId = assistantMessageId;
  }

  return notified;
}

function syncTaskConversations(picoBase, picoHeaders) {
  return async (req, res) => {
    const base = picoBase();
    const headers = picoHeaders(req);
    const read = (path) => readPico(base, headers, path);
    // Count conversations newly created or incrementally appended so the sidebar refreshes ordering.
    let created = 0;
    try {
      const tasks = await readAllTasks(read, '/v1/tasks');
      const grouped = new Map();
      for (const task of tasks) {
        if (
          task.source === 'mobile' &&
          task.conversation_id &&
          task.latest_run?.status === 'succeeded'
        ) {
          const list = grouped.get(task.conversation_id);
          if (list) {
            list.push(task);
          } else {
            grouped.set(task.conversation_id, [task]);
          }
        }
      }
      for (const [conversationId, convoTasks] of grouped) {
        await importConversation(read, req.user, conversationId, convoTasks, req.body?.model, () => {
          created++;
        });
      }
      res.json({ created });
    } catch (error) {
      logger.error('[pico task conversations sync]', error);
      const upstream = error instanceof PicoUpstreamError;
      res.status(upstream ? 502 : 500).json({
        error: upstream ? 'pico_upstream_unavailable' : 'pico_task_conversations_sync_failed',
        created,
      });
    }
  };
}

module.exports = syncTaskConversations;
