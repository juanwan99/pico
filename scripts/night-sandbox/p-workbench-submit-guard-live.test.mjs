import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { ROOT } from './lib.mjs';
import {
  errorCases, expert, fakeTitle, filtered, humanized, isolated, leaked, pinnedCopy, skill, teacherTitle,
} from './p-workbench-submit-guard-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-submit-guard-live.mjs', import.meta.url));
const close = '仅可使用本会话中已真实配置并授权的工具；不得根据以上名称臆造工具调用或访问能力。';
const context = (...lines) => ['【项目上下文（可审计）】', ...lines, close, '只回复一个字：好'].join('\n');
const skillLine = `绑定技能：${skill}（仅作为任务方法提示，不代表已执行）`;
const pins = pinnedCopy();
const raw = 'network error';
const copy = pins.get(raw);

test('arguments: help runs offline; a non-drill teacher stops before any browser', () => {
  for (const [args, status, out] of [
    [['--help'], 0, /--base-url.*--edu-login.*--edu-school.*--out/],
    [['--base-url', 'https://workbench.example', '--edu-login', 'teacher', '--edu-school', 'other'], 1, /演练校/],
  ]) {
    const run = spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env: { EDU_ACCEPT_PASSWORD: '演练假值' } });
    assert.equal(run.status, status);
    assert.match(run.stdout + run.stderr, out);
    assert.doesNotMatch(run.stdout + run.stderr, /演练假值/);
  }
});

test('sample block uses the header, skill line and closing line of picoSubmitPrompt.ts', () => {
  const source = readFileSync(ROOT + '/apps/librechat/client/src/utils/picoSubmitPrompt.ts', 'utf8');
  for (const text of ["'【项目上下文（可审计）】'", close, '`绑定技能：${skill}（仅作为任务方法提示，不代表已执行）`']) {
    assert.ok(source.includes(text));
  }
});

test('each field maps to a different copy pinned by the picoChatError spec', () => {
  const copies = errorCases.map(([, value]) => pins.get(value));
  assert.equal(new Set(copies.filter(Boolean)).size, errorCases.length);
  assert.ok(!pinnedCopy("({ message: 'terminated' }, '')).toBe('x')").has(raw));
});

for (const [name, judge, pass, fail] of [
  ['secret binding is dropped', filtered, [context(skillLine)], [context(`绑定专家：${expert}`, skillLine)]],
  ['skill sits inside the project context', filtered, [context(skillLine)], [`${context()}\n${skillLine}`]],
  ['stale project adds no context block', isolated, ['只回复一个字：好'], [context('项目指令：先给结论')]],
  ['stale project binding does not leak', isolated, ['只回复一个字：好'], [`${skillLine}\n只回复一个字：好`]],
  ['bubble matches the pinned copy verbatim', humanized, [copy, copy, raw, copy], [copy + '。', copy, raw, copy]],
  ['page shows no raw JSON', humanized, [copy, copy, raw, copy], [copy, `${copy}\n{"info":"${raw}"}`, raw, copy]],
  ['the title is the teacher\'s words', teacherTitle, ['只回复一个字：好', '只回复一个字：好'],
    [`绑定技能：${skill}（仅作为任务方法提示，不代表已执行） 只回复一个字：好`, '只回复一个字：好']],
  ['a faked chat keeps its title save local', fakeTitle,
    [{ arg: { conversationId: 'f' } }, new Set(['f'])], [{ arg: { conversationId: 'c' } }, new Set(['f'])]],
  ['a faked chat the server knows goes on the cleanup list', leaked, [200], [404]],
]) {
  test(name, () => {
    assert.ok(judge(...pass));
    assert.ok(!judge(...fail));
  });
}

test('a lookup that is neither found nor missing fails the sweep', () => {
  assert.throws(() => leaked(401));
});
