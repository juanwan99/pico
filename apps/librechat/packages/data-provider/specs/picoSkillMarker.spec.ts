import { picoSkillMarker } from '../src/picoSkillMarker';

describe('picoSkillMarker', () => {
  test('maps known manual skill aliases and normalizes case/underscores', () => {
    expect(picoSkillMarker(['skill.chat'])).toBe('【Pico-Skill:skill-chat】\n');
    expect(picoSkillMarker(['SKILL.READ'])).toBe('【Pico-Skill:skill-read】\n');
    expect(picoSkillMarker(['skill.write_s7'])).toBe('【Pico-Skill:skill-write-s7】\n');
    expect(picoSkillMarker([' skill-write-s7 '])).toBe('【Pico-Skill:skill-write-s7】\n');
  });

  test('uses the first non-empty skill and ignores unknown skills', () => {
    expect(picoSkillMarker(['', '  ', 'skill.read'])).toBe('【Pico-Skill:skill-read】\n');
    expect(picoSkillMarker(['unknown-skill'])).toBe('');
    expect(picoSkillMarker([])).toBe('');
    expect(picoSkillMarker(undefined)).toBe('');
  });
});
