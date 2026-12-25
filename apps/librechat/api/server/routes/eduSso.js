/**
 * T-PICO-SSO-LOGIN: school-minted one-time ticket → Pico workbench session.
 * New window lands here, not an edu iframe / subpage.
 */
const { logger } = require('@librechat/data-schemas');
const { findUser, createUser, getUserById, updateUser, getConvo } = require('~/models');
const { setAuthTokens } = require('~/server/services/AuthService');
const { importTaskConversations } = require('~/server/services/picoTaskConversation');
const { isReadOnlyArchiveEnabled } = require('~/server/middleware/picoReadOnlyArchive');
const { picoBase, picoHeaders } = require('./pico');

const ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
const FORBIDDEN_QS = [
  'field',
  'student',
  'page',
  'material',
  'school',
  'school_id',
  'field_id',
  'student_id',
];

function picoApiBase() {
  const raw =
    process.env.PICO_API_BASE || process.env.OPENAI_REVERSE_PROXY || 'http://127.0.0.1:18765';
  try {
    const u = new URL(raw.includes('://') ? raw : `http://${raw}`);
    return `${u.protocol}//${u.host}`;
  } catch {
    return 'http://127.0.0.1:18765';
  }
}

function parentDomainCookie(domain) {
  return typeof domain === 'string' && /(^|\.)weiyuji\.cn$/i.test(String(domain).trim());
}

/** Map consume failures to /login?sso= — teachers have no Pico password. */
function ssoFailReason(err) {
  const code = String(err?.code || '');
  if (code === 'auth.expired') return 'expired';
  if (code === 'auth.missing') return 'missing';
  if (code === 'auth.iss_unknown') return 'upstream';
  const status = Number(err?.status);
  if (Number.isFinite(status) && status >= 500) return 'upstream';
  const msg = String(err?.message || '').toLowerCase();
  if (msg.includes('already used')) return 'used';
  if (/fetch|econnrefused|network|enotfound/i.test(msg)) return 'upstream';
  return 'invalid';
}

function ssoFailLocation(err) {
  return `/login?sso=${ssoFailReason(err)}`;
}

function eduMembershipHeader(user) {
  const eduId = String(user?.eduId || '').trim();
  const schoolId = String(user?.eduSchoolId || '').trim();
  if (ID_RE.test(eduId) && ID_RE.test(schoolId)) {
    return `${schoolId}:${eduId}`;
  }
  if (ID_RE.test(eduId)) {
    return eduId;
  }
  return '';
}

async function consumeTicket(ticket, fetchImpl = fetch) {
  const raw = String(ticket || '').trim();
  if (!raw) {
    const err = new Error('ticket required');
    err.code = 'auth.missing';
    throw err;
  }
  const response = await fetchImpl(`${picoApiBase()}/v1/edu-sso/consume`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
    body: JSON.stringify({ ticket: raw }),
  });
  const json = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = json && typeof json.detail === 'object' ? json.detail : {};
    const err = new Error(detail.message || json.message || 'ticket rejected');
    err.code = detail.code || 'auth.invalid';
    err.status = response.status;
    throw err;
  }
  const schoolId = String(json.school_id || '').trim();
  const membershipId = String(json.membership_id || '').trim();
  if (!ID_RE.test(schoolId) || !ID_RE.test(membershipId)) {
    const err = new Error('bad identity');
    err.code = 'auth.invalid';
    throw err;
  }
  const displayName = String(json.display_name || '')
    .replace(/[\r\n\t]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 80);
  const namedIds = Array.isArray(json.named_ids) ? json.named_ids : [];
  return {
    schoolId,
    membershipId,
    displayName: displayName && displayName !== '学校账号' ? displayName : '',
    namedIds,
    conversationId: String(json.conversation_id || ''),
  };
}

/** Opened from a finished sidebar task: turn it into its conversation first, then land there. */
async function landingPath(user, conversationId) {
  if (!conversationId) return '/c/new';
  if (!isReadOnlyArchiveEnabled()) {
    try {
      await importTaskConversations({ base: picoBase(), headers: picoHeaders({ user }), user, conversationId });
    } catch (err) {
      // The teacher is signed in either way, and an earlier sync may already have made it.
      logger.error('[edu-sso] task conversation import failed', err);
    }
  }
  if (await getConvo(user.id, conversationId)) return `/c/${conversationId}`;
  logger.warn('[edu-sso] conversation is not in the workbench yet', conversationId);
  return '/c/new';
}

function eduDisplayName(displayName, membershipId) {
  const name = String(displayName || '')
    .replace(/[\r\n\t]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 80);
  if (name && name !== '学校账号') return name;
  return `edu-${String(membershipId || '').replace(/-/g, '').slice(0, 12)}`;
}

async function findOrCreateEduUser({ schoolId, membershipId, displayName }) {
  const name = eduDisplayName(displayName, membershipId);
  const existing = await findUser({ provider: 'edu', eduId: membershipId });
  if (existing) {
    const id = existing._id || existing.id;
    const patch = {};
    if (name && existing.name !== name) patch.name = name;
    if (schoolId && existing.eduSchoolId !== schoolId) patch.eduSchoolId = schoolId;
    if (Object.keys(patch).length && id) {
      await updateUser(id, patch);
      return { ...existing, ...patch };
    }
    return existing;
  }
  const createdId = await createUser(
    {
      email: `${membershipId}@edu.pico.sso`,
      emailVerified: true,
      username: `edu-${membershipId.replace(/-/g, '').slice(0, 12)}`,
      name,
      provider: 'edu',
      eduId: membershipId,
      eduSchoolId: schoolId,
    },
    undefined,
    true,
    false,
  );
  return await getUserById(createdId);
}

async function eduSsoController(req, res) {
  try {
    if (parentDomainCookie(process.env.COOKIE_DOMAIN)) {
      logger.warn('[edu-sso] refusing parent-domain COOKIE_DOMAIN');
      return res.redirect(302, '/login?sso=invalid');
    }
    const query = req.query && typeof req.query === 'object' ? req.query : {};
    for (const key of FORBIDDEN_QS) {
      if (Object.prototype.hasOwnProperty.call(query, key)) {
        delete query[key];
      }
    }
    const ticket = typeof query.ticket === 'string' ? query.ticket : '';
    const { schoolId, membershipId, displayName, conversationId } = await consumeTicket(ticket);
    const user = await findOrCreateEduUser({ schoolId, membershipId, displayName });
    const userId = user._id || user.id;
    await setAuthTokens(userId, res, null, req, { sameSite: 'lax' });
    return res.redirect(302, await landingPath({ ...user, id: String(userId) }, conversationId));
  } catch (err) {
    logger.warn('[edu-sso] ticket not accepted', err?.code || err?.message || err);
    return res.redirect(302, ssoFailLocation(err));
  }
}

module.exports = {
  eduSsoController,
  consumeTicket,
  findOrCreateEduUser,
  eduDisplayName,
  eduMembershipHeader,
  picoApiBase,
  parentDomainCookie,
  ssoFailReason,
  ssoFailLocation,
};
