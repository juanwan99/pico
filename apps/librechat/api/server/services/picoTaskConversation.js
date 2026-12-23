const mongoose = require('mongoose');
const { v5: uuidv5 } = require('uuid');
const { Constants, EModelEndpoint } = require('librechat-data-provider');
const { getOpenAIModels } = require('@librechat/api');
const { logger } = require('~/config');
const { deleteMessages, getConvo, getMessages, saveMessage, updateMessage } = require('~/models');

const { mobileReplyId } = require('./picoTaskConversationId');

const endpoint = EModelEndpoint.openAI;
const MAX_TASK_PAGES = 200;
const TASK_PAGE_LIMIT = 100;
const MSG_SELECT = 'messageId parentMessageId _id createdAt';
const MSG_SORT = { sort: { createdAt: 1, _id: 1 } };

class PicoUpstreamError extends Error {}

function parseUtcDate(raw) {
  const value = String(raw || '');
  return new Date(/[zZ]|[+-]\d{2}:?\d{2}$/.test(value) ? value : `${value}Z`);
}

function compareIsoAsc(a, b) {
  const sa = String(a || ''), sb = String(b || '');
  if (sa === sb) return 0;
  const ma = sa ? parseUtcDate(sa).getTime() : Number.NaN;
  const mb = sb ? parseUtcDate(sb).getTime() : Number.NaN;
  if (Number.isFinite(ma) && Number.isFinite(mb) && ma !== mb) return ma < mb ? -1 : 1;
  return sa < sb ? -1 : 1;
}

function compareTasksAsc(a, b) {
  const timeCmp = compareIsoAsc(a.created_at, b.created_at);
  if (timeCmp !== 0) return timeCmp;
  const ia = String(a.id || ''), ib = String(b.id || '');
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
    if (!data?.has_more) {
      return out;
    }
    const next =
      typeof data.next_before === 'string' && data.next_before ? data.next_before : null;
    if (!next || seenCursors.has(next)) {
      throw new PicoUpstreamError(`Invalid pagination cursor while reading ${basePath}`);
    }
    seenCursors.add(next);
    cursor = next;
  }
  throw new PicoUpstreamError(`Exceeded ${MAX_TASK_PAGES} pages while reading ${basePath}`);
}

function taskBucketKey(row) {
  return row?.id ? `id:${row.id}` : `run:${row?.latest_run?.id || ''}`;
}

function countPhotosByTask(conversationTasks, mobileTasks) {
  const counts = new Array(mobileTasks.length).fill(0);
  const boundaries = conversationTasks.filter((row) => row && row.latest_run !== null).sort(compareTasksAsc);
  if (!mobileTasks.length || !boundaries.length) return counts;
  const mobileIndex = new Map(mobileTasks.map((task, idx) => [taskBucketKey(task), idx]));
  for (const row of conversationTasks) {
    if (!row || row.latest_run !== null || typeof row.title !== 'string' || !row.title.startsWith('edu-read · ')) continue;
    const ts = String(row.created_at || '');
    const target = ts ? boundaries.find((task) => compareIsoAsc(task.created_at, ts) >= 0) : boundaries[0];
    const idx = target ? mobileIndex.get(taskBucketKey(target)) : undefined;
    if (idx !== undefined) counts[idx]++;
  }
  return counts;
}

function hasMessageRef(convo, messageObjectId) {
  return messageObjectId != null && Array.isArray(convo?.messages) &&
    convo.messages.some((ref) => String(ref) === String(messageObjectId));
}

function collectSubtreeIds(msgs, rootIds) {
  const excluded = new Set(rootIds);
  let grew = true;
  while (grew) {
    grew = false;
    for (const msg of msgs) {
      if (msg?.messageId && !excluded.has(msg.messageId) && excluded.has(msg.parentMessageId)) {
        excluded.add(msg.messageId);
        grew = true;
      }
    }
  }
  return excluded;
}

function pickTailMessageId(msgs, excludeIds) {
  const prior = msgs.filter((msg) => !excludeIds.has(msg.messageId));
  if (!prior.length) return Constants.NO_PARENT;
  const parents = new Set(prior.map((msg) => msg.parentMessageId).filter(Boolean));
  const leaves = prior.filter((msg) => !parents.has(msg.messageId));
  return (leaves.length ? leaves : prior).at(-1).messageId;
}

async function importConversation(read, user, conversationId, rawTasks, preferredModel, onChanged) {
  const tasks = [...rawTasks].sort(compareTasksAsc);
  const ctx = { userId: user.id };
  const convoKey = { conversationId, user: ctx.userId, tenantId: user.tenantId ?? null };
  const batches = mongoose.connection.collection('pico_task_conversation_imports');
  const legacyId = JSON.stringify([user.id, conversationId]);
  const legacy = await batches.findOne({ _id: legacyId });

  let legacyTaskIdLoaded = false;
  let legacyTaskId = null;
  const resolveLegacyTaskId = async () => {
    if (legacyTaskIdLoaded) return legacyTaskId;
    legacyTaskIdLoaded = true;
    if (!legacy?.runId) return null;
    const direct = tasks.find((task) => task.latest_run.id === legacy.runId);
    if (direct?.id) return (legacyTaskId = direct.id);
    const { run: legacyRun } = await read(`/v1/runs/${encodeURIComponent(legacy.runId)}`);
    return (legacyTaskId = legacyRun?.task_id || null);
  };

  const loadConvoMessages = async () =>
    (await getMessages({ conversationId, user: ctx.userId }, MSG_SELECT, MSG_SORT)) ?? [];
  // Delete exact documents read or written by this turn, never whatever now holds their messageIds.
  const deleteByIds = (ids) =>
    deleteMessages({ conversationId, user: ctx.userId, _id: { $in: ids.filter((id) => id != null) } });

  let metaLoaded = false;
  let model;
  let photoCounts;
  let conversationTasks;
  let importedBatches;
  let notified = false;
  const markChanged = () => {
    if (!notified) {
      notified = true;
      onChanged?.();
    }
  };

  const batchFilter = (task) => ({ _id: JSON.stringify([user.id, conversationId, task.id || task.latest_run.id]) });

  for (let i = 0; i < tasks.length; i++) {
    const task = tasks[i];
    if (legacy?.completed && legacy.runId === task.latest_run.id) {
      continue;
    }
    const filter = batchFilter(task);
    const existingBatch = await batches.findOne(filter);
    if (existingBatch?.completed) {
      continue;
    }
    let seedRunId = task.latest_run.id;
    if (!existingBatch && legacy?.runId) {
      const matchedTaskId = await resolveLegacyTaskId();
      if (matchedTaskId && task.id === matchedTaskId) {
        if (legacy.completed) {
          await batches.findOneAndUpdate(
            filter,
            { $setOnInsert: { runId: legacy.runId, completed: true } },
            { upsert: true, returnDocument: 'after' },
          );
          continue;
        }
        seedRunId = legacy.runId;
      }
    }
    // A retry resumes the same run's message upserts even if Pico has run the task again.
    let { runId, completed } = existingBatch
      ? existingBatch
      : await batches.findOneAndUpdate(
          filter,
          { $setOnInsert: { runId: seedRunId } },
          { upsert: true, returnDocument: 'after' },
        );
    if (completed) {
      continue;
    }
    // Missing completed means an interrupted import; false means this run had no body.
    if (completed === false) {
      if (runId === task.latest_run.id) continue;
      runId = task.latest_run.id;
      await batches.updateOne(filter, { $set: { runId }, $unset: { completed: '' } });
    }

    if (!metaLoaded) {
      const convoPath = `/v1/tasks?conversation_id=${encodeURIComponent(conversationId)}&limit=${TASK_PAGE_LIMIT}`;
      const [conversationRows, models] = await Promise.all([
        readAllTasks(read, convoPath),
        getOpenAIModels({ user: user.id, userObject: user }),
      ]);
      model = models.includes(preferredModel) ? preferredModel : models[0];
      photoCounts = countPhotosByTask(conversationRows, tasks);
      conversationTasks = conversationRows.filter((row) => row.source === 'mobile' && row.latest_run)
        .sort(compareTasksAsc);
      const storedBatches = await batches.find({
        _id: { $in: conversationTasks.map((row) => batchFilter(row)._id) },
      }).toArray();
      importedBatches = new Map(storedBatches.map((batch) => [batch._id, batch]));
      metaLoaded = true;
    }

    let run, final;
    // Keep a resumable batch's answer. Only an inspected empty run yields to the latest retry.
    for (const candidateId of new Set([runId, task.latest_run.id])) {
      if (candidateId !== runId) {
        runId = candidateId;
        await batches.updateOne(filter, { $set: { runId }, $unset: { completed: '' } });
      }
      const [{ run: candidateRun }, { events }] = await Promise.all([
        read(`/v1/runs/${encodeURIComponent(runId)}`),
        read(`/v1/runs/${encodeURIComponent(runId)}/events`),
      ]);
      run = candidateRun;
      final = events.findLast((event) => event.type === 'message.final' && (
        run.status !== 'failed' || (
          typeof event.payload?.text === 'string' && event.payload.text.trim() &&
          event.payload.kind !== 'error'
        )
      ));
      if (final || run.status !== 'failed') break;
      await batches.updateOne(filter, { $set: { completed: false } });
    }
    if (!final && run.status === 'failed') continue;
    const finalText = final?.payload?.text;
    if (typeof finalText !== 'string') {
      throw new PicoUpstreamError(`Pico run ${runId} is missing its final answer`);
    }

    // Read the tree after the upstream reads: desktop replies may have landed meanwhile.
    const convo = await getConvo(ctx.userId, conversationId);
    const existingMsgs = convo ? await loadConvoMessages() : [];
    const userMessageId = uuidv5(`${runId}:user`, uuidv5.URL);
    const assistantMessageId = mobileReplyId(runId);
    const pairIds = [userMessageId, assistantMessageId];
    const prevUser = existingMsgs.find((msg) => msg.messageId === userMessageId);
    const prevAssistant = existingMsgs.find((msg) => msg.messageId === assistantMessageId);
    const prevUserLinked = hasMessageRef(convo, prevUser?._id);
    const prevAssistantLinked = hasMessageRef(convo, prevAssistant?._id);
    const subtree = collectSubtreeIds(existingMsgs, pairIds);
    let nextUser;
    for (const later of conversationTasks) {
      if (compareTasksAsc(later, task) <= 0) continue;
      const laterBatch = importedBatches.get(batchFilter(later)._id);
      let laterRunId = laterBatch?.runId;
      if (!laterRunId && legacy?.runId && later.id === await resolveLegacyTaskId()) {
        laterRunId = legacy.runId;
      }
      if (!laterRunId) continue;
      const messageId = uuidv5(`${laterRunId}:user`, uuidv5.URL);
      const linked = existingMsgs.find((message) => message.messageId === messageId);
      if (hasMessageRef(convo, linked?._id) && !subtree.has(messageId)) {
        nextUser = linked;
        break;
      }
    }

    const needsLink = !prevUserLinked || !prevAssistantLinked;
    let userMessage = prevUser, assistantMessage = prevAssistant;
    if (needsLink) {
      const priorParent = prevUser?.parentMessageId;
      const canReuseParent =
        typeof priorParent === 'string' &&
        priorParent !== Constants.NO_PARENT &&
        !subtree.has(priorParent) &&
        existingMsgs.some((msg) => msg.messageId === priorParent);
      const parentMessageId = nextUser ? nextUser.parentMessageId
        : canReuseParent ? priorParent : pickTailMessageId(existingMsgs, subtree);
      // Recreate an unlinked pair that moves to a new parent so its createdAt follows that parent.
      if (
        prevUser &&
        parentMessageId !== prevUser.parentMessageId &&
        subtree.size === pairIds.length &&
        !prevUserLinked &&
        !prevAssistantLinked
      ) {
        await deleteByIds([prevUser._id, prevAssistant?._id]);
      }
      const photoCount = photoCounts[i];
      const text = photoCount ? `${run.prompt}\n\n（附件 ${photoCount} 个）` : run.prompt;
      // Write messages first so the sidebar only sees complete turns.
      userMessage = await saveMessage(ctx, {
        conversationId, endpoint, messageId: userMessageId, parentMessageId,
        isCreatedByUser: true, sender: 'User', text,
      });
      assistantMessage = await saveMessage(ctx, {
        conversationId, endpoint, model, messageId: assistantMessageId,
        parentMessageId: userMessageId, isCreatedByUser: false, sender: model, text: finalText,
      });
      if (!userMessage || !assistantMessage) {
        throw new Error(`Could not save messages for mobile task conversation ${conversationId}`);
      }
    }

    if (nextUser) {
      // LibreChat builds the tree in createdAt order. Keep each affected child after its
      // parent, including successors imported together before this turn became recoverable.
      const tree = new Map([...existingMsgs, userMessage, assistantMessage]
        .map((message) => [message.messageId, { ...message }]));
      tree.get(nextUser.messageId).parentMessageId = assistantMessageId;
      const children = new Map();
      for (const message of tree.values()) {
        const list = children.get(message.parentMessageId) || [];
        list.push(message.messageId);
        children.set(message.parentMessageId, list);
      }
      const pending = [userMessageId];
      for (let j = 0; j < pending.length; j++) {
        const message = tree.get(pending[j]);
        const parent = tree.get(message.parentMessageId);
        const sourceDate = message.messageId === userMessageId ? parseUtcDate(task.created_at)
          : message.messageId === assistantMessageId ? parseUtcDate(run.ended_at)
            : new Date(message.createdAt);
        const createdAt = new Date(Math.max(sourceDate.getTime(),
          parent ? new Date(parent.createdAt).getTime() + 1 : -Infinity));
        // saveMessage's timestamps middleware ignores createdAt; use the existing date write.
        if (createdAt.getTime() !== new Date(message.createdAt).getTime()) {
          await mongoose.models.Message.updateOne(
            { _id: message._id, user: ctx.userId, conversationId },
            { $set: { createdAt } },
            { timestamps: false, overwriteImmutable: true },
          );
        }
        message.createdAt = createdAt;
        pending.push(...(children.get(message.messageId) || []));
      }
    }

    if (needsLink) {
      const refs = [userMessage._id, assistantMessage._id];
      const endedAt = parseUtcDate(run.ended_at);
      if (!convo) {
        // Match the entire unique index. saveConvo omits tenantId for accounts without a tenant.
        const saved = await mongoose.models.Conversation.updateOne(
          convoKey,
          { $setOnInsert: { title: task.title, endpoint, model, messages: refs, createdAt: parseUtcDate(task.created_at), updatedAt: endedAt } },
          { upsert: true, timestamps: false },
        );
        if (saved.upsertedCount !== 1) {
          // Created outside this sync after the read above; the next sync relinks the turn after its tail.
          throw new Error(`Conversation ${conversationId} appeared while importing a mobile task`);
        }
        markChanged();
      } else {
        const appended = await mongoose.models.Conversation.updateOne(
          convoKey,
          { $addToSet: { messages: { $each: refs } }, $max: { updatedAt: endedAt } },
          { timestamps: false },
        );
        if (appended.matchedCount === 0) {
          // Deleted mid-sync: drop what was just written; this and the later listed turns go with it.
          await deleteByIds(refs);
          for (const rest of tasks.slice(i)) {
            await batches.updateOne(batchFilter(rest), { $set: { completed: true }, $setOnInsert: { runId: rest.latest_run.id } }, { upsert: true });
          }
          return notified;
        }
        if (appended.modifiedCount === 1) markChanged();
      }
    }

    // Also finish this step after a prior sync attached the pair but failed to reconnect its successor.
    if (nextUser) {
      await updateMessage(ctx.userId, {
        messageId: nextUser.messageId, parentMessageId: assistantMessageId,
      });
      markChanged();
    }
    await batches.updateOne(filter, { $set: { completed: true } });
    if (legacy && !legacy.completed && legacy.runId === runId) {
      await batches.updateOne({ _id: legacyId }, { $set: { completed: true } });
      legacy.completed = true;
    }
  }

  return notified;
}

// Mobile sync runs on sidebar mount and every window focus, possibly from several tabs.
// Running one user's syncs one after another keeps each turn's tree read and write consistent.
const userSyncTails = new Map();

async function lockUserSync(userId) {
  const key = String(userId);
  const prev = userSyncTails.get(key);
  let release;
  const mine = new Promise((resolve) => {
    release = resolve;
  });
  userSyncTails.set(key, mine);
  await prev;
  return () => {
    release();
    if (userSyncTails.get(key) === mine) userSyncTails.delete(key);
  };
}

/** Import a user's finished mobile tasks; with conversationId, only that conversation's. */
async function importTaskConversations({ base, headers, user, model, conversationId, onChanged }) {
  const read = (path) => readPico(base, headers, path);
  const unlock = await lockUserSync(user.id);
  try {
    const only = conversationId ? `&conversation_id=${encodeURIComponent(conversationId)}` : '';
    const tasks = await readAllTasks(read, `/v1/tasks?source=mobile${only}&limit=${TASK_PAGE_LIMIT}`);
    const grouped = new Map();
    for (const task of tasks) {
      if (
        task.source === 'mobile' &&
        task.conversation_id &&
        (task.latest_run?.status === 'succeeded' || (
          task.latest_run?.status === 'failed' && task.latest_run.code === 'output.truncated'
        ))
      ) {
        const list = grouped.get(task.conversation_id);
        if (list) {
          list.push(task);
        } else {
          grouped.set(task.conversation_id, [task]);
        }
      }
    }
    for (const [id, convoTasks] of grouped) {
      await importConversation(read, user, id, convoTasks, model, onChanged);
    }
  } finally {
    unlock();
  }
}

function syncTaskConversations(picoBase, picoHeaders) {
  return async (req, res) => {
    // Count conversations newly created or incrementally appended so the sidebar refreshes ordering.
    let created = 0;
    try {
      await importTaskConversations({
        base: picoBase(),
        headers: picoHeaders(req),
        user: req.user,
        model: req.body?.model,
        onChanged: () => {
          created++;
        },
      });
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
module.exports.importTaskConversations = importTaskConversations;
