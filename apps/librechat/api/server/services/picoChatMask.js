/**
 * edu-core#11313: login values typed into a page are masked.
 *
 * Only pico knows what was typed and it never says: we ask whether this chat had any, and if
 * so hand it the chat and write back what it changed.
 */
const { logger } = require('@librechat/data-schemas');
const {
  picoBase,
  picoKey,
  membershipFromReq,
  conversationHeader,
} = require('~/server/services/Files/picoOfficeIngest');
const { getConvo, getMessages, saveConvo, updateMessage } = require('~/models');

const context = 'api/server/services/picoChatMask.js';

/** @returns {Promise<{ title: string, messages: object[] } | null>} null: nothing was typed. */
async function askPico(req, conversationId, copy, fetchImpl) {
  const res = await fetchImpl(`${picoBase()}/v1/chat/mask`, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      Authorization: `Bearer ${picoKey()}`,
      'X-Pico-Membership-Id': membershipFromReq(req),
      'X-Conversation-Id': conversationId,
    },
    body: JSON.stringify(copy),
    signal: AbortSignal.timeout(15000),
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}`);
  }
  return res.status === 204 ? null : res.json();
}

/** Called once a turn's messages are saved. A failure is logged; the turn stands. */
async function maskPicoChat(req, chatId, fetchImpl = fetch) {
  const conversationId = conversationHeader(chatId);
  if (!conversationId) {
    return;
  }
  try {
    if (!(await askPico(req, conversationId, {}, fetchImpl))) {
      return;
    }
    const userId = req.user.id;
    const { title } = await getConvo(userId, conversationId);
    const messages = await getMessages(
      { conversationId, user: userId },
      'messageId text content quotes summary -_id',
    );
    const clean = await askPico(req, conversationId, { title, messages }, fetchImpl);
    for (const message of clean.messages) {
      await updateMessage(userId, message, { context });
    }
    if (clean.title !== title) {
      await saveConvo(
        { userId },
        { conversationId, title: clean.title },
        { context, noUpsert: true },
      );
    }
  } catch (error) {
    logger.error(`[picoChatMask] ${conversationId} not masked: ${error?.message || error}`);
  }
}

module.exports = { maskPicoChat };
