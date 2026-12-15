export function picoSkillMarker(manualSkills?: string[]): string {
  const first = manualSkills?.find((skill) => typeof skill === 'string' && skill.trim());
  if (!first) {
    return '';
  }
  const normalized = first.trim().toLowerCase().replace(/_/g, '-');
  const aliases: Record<string, string> = {
    'skill.chat': 'skill-chat',
    'skill-chat': 'skill-chat',
    'skill.read': 'skill-read',
    'skill-read': 'skill-read',
    'skill.write-s7': 'skill-write-s7',
    'skill.write_s7': 'skill-write-s7',
    'skill-write-s7': 'skill-write-s7',
  };
  const id = aliases[first.trim().toLowerCase()] ?? aliases[normalized];
  return id ? `【Pico-Skill:${id}】\n` : '';
}
