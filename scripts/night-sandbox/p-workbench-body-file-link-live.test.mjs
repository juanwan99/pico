import assert from 'node:assert/strict';
import test from 'node:test';
import { conversationFiles } from '../../apps/librechat/client/src/utils/picoLatestArtifacts.ts';
import { checkButtons } from './p-workbench-body-file-link-live.mjs';

const button = text => ({ text, button: true });
const plain = text => ({ text, button: false });
const files = conversationFiles([], [
  { id: 'new', user_label: '单元教案.docx', title: '内部名' },
  { id: 'old', title: '单元教案.docx' },
  { id: 'practice', title: '课堂练习.docx' },
  { id: 'plan', title: '计划.md', kind: 'plan' },
  { id: 'summary', title: '回复摘要', kind: 'doc' },
]).byFilename;

test('match the last segment only, with spaces, punctuation and both path separators', () => {
  assert.deepEqual(checkButtons([
    button(' 单元教案.DOCX '),
    button('outputs/Unit 1/单元教案.docx'),
    button('outputs\\一、二年级\\课堂练习.Docx'),
    plain('旧版教案.docx'), plain('print()'),
  ], files), ['单元教案.docx', '单元教案.docx', '课堂练习.docx']);
});

test('check every button against this conversation, including extra names and code', () => {
  for (const text of ['旧版教案.docx', 'print()', '单元教案.docx.bak', '目录/', '计划.md', '回复摘要']) {
    assert.throws(() => checkButtons([
      button('单元教案.docx'), button('课堂练习.docx'), button(text),
    ], files), assert.AssertionError);
  }
});

test('the same text stays plain in an empty conversation, even after checking A', () => {
  const empty = conversationFiles([]).byFilename;
  const text = '单元教案.docx';
  assert.deepEqual(checkButtons([button(text)], files), [text]);
  assert.deepEqual(checkButtons([plain(text), plain('print()')], empty), []);
  assert.throws(() => checkButtons([button(text)], empty), assert.AssertionError);
});
