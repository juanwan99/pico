import assert from 'node:assert/strict';
import test from 'node:test';
import { checkBar, checkContinuation, checkFiles, localApiEnv } from './p-workbench-continue-local.mjs';

test('临时栈覆盖已有执行器、旧运行时和模型提供方', () => {
  const env = localApiEnv({
    PICO_RUNNER_URL: 'http://127.0.0.1:18791', PICO_HOSTED_LOOP: '1', PICO_MODEL_PROVIDER: 'kimi',
  }, 12345);
  assert.equal(env.PICO_RUNNER_URL, '');
  assert.equal(env.PICO_HOSTED_LOOP, '0');
  assert.equal(env.PICO_MODEL_PROVIDER, 'deepseek');
  assert.equal(env.DEEPSEEK_BASE_URL, 'http://127.0.0.1:12345/openai/v1');
  assert.equal(env.PICO_EDU_BASE_URL, 'http://127.0.0.1:12345');
});

const pause = '先停在这里 · 到了单次时长上限 · 2 个可下载文件';
const actions = ['继续生成', '重新运行'];
test('普通生成时只能停止任务，不能同时继续生成', () => {
  const text = '等待回复 云端继续中';
  checkBar('starting', text, ['停止任务']);
  assert.throws(() => checkBar('starting', text, ['停止任务', '继续生成']));
});
for (const button of actions) {
  test(`暂停时「${button}」可见但禁用也要失败`, () => {
    assert.throws(() => checkBar('paused', pause, actions, [button]));
  });
}
test('暂停、运行、完成、主动停止各用自己的任务条', () => {
  checkBar('paused', pause, actions, []);
  checkBar('running', '已用 12 秒 · 已做 1 步', ['停止任务']);
  checkBar('done', '已完成 3s · 2 个可下载文件', ['再跑一次']);
  checkBar('stopped', '已停止', []);
});
test('漏按钮、主次倒置、原因错误或误报成功都要失败', () => {
  for (const buttons of [['重新运行'], ['继续生成'], [...actions].reverse()]) {
    assert.throws(() => checkBar('paused', pause, buttons, []));
  }
  for (const label of ['已完成', '先停在这里 · 到了单次花费上限']) {
    assert.throws(() => checkBar('paused', label, actions, []));
  }
});
test('运行中、正常完成和已停止都不能继续生成', () => {
  assert.throws(() => checkBar('running', '已用 12 秒', ['停止任务', '继续生成']));
  assert.throws(() => checkBar('done', '已完成', ['再跑一次', '继续生成']));
  assert.throws(() => checkBar('stopped', '已停止', ['继续生成']));
});

const first = { id: 'a', conversation_id: 'chat', prompt: '整理材料', status: 'succeeded' };
const next = { id: 'b', conversation_id: 'chat', prompt: '继续', status: 'running' };
const done = { ...next, status: 'succeeded' };
const question = { role: 'user', content: first.prompt };
const write = {
  role: 'assistant', tool_calls: [{ id: 'write', function: { name: 'workspace_write_file' } }],
};
const saved = { run_id: first.id, artifact_id: 'file-1' };
const result = { role: 'tool', tool_call_id: 'write', content: JSON.stringify(saved) };

test('续跑必须带回首轮写文件的成功结果及对应成品', () => {
  const verify = history => checkContinuation(first, next, done, history, saved.artifact_id);
  verify([question, write, result]);
  assert.throws(() => verify([]));
  assert.throws(() => verify([question]));
  assert.throws(() => verify([question, write]));
  assert.throws(() => verify([question, write, { ...result, tool_call_id: 'read' }]));
  for (const change of [{ error: '写入失败' }, { artifact_id: 'file-2' }, { run_id: 'other' }]) {
    assert.throws(() => verify([question, write, {
      ...result, content: JSON.stringify({ ...saved, ...change }),
    }]));
  }
});

test('同一会话新运行必须以「继续」起跑并由同一轮完成', () => {
  const history = [question, write, result];
  const verify = (active, final) => checkContinuation(first, active, final, history, saved.artifact_id);
  verify(next, done);
  assert.throws(() => checkContinuation(first, next, done, [write, result], saved.artifact_id));
  for (const change of [{ id: 'a' }, { conversation_id: 'other' }, { prompt: first.prompt },
    { status: 'queued' }]) {
    assert.throws(() => verify({ ...next, ...change }, { ...done, ...change }));
  }
  assert.throws(() => verify(next, { ...done, id: 'c' }));
  assert.throws(() => verify(next, { ...done, status: 'failed' }));
});

const files = [
  { id: '1', title: '计划.txt', content_sha256: 'one' },
  { id: '2', title: '附件.html', content_sha256: 'two' },
];
test('全量比对旧文件，允许新增不同名文件', () => {
  checkFiles(files, [...files].reverse().concat({ id: '3', title: '说明.txt' }));
});
test('空成品、减少、同名重做、覆盖原件都要失败', () => {
  assert.throws(() => checkFiles([], []));
  assert.throws(() => checkFiles(files, files.slice(0, 1)));
  const version = { ...files[1], id: '3', title: '附件.HTML' };
  assert.throws(() => checkFiles(files, [...files, version]));
  assert.throws(() => checkFiles(files, [files[0], version]));
  assert.throws(() => checkFiles(files, [files[0], { ...files[1], content_sha256: 'new' }]));
});
