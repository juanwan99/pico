import { Constants } from 'librechat-data-provider';
import { getConvoTitle } from '~/hooks/SSE/useEventHandlers';
import {
  isUnnamedConvoTitle,
  persistFirstMessageTitle,
  titleFromFirstMessage,
} from '../picoConvoTitle';
import { preparePicoSubmitText, projectContextPrefix } from '../picoSubmitPrompt';

describe('picoConvoTitle', () => {
  it('treats New Chat / 新对话 / empty as unnamed', () => {
    expect(isUnnamedConvoTitle('New Chat')).toBe(true);
    expect(isUnnamedConvoTitle('新对话')).toBe(true);
    expect(isUnnamedConvoTitle('')).toBe(true);
    expect(isUnnamedConvoTitle(null)).toBe(true);
    expect(isUnnamedConvoTitle('期末复习计划')).toBe(false);
  });

  it('names from the first user turn and strips Pico 【】 prefixes', () => {
    expect(titleFromFirstMessage('帮我写一份三年级数学复习计划')).toBe(
      '帮我写一份三年级数学复习计划',
    );
    expect(
      titleFromFirstMessage(
        '【Pico-User:school:teacher】\n【权限：默认沙箱】\n帮我写一份三年级数学复习计划',
      ),
    ).toBe('帮我写一份三年级数学复习计划');
    const long = '请根据本学期课表整理一份超长的期末复习安排并且把每一科都写清楚';
    const named = titleFromFirstMessage(long, 12);
    expect(named.endsWith('…')).toBe(true);
    expect(named.length).toBeLessThanOrEqual(13);
  });

  describe('project context block (#1776)', () => {
    const conversation = { conversationId: 'new', chatProjectId: 'p1' };
    const project = (bindings: Record<string, string>, instruction?: string) => {
      localStorage.clear();
      sessionStorage.clear();
      if (instruction) {
        localStorage.setItem('pico:projectInstruction:p1', instruction);
      }
      localStorage.setItem('pico:projectBindings:p1', JSON.stringify(bindings));
    };

    it.each([
      ['a multi-line instruction', {}, '先给结论\n再列风险'],
      ['an expert', { expert: '研究分析' }, undefined],
      ['a skill and a connector', { skill: '会议纪要', connector: 'MCP 通用' }, undefined],
      ['every binding', { expert: '研究分析', skill: '会议纪要', connector: 'MCP 通用' }, '先给结论'],
    ])('names from the teacher words after %s', (_, bindings, instruction) => {
      project(bindings, instruction);
      const sent = preparePicoSubmitText({ text: '分析这份材料', conversation });
      expect(sent).toContain('【项目上下文（可审计）】');
      expect(titleFromFirstMessage(sent)).toBe('分析这份材料');
      expect(titleFromFirstMessage(`【Pico-User:school:teacher】\n${sent}`)).toBe('分析这份材料');
    });

    it('keeps the teacher words that look like a binding line', () => {
      project({ skill: '会议纪要' });
      const sent = preparePicoSubmitText({ text: '绑定技能：会议纪要怎么写', conversation });
      expect(titleFromFirstMessage(sent)).toBe('绑定技能：会议纪要怎么写');
      expect(titleFromFirstMessage('绑定技能：会议纪要怎么写')).toBe('绑定技能：会议纪要怎么写');
    });

    it('stays unnamed when only the block is there', () => {
      project({ expert: '研究分析', skill: '会议纪要' }, '先给结论');
      const block = projectContextPrefix(conversation);
      expect(block).toContain('绑定专家：研究分析');
      expect(titleFromFirstMessage(block)).toBe('');
    });
  });

  it('persists only unnamed real conversations', async () => {
    const updateTitle = jest.fn().mockResolvedValue({});
    expect(
      persistFirstMessageTitle({
        conversationId: 'c1',
        currentTitle: 'New Chat',
        firstMessage: '写课时计划',
        updateTitle,
      }),
    ).toBe('写课时计划');
    await Promise.resolve();
    expect(updateTitle).toHaveBeenCalledWith('c1', '写课时计划');

    updateTitle.mockClear();
    expect(
      persistFirstMessageTitle({
        conversationId: 'c1',
        currentTitle: '已改过的名字',
        firstMessage: '写课时计划',
        updateTitle,
      }),
    ).toBeNull();
    expect(updateTitle).not.toHaveBeenCalled();

    expect(
      persistFirstMessageTitle({
        conversationId: 'new',
        currentTitle: 'New Chat',
        firstMessage: '写课时计划',
        updateTitle,
      }),
    ).toBeNull();
  });
});

describe('getConvoTitle', () => {
  it('names an unnamed first turn from the user message', () => {
    expect(
      getConvoTitle({
        parentId: String(Constants.NO_PARENT),
        queryClient: { getQueryData: jest.fn() } as never,
        currentTitle: 'New Chat',
        conversationId: 'c1',
        firstMessage: '【权限：默认沙箱】\n写课时计划',
      }),
    ).toBe('写课时计划');
  });

  it('keeps a title the teacher already set', () => {
    expect(
      getConvoTitle({
        parentId: String(Constants.NO_PARENT),
        queryClient: { getQueryData: jest.fn() } as never,
        currentTitle: '期末复习',
        conversationId: 'c1',
        firstMessage: '别的话',
      }),
    ).toBe('期末复习');
  });
});
