import assert from 'node:assert/strict';
import test from 'node:test';
import { checkBar, checkContinuation, checkFiles } from './p-workbench-continue-local.mjs';

const pause = '先停在这里 · 到了单次时长上限 · 2 个可下载文件';
const actions = ['继续生成', '重新运行'];
test('暂停、运行、完成、主动停止各用自己的任务条', () => {
  checkBar('paused', pause, actions);
  checkBar('running', '云端运行中（关闭页面不中断）', ['停止任务']);
  checkBar('done', '已完成 3s · 2 个可下载文件', ['再跑一次']);
  checkBar('stopped', '已停止', []);
});
test('漏按钮、主次倒置、原因错误或误报成功都要失败', () => {
  for (const buttons of [['重新运行'], ['继续生成'], [...actions].reverse()]) {
    assert.throws(() => checkBar('paused', pause, buttons));
  }
  for (const label of ['已完成', '先停在这里 · 到了单次花费上限']) {
    assert.throws(() => checkBar('paused', label, actions));
  }
});
test('运行中、正常完成和已停止都不能继续生成', () => {
  assert.throws(() => checkBar('running', '云端运行中', ['停止任务', '继续生成']));
  assert.throws(() => checkBar('done', '已完成', ['再跑一次', '继续生成']));
  assert.throws(() => checkBar('stopped', '已停止', ['继续生成']));
});

const first = { id: 'a', conversation_id: 'chat', prompt: '整理材料', status: 'succeeded' };
const next = { id: 'b', conversation_id: 'chat', prompt: '继续', status: 'running' };
const done = { ...next, status: 'succeeded' };
test('同一会话新运行必须以「继续」起跑并由同一轮完成', () => {
  const history = [{ role: 'user', content: first.prompt }];
  checkContinuation(first, next, done, history);
  assert.throws(() => checkContinuation(first, next, done, []));
  for (const change of [{ id: 'a' }, { conversation_id: 'other' }, { prompt: first.prompt },
    { status: 'queued' }]) {
    assert.throws(() => checkContinuation(first, { ...next, ...change }, { ...done, ...change }, history));
  }
  assert.throws(() => checkContinuation(first, next, { ...done, id: 'c' }, history));
  assert.throws(() => checkContinuation(first, next, { ...done, status: 'failed' }, history));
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
