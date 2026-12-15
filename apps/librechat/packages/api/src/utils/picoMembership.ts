import type { IUser } from '@librechat/data-schemas';

const PICO_MEMBER_RE = /^[A-Za-z0-9_-]{1,128}$/;

export type PicoMembershipFields = {
  eduId?: string;
  eduSchoolId?: string;
};

type PicoMembershipUser =
  | Partial<IUser>
  | { id?: string; _id?: { toString?: () => string } | string };

/** Chat completions and /api/pico must share one tenant key. */
export function picoMembershipFromUser(user?: PicoMembershipUser): string {
  const record = user as
    | {
        eduId?: unknown;
        eduSchoolId?: unknown;
        id?: unknown;
        _id?: { toString?: () => string } | string;
      }
    | undefined;
  const eduId = String(record?.eduId || '').trim();
  const schoolId = String(record?.eduSchoolId || '').trim();
  if (PICO_MEMBER_RE.test(eduId) && PICO_MEMBER_RE.test(schoolId)) {
    return `${schoolId}:${eduId}`;
  }
  if (PICO_MEMBER_RE.test(eduId)) {
    return eduId;
  }
  const rawId =
    (typeof record?.id === 'string' && record.id) ||
    (typeof record?._id === 'string' ? record._id : record?._id?.toString?.()) ||
    '';
  return String(rawId).replace(/[^A-Za-z0-9_-]/g, '').slice(0, 128) || 'anonymous';
}

/**
 * Keeps eduId/eduSchoolId so chat `{{PICO_MEMBERSHIP_ID}}` matches /api/pico
 * (same school_id+membership_id). These are tenant keys, not secrets.
 */
export function picoMembershipFields(user: {
  eduId?: unknown;
  eduSchoolId?: unknown;
}): PicoMembershipFields {
  const eduId = String(user.eduId || '').trim();
  const eduSchoolId = String(user.eduSchoolId || '').trim();
  const fields: PicoMembershipFields = {};
  if (PICO_MEMBER_RE.test(eduId)) {
    fields.eduId = eduId;
  }
  if (PICO_MEMBER_RE.test(eduSchoolId)) {
    fields.eduSchoolId = eduSchoolId;
  }
  return fields;
}

/** Resolves the Pico tenant key placeholder used in chat/MCP headers. */
export function replacePicoMembershipPlaceholder(
  value: string,
  user?: PicoMembershipUser,
): string {
  if (!user || !value.includes('{{PICO_MEMBERSHIP_ID}}')) {
    return value;
  }
  return value.replace(/\{\{PICO_MEMBERSHIP_ID\}\}/g, picoMembershipFromUser(user));
}
