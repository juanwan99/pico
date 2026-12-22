const mockModels = {
  getConvo: jest.fn(),
  getMessages: jest.fn(),
  saveConvo: jest.fn(),
  updateMessage: jest.fn(),
};
const mockLogger = { error: jest.fn(), warn: jest.fn(), debug: jest.fn(), info: jest.fn() };
jest.mock('~/models', () => mockModels);
jest.mock('@librechat/data-schemas', () => ({ logger: mockLogger }));

const { maskPicoChat } = require('./picoChatMask');

const PASSWORD = 'k7"Pw9';
const req = {
  user: { id: 'u1', eduId: 'teacher-1', eduSchoolId: 'school-1' },
  body: { conversationId: 'conv-1' },
};
const messages = [
  { messageId: 'm1', text: `密码 ${PASSWORD}` },
  { messageId: 'm2', text: '', content: [{ type: 'text', text: '登录好了' }] },
];
const json = (body) => ({ ok: true, status: 200, json: async () => body });

describe('pico chat mask (edu-core#11313)', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    mockModels.getConvo.mockResolvedValue({ title: `密码 ${PASSWORD}` });
    mockModels.getMessages.mockResolvedValue(messages);
  });

  it('hands over the chat of a turn that typed one and writes back what changed', async () => {
    const fetchImpl = jest
      .fn()
      .mockResolvedValueOnce(json({ title: '', messages: [] }))
      .mockResolvedValueOnce(
        json({ title: '密码 ***', messages: [{ messageId: 'm1', text: '密码 ***' }] }),
      );
    await maskPicoChat(req, fetchImpl);

    const [url, init] = fetchImpl.mock.calls[1];
    expect(url).toBe('http://127.0.0.1:18765/v1/chat/mask');
    expect(init.headers['X-Pico-Membership-Id']).toBe('school-1:teacher-1');
    expect(init.headers['X-Conversation-Id']).toBe('conv-1');
    expect(JSON.parse(init.body)).toEqual({ title: `密码 ${PASSWORD}`, messages });
    expect(mockModels.getMessages.mock.calls[0][0]).toEqual({
      conversationId: 'conv-1',
      user: 'u1',
    });
    expect(mockModels.updateMessage.mock.calls.map((c) => c.slice(0, 2))).toEqual([
      ['u1', { messageId: 'm1', text: '密码 ***' }],
    ]);
    expect(mockModels.saveConvo.mock.calls[0].slice(0, 2)).toEqual([
      { userId: 'u1' },
      { conversationId: 'conv-1', title: '密码 ***' },
    ]);
  });

  it('sends nothing of a chat in which nothing was typed', async () => {
    const fetchImpl = jest.fn().mockResolvedValue({ ok: true, status: 204 });
    await maskPicoChat(req, fetchImpl);
    expect(fetchImpl.mock.calls.map((c) => c[1].body)).toEqual(['{}']);
    expect(mockModels.getMessages).not.toHaveBeenCalled();
  });

  it('logs a failure without the words and lets the turn end', async () => {
    const fetchImpl = jest
      .fn()
      .mockResolvedValueOnce(json({ title: '', messages: [] }))
      .mockResolvedValueOnce({ ok: false, status: 500 });
    await maskPicoChat(req, fetchImpl);
    expect(mockLogger.error.mock.calls).toEqual([['[picoChatMask] conv-1 not masked: HTTP 500']]);
    expect(mockModels.updateMessage).not.toHaveBeenCalled();
  });
});
