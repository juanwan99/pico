import {
  picoSubmitTooLongMessage,
  preparePicoSubmitText,
  projectContextPrefix,
} from '../picoSubmitPrompt';

describe('picoSubmitPrompt', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState({}, '', '/c/new');
  });

  it('adds auditable project bindings to a project-scoped submission', () => {
    localStorage.setItem('pico:projectInstruction:project-1', '先给结论，再列风险');
    localStorage.setItem(
      'pico:projectBindings:project-1',
      JSON.stringify({
        expert: '研究分析',
        skill: '会议纪要',
        connector: 'MCP 通用',
      }),
    );

    const submittedText = preparePicoSubmitText({
      text: '分析这份材料',
      conversation: {
        conversationId: 'new',
        chatProjectId: 'project-1',
      },
    });
    expect(submittedText).toContain('【项目上下文（可审计）】');
    expect(submittedText).toContain('项目指令：先给结论，再列风险');
    expect(submittedText).toContain('绑定专家：研究分析');
    expect(submittedText).toContain('绑定技能：会议纪要');
    expect(submittedText).toContain('绑定连接器：MCP 通用');
    expect(submittedText).toContain('不得视为已连接、已授权或可调用工具');
    expect(submittedText).toContain('仅可使用本会话中已真实配置并授权的工具');
    expect(submittedText).toMatch(/分析这份材料$/);
  });

  it('does not read connector drafts or expose secret-like binding values', () => {
    localStorage.setItem(
      'pico:projectBindings:project-1',
      JSON.stringify({
        expert: '研究分析',
        connector: 'api_key=do-not-submit',
      }),
    );
    localStorage.setItem(
      'pico:connectorDraft:c1:default',
      JSON.stringify({ endpoint: 'https://private.example', token: 'draft-secret' }),
    );

    const submittedText = preparePicoSubmitText({
      text: 'hello',
      conversation: {
        conversationId: 'new',
        chatProjectId: 'project-1',
      },
    });
    expect(submittedText).toContain('绑定专家：研究分析');
    expect(submittedText).not.toContain('do-not-submit');
    expect(submittedText).not.toContain('private.example');
    expect(submittedText).not.toContain('draft-secret');
  });

  it.each([
    ['null', 'null'],
    ['not JSON', '{bad'],
  ])('keeps the project instruction when the stored binding is %s', (_label, raw) => {
    localStorage.setItem('pico:projectInstruction:project-1', '一律用人教版');
    localStorage.setItem('pico:projectBindings:project-1', raw);

    const submittedText = preparePicoSubmitText({
      text: '出一份练习',
      conversation: { conversationId: 'new', chatProjectId: 'project-1' },
    });
    expect(submittedText).toContain('项目指令：一律用人教版');
    expect(submittedText).not.toContain('绑定专家');
  });

  it('reports a storage read failure instead of sending without the project context', () => {
    const getItem = jest.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('storage denied');
    });
    try {
      expect(() =>
        projectContextPrefix({ conversationId: 'c-1', chatProjectId: 'project-1' }),
      ).toThrow('storage denied');
    } finally {
      getItem.mockRestore();
    }
  });

  it('ignores a stale active project for a non-project conversation', () => {
    sessionStorage.setItem('pico:activeProjectId', 'stale-project');
    localStorage.setItem('pico:projectInstruction:stale-project', '不应注入');
    localStorage.setItem(
      'pico:projectBindings:stale-project',
      JSON.stringify({ expert: '不应出现' }),
    );

    const submittedText = preparePicoSubmitText({
      text: '普通会话',
      conversation: {
        conversationId: 'new',
        chatProjectId: null,
      },
    });
    expect(submittedText).not.toContain('项目上下文');
    expect(submittedText).not.toContain('不应注入');
    expect(submittedText).not.toContain('不应出现');
    expect(submittedText).toMatch(/普通会话$/);
  });

  it('does not stamp LibreChat user id as Pico-User (header is school:edu)', () => {
    const submittedText = preparePicoSubmitText({
      text: '普通会话',
      user: { id: 'user-1' },
    });
    expect(submittedText).not.toContain('【Pico-User:user-1】');
  });

  it('stamps school:edu Pico-User when edu tenant keys are on the user', () => {
    const submittedText = preparePicoSubmitText({
      text: '普通会话',
      user: {
        id: 'user-1',
        eduId: 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee',
        eduSchoolId: '627bcf3a-a9a8-4047-afcc-3d4878e2a7af',
      },
    });
    expect(submittedText).toContain(
      '【Pico-User:627bcf3a-a9a8-4047-afcc-3d4878e2a7af:aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee】',
    );
  });

  it('uses matching URL and active-project context for a newly opened project task', () => {
    sessionStorage.setItem('pico:activeProjectId', 'project-1');
    window.history.replaceState({}, '', '/c/new?projectId=project-1');
    localStorage.setItem(
      'pico:projectBindings:project-1',
      JSON.stringify({ skill: '周报生成' }),
    );

    const submittedText = preparePicoSubmitText({
      text: '开始任务',
      conversation: {
        conversationId: 'new',
        chatProjectId: null,
      },
    });
    expect(submittedText).toContain('绑定技能：周报生成');
  });

  it('rejects input over 100000 chars with the same alert copy', () => {
    const tooLong = '字'.repeat(100001);
    expect(picoSubmitTooLongMessage(tooLong)).toBe(
      '输入过长（100001 字，上限 100000 字）。请缩短问题后重试；系统不会静默截断后继续执行。',
    );
    expect(picoSubmitTooLongMessage('字'.repeat(100000))).toBeNull();
    expect(picoSubmitTooLongMessage(`【${'x'.repeat(100001)}】ok`)).toBeNull();
  });
});
