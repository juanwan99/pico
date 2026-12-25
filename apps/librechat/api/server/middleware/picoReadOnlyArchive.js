/**
 * Pico #2070: legacy LibreChat workbench read-only archive mode.
 *
 * When PICO_WORKBENCH_READONLY is "1" or "true":
 * - GET/HEAD /api/banner returns a non-dismissible archive banner pointing to the new workbench.
 * - All GET/HEAD/OPTIONS requests pass through so teachers can view and download history/files.
 * - Only essential auth/session and RUM telemetry POST endpoints pass through.
 * - Every other /api/* write request is rejected with 403 (code: "workbench_readonly").
 *
 * Disabled by default; when disabled, passes every request straight to next().
 */
const path = require('path');

const DEFAULT_NEW_URL = 'https://desk.weiyuji.com';
const DEFAULT_ARCHIVE_UNTIL = '2027-01-24';

const READ_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

const ALLOWED_POST_PATHS = new Set([
  '/api/auth/login',
  '/api/auth/logout',
  '/api/auth/refresh',
  '/api/auth/cloudfront/refresh',
  '/api/auth/2fa/verify',
  '/api/auth/2fa/verify-temp',
]);

function isReadOnlyArchiveEnabled(env = process.env) {
  const raw = String(env?.PICO_WORKBENCH_READONLY ?? '').trim().toLowerCase();
  return raw === '1' || raw === 'true';
}

function resolveNewWorkbenchUrl(env = process.env) {
  const raw = String(env?.PICO_WORKBENCH_NEW_URL ?? '').trim();
  if (!raw || !URL.canParse(raw)) {
    return DEFAULT_NEW_URL;
  }
  const parsed = new URL(raw);
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    return DEFAULT_NEW_URL;
  }
  if (parsed.pathname === '/' && !parsed.search && !parsed.hash && !raw.endsWith('/')) {
    return parsed.origin;
  }
  return parsed.href;
}

function resolveArchiveUntil(env = process.env) {
  const raw = String(env?.PICO_WORKBENCH_ARCHIVE_UNTIL ?? '').trim();
  return raw || DEFAULT_ARCHIVE_UNTIL;
}

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function normalizeApiPath(rawPath) {
  const pathname = String(rawPath || '').split('?')[0].split('#')[0];
  if (!pathname) {
    return '/';
  }
  const collapsed = pathname.replace(/\/{2,}/g, '/');
  const withLeadingSlash = collapsed.startsWith('/') ? collapsed : `/${collapsed}`;
  let normalized = path.posix.normalize(withLeadingSlash).toLowerCase();
  if (normalized.length > 1 && normalized.endsWith('/')) {
    normalized = normalized.slice(0, -1);
  }
  return normalized;
}

function isAllowedWrite(method, normalizedPath) {
  if (method !== 'POST') {
    return false;
  }
  if (ALLOWED_POST_PATHS.has(normalizedPath)) {
    return true;
  }
  return normalizedPath === '/api/rum' || normalizedPath.startsWith('/api/rum/');
}

function buildArchiveBanner(env = process.env) {
  const until = resolveArchiveUntil(env);
  const newUrl = resolveNewWorkbenchUrl(env);
  const safeUntil = escapeHtml(until);
  const safeUrl = escapeHtml(newUrl);
  return {
    bannerId: `pico-readonly-archive-${until}`,
    message: `旧版 AI 工作台已转为只读存档（保留至 ${safeUntil}），仅可查看和下载历史记录。新工作请前往 <a href="${safeUrl}" target="_blank" rel="noopener noreferrer">新版 AI 工作台</a>`,
    isPublic: true,
    persistable: true,
  };
}

function buildReadOnlyPayload(env = process.env) {
  const until = resolveArchiveUntil(env);
  const newUrl = resolveNewWorkbenchUrl(env);
  const message = `旧版 AI 工作台已转为只读存档（保留至 ${until}），不能新建或修改内容，请前往新版 AI 工作台继续工作`;
  return {
    code: 'workbench_readonly',
    message,
    error: message,
    detail: message,
    new_url: newUrl,
  };
}

function picoReadOnlyArchive(req, res, next) {
  if (!isReadOnlyArchiveEnabled()) {
    return next();
  }

  const method = String(req.method || '').toUpperCase();
  const normalizedPath = normalizeApiPath(req.originalUrl || req.url || req.path);

  if ((method === 'GET' || method === 'HEAD') && normalizedPath === '/api/banner') {
    return res.status(200).json(buildArchiveBanner());
  }

  if (READ_METHODS.has(method)) {
    return next();
  }

  if (normalizedPath !== '/api' && !normalizedPath.startsWith('/api/')) {
    return next();
  }

  if (isAllowedWrite(method, normalizedPath)) {
    return next();
  }

  return res.status(403).json(buildReadOnlyPayload());
}

picoReadOnlyArchive.picoReadOnlyArchive = picoReadOnlyArchive;
picoReadOnlyArchive.isReadOnlyArchiveEnabled = isReadOnlyArchiveEnabled;
picoReadOnlyArchive.resolveNewWorkbenchUrl = resolveNewWorkbenchUrl;
picoReadOnlyArchive.resolveArchiveUntil = resolveArchiveUntil;
picoReadOnlyArchive.normalizeApiPath = normalizeApiPath;
picoReadOnlyArchive.buildArchiveBanner = buildArchiveBanner;
picoReadOnlyArchive.buildReadOnlyPayload = buildReadOnlyPayload;

module.exports = picoReadOnlyArchive;
