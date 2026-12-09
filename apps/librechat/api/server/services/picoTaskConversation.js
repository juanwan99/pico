const mongoose = require('mongoose');
const { v5: uuidv5 } = require('uuid');
const { Constants, EModelEndpoint } = require('librechat-data-provider');
const { getOpenAIModels } = require('@librechat/api');
const { logger } = require('~/config');
const { deleteMessages, getConvo, getMessages, saveMessage } = require('~/models');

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

function addMessageRefs(convo, refs) {
  if (!Array.isArray(convo.messages)) convo.messages = [];
  for (const ref of refs) if (!hasMessageRef(convo, ref)) convo.messages.push(ref);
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

function recordLocalMessage(msgs, entry, moveToEnd = false) {
  const idx = msgs.findIndex((msg) => msg.messageId === entry.messageId);
  if (idx === -1) msgs.push(entry);
  else if (moveToEnd) { msgs.splice(idx, 1); msgs.push(entry); }
  else msgs[idx] = entry;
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
  const cleanupOrphans = (messageIds) =>
    deleteMessages({ conversationId, user: ctx.userId, messageId: { $in: messageIds } });

  let metaLoaded = false;
  let model;
  let photoCounts;
  let existingConvo = null;
  let existingMsgs = null;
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
      existingMsgs = null;
      continue;
    }
    const taskKey = task.id || task.latest_run.id;
    const filter = { _id: JSON.stringify([user.id, conversationId, taskKey]) };
    const existingBatch = await batches.findOne(filter);
    if (existingBatch?.completed) {
      existingMsgs = null;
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
          existingMsgs = null;
          continue;
        }
        seedRunId = legacy.runId;
      }
    }
    // A retry resumes the same run's message upserts even if Pico has run the task again.
    const { runId, completed } = existingBatch
      ? existingBatch
      : await batches.findOneAndUpdate(
          filter,
          { $setOnInsert: { runId: seedRunId } },
          { upsert: true, returnDocument: 'after' },
        );
    if (completed) {
      existingMsgs = null;
      continue;
    }

    if (!metaLoaded) {
      const convoPath = `/v1/tasks?conversation_id=${encodeURIComponent(conversationId)}&limit=${TASK_PAGE_LIMIT}`;
      const [conversationTasks, models, loadedConvo] = await Promise.all([
        readAllTasks(read, convoPath),
        getOpenAIModels({ user: user.id, userObject: user }),
        getConvo(ctx.userId, conversationId),
      ]);
      model = models.includes(preferredModel) ? preferredModel : models[0];
      photoCounts = countPhotosByTask(conversationTasks, tasks);
      existingConvo = loadedConvo || null;
      metaLoaded = true;
    }

    const [{ run }, { events }] = await Promise.all([
      read(`/v1/runs/${encodeURIComponent(runId)}`),
      read(`/v1/runs/${encodeURIComponent(runId)}/events`),
    ]);
    const finalText = events.findLast((event) => event.type === 'message.final')?.payload?.text;
    if (typeof finalText !== 'string') {
      throw new PicoUpstreamError(`Pico run ${runId} is missing its final answer`);
    }

    if (existingMsgs === null) {
      existingMsgs = existingConvo ? await loadConvoMessages() : [];
    }

    const userMessageId = uuidv5(`${runId}:user`, uuidv5.URL);
    const assistantMessageId = uuidv5(`${runId}:assistant`, uuidv5.URL);
    const pairIds = [userMessageId, assistantMessageId];
    const prevUser = existingMsgs.find((msg) => msg.messageId === userMessageId);
    const prevAssistant = existingMsgs.find((msg) => msg.messageId === assistantMessageId);
    const alreadyLinked = Boolean(
      existingConvo &&
        prevUser &&
        prevAssistant &&
        hasMessageRef(existingConvo, prevUser._id) &&
        hasMessageRef(existingConvo, prevAssistant._id),
    );

    if (!alreadyLinked) {
      const subtree = collectSubtreeIds(existingMsgs, pairIds);
      const priorParent = prevUser?.parentMessageId;
      const canReuseParent =
        typeof priorParent === 'string' &&
        priorParent !== Constants.NO_PARENT &&
        !subtree.has(priorParent) &&
        existingMsgs.some((msg) => msg.messageId === priorParent);
      let parentMessageId = canReuseParent ? priorParent : pickTailMessageId(existingMsgs, subtree);
      const photoCount = photoCounts[i];
      const text = photoCount ? `${run.prompt}\n\n（手机拍了 ${photoCount} 张照片）` : run.prompt;
      const baseUser = {
        conversationId, endpoint, messageId: userMessageId, isCreatedByUser: true, sender: 'User', text,
      };
      const baseAssistant = {
        conversationId, endpoint, model, messageId: assistantMessageId,
        parentMessageId: userMessageId, isCreatedByUser: false, sender: model, text: finalText,
      };
      const savePair = async (nextParent, recreate) => {
        if (recreate) {
          await cleanupOrphans(pairIds);
        }
        const savedUser = await saveMessage(ctx, { ...baseUser, parentMessageId: nextParent });
        const savedAssistant = await saveMessage(ctx, baseAssistant);
        if (!savedUser || !savedAssistant) {
          throw new Error(`Could not save messages for mobile task conversation ${conversationId}`);
        }
        return [savedUser, savedAssistant];
      };
      const appendRefs = async (refs, endedAt) => {
        const appended = await mongoose.models.Conversation.updateOne(
          convoKey,
          { $addToSet: { messages: { $each: refs } }, $max: { updatedAt: endedAt } },
          { timestamps: false },
        );
        if (appended.matchedCount === 0) {
          await cleanupOrphans(pairIds);
          return false;
        }
        if (appended.modifiedCount === 1) markChanged();
        else existingMsgs = null;
        addMessageRefs(existingConvo, refs);
        return true;
      };
      const prevUnlinked = !hasMessageRef(existingConvo, prevUser?._id) && !hasMessageRef(existingConvo, prevAssistant?._id);
      const outOfOrder = Boolean(prevUser && parentMessageId !== Constants.NO_PARENT && existingMsgs.indexOf(prevUser) < existingMsgs.findIndex((msg) => msg.messageId === parentMessageId));
      let recreated = Boolean(prevUser && (parentMessageId !== prevUser.parentMessageId || outOfOrder) && subtree.size === pairIds.length && prevUnlinked);
      // Write messages first so the sidebar only sees complete turns.
      let [userMessage, assistantMessage] = await savePair(parentMessageId, recreated);
      const endedAt = parseUtcDate(run.ended_at);
      let refs = [userMessage._id, assistantMessage._id];
      if (!existingConvo) {
        // Match the entire unique index. saveConvo omits tenantId for accounts without a tenant.
        const saved = await mongoose.models.Conversation.updateOne(
          convoKey,
          { $setOnInsert: { title: task.title, endpoint, model, messages: refs, createdAt: parseUtcDate(task.created_at), updatedAt: endedAt } },
          { upsert: true, timestamps: false },
        );
        if (saved.upsertedCount === 1) {
          markChanged();
          existingConvo = { conversationId, messages: [...refs] };
          existingMsgs = null;
        } else {
          const concurrent = await getConvo(ctx.userId, conversationId);
          if (!concurrent) { await cleanupOrphans(pairIds); return notified; }
          existingConvo = concurrent;
          existingMsgs = await loadConvoMessages();
          const curUser = existingMsgs.find((msg) => msg.messageId === userMessageId);
          const curAsst = existingMsgs.find((msg) => msg.messageId === assistantMessageId);
          const hasUserRef = hasMessageRef(existingConvo, curUser?._id);
          const hasAsstRef = hasMessageRef(existingConvo, curAsst?._id);
          if (hasUserRef && hasAsstRef) {
            existingMsgs = null;
          } else {
            const curSubtree = collectSubtreeIds(existingMsgs, pairIds);
            const linkedMsgs = existingMsgs.filter((msg) => hasMessageRef(existingConvo, msg._id));
            const reparentId = pickTailMessageId(linkedMsgs.length ? linkedMsgs : existingMsgs, curSubtree);
            const reparentOutOfOrder = Boolean(curUser && reparentId !== Constants.NO_PARENT && existingMsgs.indexOf(curUser) < existingMsgs.findIndex((msg) => msg.messageId === reparentId));
            const needReparent = reparentId !== (curUser?.parentMessageId ?? parentMessageId) || reparentOutOfOrder;
            if (needReparent || !curUser || !curAsst) {
              parentMessageId = reparentId;
              if (curSubtree.size === pairIds.length && !hasUserRef && !hasAsstRef) {
                recreated = true;
                [userMessage, assistantMessage] = await savePair(parentMessageId, true);
              } else {
                userMessage = await saveMessage(ctx, { ...baseUser, parentMessageId });
                assistantMessage = curAsst || await saveMessage(ctx, baseAssistant);
                if (!userMessage || !assistantMessage) throw new Error(`Could not reparent message for ${conversationId}`);
              }
            } else {
              parentMessageId = curUser.parentMessageId;
              userMessage = curUser;
              assistantMessage = curAsst;
            }
            refs = [userMessage._id, assistantMessage._id];
            if (!(await appendRefs(refs, endedAt))) return notified;
          }
        }
      } else if (!(await appendRefs(refs, endedAt))) {
        return notified;
      }
      if (existingMsgs !== null) {
        recordLocalMessage(existingMsgs, { _id: userMessage._id, messageId: userMessageId, parentMessageId }, recreated);
        recordLocalMessage(existingMsgs, { _id: assistantMessage._id, messageId: assistantMessageId, parentMessageId: userMessageId }, recreated);
      }
    }

    await batches.updateOne(filter, { $set: { completed: true } });
    if (legacy && !legacy.completed && legacy.runId === runId) {
      await batches.updateOne({ _id: legacyId }, { $set: { completed: true } });
      legacy.completed = true;
    }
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
      const tasks = await readAllTasks(read, `/v1/tasks?source=mobile&limit=${TASK_PAGE_LIMIT}`);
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
