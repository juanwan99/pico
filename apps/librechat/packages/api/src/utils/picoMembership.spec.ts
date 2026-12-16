import type { IUser } from '@librechat/data-schemas';
import { resolveHeaders, createSafeUser } from './env';
import { picoMembershipFromUser } from './picoMembership';

describe('Pico membership identity', () => {
  it('resolves PICO_MEMBERSHIP_ID to school:edu for SSO users', () => {
    const user = {
      id: 'mongo-user',
      eduId: 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee',
      eduSchoolId: '627bcf3a-a9a8-4047-afcc-3d4878e2a7af',
    };
    const result = resolveHeaders({
      headers: { 'X-Pico-Membership-Id': '{{PICO_MEMBERSHIP_ID}}' },
      user,
    });
    expect(result['X-Pico-Membership-Id']).toBe(
      '627bcf3a-a9a8-4047-afcc-3d4878e2a7af:aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee',
    );
  });

  it('resolves PICO_MEMBERSHIP_ID to LibreChat id when edu SSO is absent', () => {
    const result = resolveHeaders({
      headers: { 'X-Pico-Membership-Id': '{{PICO_MEMBERSHIP_ID}}' },
      user: { id: 'lc-user-1' },
    });
    expect(result['X-Pico-Membership-Id']).toBe('lc-user-1');
  });

  it('createSafeUser keeps edu tenant keys so chat header matches /api/pico', () => {
    const safe = createSafeUser({
      id: 'mongo-user',
      email: 'teacher@example.com',
      eduId: 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee',
      eduSchoolId: '627bcf3a-a9a8-4047-afcc-3d4878e2a7af',
    } as IUser);
    expect(safe.eduId).toBe('aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee');
    expect(safe.eduSchoolId).toBe('627bcf3a-a9a8-4047-afcc-3d4878e2a7af');
    const result = resolveHeaders({
      headers: { 'X-Pico-Membership-Id': '{{PICO_MEMBERSHIP_ID}}' },
      user: safe,
    });
    expect(result['X-Pico-Membership-Id']).toBe(
      '627bcf3a-a9a8-4047-afcc-3d4878e2a7af:aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee',
    );
  });

  it('does not crash or borrow another identity when edu ids are absent', () => {
    expect(picoMembershipFromUser({ id: 'lc-user-1' })).toBe('lc-user-1');
    expect(picoMembershipFromUser(undefined)).toBe('anonymous');
    expect(picoMembershipFromUser({ id: 'lc-user-1', eduSchoolId: 'school-1' })).toBe(
      'lc-user-1',
    );
  });

  it('ignores malformed edu ids and does not write empty tenant keys into safe user', () => {
    expect(picoMembershipFromUser({ id: 'lc-user-1', eduId: 'bad id!' })).toBe('lc-user-1');
    expect(
      picoMembershipFromUser({ id: 'lc-user-1', eduId: 'teacher-1', eduSchoolId: 'bad:school' }),
    ).toBe('teacher-1');
    const safe = createSafeUser({
      id: 'lc-user-1',
      email: 'teacher@example.com',
      eduId: 'bad id!',
      eduSchoolId: '',
    } as IUser);
    expect(safe).not.toHaveProperty('eduId');
    expect(safe).not.toHaveProperty('eduSchoolId');
  });
});
