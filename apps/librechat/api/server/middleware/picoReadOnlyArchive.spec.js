const fs = require('fs');
const path = require('path');
const express = require('express');
const request = require('supertest');

const mockFindUser = jest.fn();
const mockCreateUser = jest.fn();
const mockGetUserById = jest.fn();
const mockUpdateUser = jest.fn();
const mockSetAuthTokens = jest.fn().mockResolvedValue('access-token');
const mockGetConvo = jest.fn();
const mockImportTaskConversations = jest.fn();

jest.mock('~/models', () => ({
  findUser: (...args) => mockFindUser(...args),
  createUser: (...args) => mockCreateUser(...args),
  getUserById: (...args) => mockGetUserById(...args),
  updateUser: (...args) => mockUpdateUser(...args),
  getConvo: (...args) => mockGetConvo(...args),
}));

jest.mock('~/server/services/picoTaskConversation', () => ({
  importTaskConversations: (...args) => mockImportTaskConversations(...args),
}));

jest.mock('~/server/routes/pico', () => ({
  picoBase: () => 'http://127.0.0.1:18765',
  picoHeaders: ({ user }) => ({ member: `${user.eduSchoolId}:${user.eduId}` }),
}));

jest.mock('~/server/services/AuthService', () => ({
  setAuthTokens: (...args) => mockSetAuthTokens(...args),
}));

jest.mock(
  '@librechat/data-schemas',
  () => ({
    logger: { warn: jest.fn(), error: jest.fn(), info: jest.fn(), debug: jest.fn() },
  }),
  { virtual: true },
);

const ENV_KEYS = [
  'PICO_WORKBENCH_READONLY',
  'PICO_WORKBENCH_NEW_URL',
  'PICO_WORKBENCH_ARCHIVE_UNTIL',
];

function clearArchiveEnv() {
  for (const key of ENV_KEYS) {
    delete process.env[key];
  }
}

function createTestApp() {
  const picoReadOnlyArchive = require('./picoReadOnlyArchive');
  const app = express();
  app.use(express.json());
  app.get('/health', (_req, res) => res.status(200).send('OK'));
  app.get('/livez', (_req, res) => res.status(200).send('OK'));
  app.get('/readyz', (_req, res) => res.status(200).send('OK'));
  app.use(picoReadOnlyArchive);
  app.use((req, res) => {
    res.status(200).json({ passedThrough: true, method: req.method, url: req.originalUrl });
  });
  return app;
}

describe('picoReadOnlyArchive middleware', () => {
  beforeEach(() => {
    clearArchiveEnv();
  });

  afterEach(() => {
    clearArchiveEnv();
  });

  describe('when switch is off (empty / 0 / false / other)', () => {
    it.each([undefined, '', '0', 'false', 'FALSE', 'no', 'yes', '2'])(
      'passes all requests through when PICO_WORKBENCH_READONLY=%p',
      async (val) => {
        if (val !== undefined) {
          process.env.PICO_WORKBENCH_READONLY = val;
        }
        const app = createTestApp();

        const bannerRes = await request(app).get('/api/banner');
        expect(bannerRes.status).toBe(200);
        expect(bannerRes.body).toEqual({
          passedThrough: true,
          method: 'GET',
          url: '/api/banner',
        });

        const chatRes = await request(app).post('/api/agents/chat').send({ text: 'hi' });
        expect(chatRes.status).toBe(200);
        expect(chatRes.body.passedThrough).toBe(true);

        const delRes = await request(app).delete('/api/convos');
        expect(delRes.status).toBe(200);
        expect(delRes.body.passedThrough).toBe(true);
      },
    );
  });

  describe('when switch is on (1 / true)', () => {
    it.each(['1', 'true', 'TRUE', ' true '])(
      'returns non-dismissible archive banner for GET /api/banner when PICO_WORKBENCH_READONLY=%p',
      async (val) => {
        process.env.PICO_WORKBENCH_READONLY = val;
        const app = createTestApp();

        for (const bannerUrl of ['/api/banner', '/api/banner/', '//api/banner/', '/API/Banner?x=1']) {
          const res = await request(app).get(bannerUrl);
          expect(res.status).toBe(200);
          expect(res.body).toEqual({
            bannerId: 'pico-readonly-archive-2027-01-24',
            message:
              '旧版 AI 工作台已转为只读存档（保留至 2027-01-24），仅可查看和下载历史记录。新工作请前往 <a href="https://desk.weiyuji.com" target="_blank" rel="noopener noreferrer">新版 AI 工作台</a>',
            isPublic: true,
            persistable: true,
          });
          expect(res.body.message).not.toContain('你');
        }
      },
    );

    it('uses custom valid PICO_WORKBENCH_NEW_URL and PICO_WORKBENCH_ARCHIVE_UNTIL', async () => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      process.env.PICO_WORKBENCH_NEW_URL = 'https://desk.weiyuji.com/app?from=old&tab=chat';
      process.env.PICO_WORKBENCH_ARCHIVE_UNTIL = '2027-02-15';
      const app = createTestApp();

      const bannerRes = await request(app).get('/api/banner');
      expect(bannerRes.status).toBe(200);
      expect(bannerRes.body.bannerId).toBe('pico-readonly-archive-2027-02-15');
      expect(bannerRes.body.persistable).toBe(true);
      expect(bannerRes.body.isPublic).toBe(true);
      expect(bannerRes.body.message).toContain('保留至 2027-02-15');
      expect(bannerRes.body.message).toContain(
        'href="https://desk.weiyuji.com/app?from=old&amp;tab=chat"',
      );

      const writeRes = await request(app).post('/api/agents/chat').send({});
      expect(writeRes.status).toBe(403);
      expect(writeRes.body.new_url).toBe('https://desk.weiyuji.com/app?from=old&tab=chat');
      expect(writeRes.body.message).toContain('保留至 2027-02-15');
    });

    it('allows all read (GET/HEAD/OPTIONS) requests and non-api routes', async () => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      const app = createTestApp();

      const allowedGets = [
        '/health',
        '/livez',
        '/readyz',
        '/api/convos',
        '/api/convos/c-1',
        '/api/messages/c-1',
        '/api/files',
        '/api/files/download/u1/f1',
        '/api/files/f1/preview',
        '/api/config',
        '/api/auth/edu-sso?ticket=abc',
        '/api/pico/v1/artifacts/a1/content',
        '/api/pico/v1/tasks',
        '/images/sample.png',
        '/p/demo-page',
      ];
      for (const url of allowedGets) {
        const res = await request(app).get(url);
        expect(res.status).toBe(200);
      }

      const headRes = await request(app).head('/api/files/download/u1/f1');
      expect(headRes.status).toBe(200);

      const optRes = await request(app).options('/api/agents/chat');
      expect(optRes.status).toBe(200);
    });

    it('allows required auth/session and RUM telemetry POST endpoints', async () => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      const app = createTestApp();

      const allowedPosts = [
        '/api/auth/login',
        '/api/auth/login/',
        '/api/auth/logout',
        '/api/auth/refresh',
        '/API/AUTH/REFRESH/',
        '/api/auth/cloudfront/refresh',
        '/api/auth/2fa/verify',
        '/api/auth/2fa/verify-temp',
        '/api/rum',
        '/api/rum/',
        '/api/rum/v1/traces',
        '/api/rum/v1/logs',
      ];
      for (const url of allowedPosts) {
        const res = await request(app).post(url).send({});
        expect(res.status).toBe(200);
        expect(res.body.passedThrough).toBe(true);
      }
    });

    it('blocks all other /api/* write operations with 403 and workbench_readonly payload', async () => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      const app = createTestApp();
      const expectedMsg =
        '旧版 AI 工作台已转为只读存档（保留至 2027-01-24），不能新建或修改内容，请前往新版 AI 工作台继续工作';

      const blockedWrites = [
        ['post', '/api/agents/chat'],
        ['post', '/api/agents/chat/completions'],
        ['post', '/api/agents/responses'],
        ['post', '/api/ask'],
        ['post', '/api/convos/update'],
        ['post', '/api/convos/archive'],
        ['post', '/api/convos/fork'],
        ['delete', '/api/convos'],
        ['delete', '/api/convos/all'],
        ['post', '/api/messages/c-1'],
        ['put', '/api/messages/c-1/m-1'],
        ['delete', '/api/messages/c-1/m-1'],
        ['post', '/api/files'],
        ['delete', '/api/files'],
        ['post', '/api/pico/v1/automations'],
        ['post', '/api/pico/v1/changes'],
        ['post', '/api/pico/task-conversations/sync'],
        ['patch', '/api/pico/v1/my/folders/f-1'],
        ['delete', '/api/memories/k1'],
        ['post', '/api/presets'],
        ['post', '/api/prompts'],
        ['post', '/api/skills'],
        ['post', '/api/tags'],
        ['post', '/api/share'],
        ['post', '/api/mcp/servers'],
        ['post', '/api/user/terms/accept'],
        ['post', '/api/auth/register'],
        ['post', '/api/auth/2fa/enable'],
        ['post', '/api/banner'],
        // Role counterexample: admin writes are also frozen in archive mode
        ['post', '/api/admin/config'],
        ['patch', '/api/admin/users/u-1'],
        ['delete', '/api/admin/roles/r-1'],
      ];

      for (const [method, url] of blockedWrites) {
        const res = await request(app)[method](url).send({});
        expect(res.status).toBe(403);
        expect(res.body).toEqual({
          code: 'workbench_readonly',
          message: expectedMsg,
          error: expectedMsg,
          detail: expectedMsg,
          new_url: 'https://desk.weiyuji.com',
        });
        expect(res.body.message).not.toContain('你');
      }
    });

    it('re-enables writes immediately when PICO_WORKBENCH_READONLY is turned off and blocks again when turned on', async () => {
      const app = createTestApp();

      process.env.PICO_WORKBENCH_READONLY = '1';
      expect((await request(app).post('/api/convos/update').send({})).status).toBe(403);

      process.env.PICO_WORKBENCH_READONLY = '0';
      expect((await request(app).post('/api/convos/update').send({})).status).toBe(200);

      process.env.PICO_WORKBENCH_READONLY = 'true';
      expect((await request(app).post('/api/convos/update').send({})).status).toBe(403);
    });
  });

  describe('security and bypass counterexamples', () => {
    it.each([
      'javascript:alert(1)',
      'JAVASCRIPT:alert(1)',
      'data:text/html,<script>alert(1)</script>',
      'vbscript:msgbox(1)',
      'ftp://desk.weiyuji.com',
      '//evil.example.com',
      '/relative/path',
      'not-a-valid-url',
      '',
      '   ',
    ])('falls back to default URL for invalid PICO_WORKBENCH_NEW_URL=%p without HTML injection', async (badUrl) => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      process.env.PICO_WORKBENCH_NEW_URL = badUrl;
      const app = createTestApp();

      const bannerRes = await request(app).get('/api/banner');
      expect(bannerRes.status).toBe(200);
      expect(bannerRes.body.message).toContain('href="https://desk.weiyuji.com"');
      expect(bannerRes.body.message).not.toMatch(/javascript:|<script|onerror|onclick/i);

      const writeRes = await request(app).post('/api/agents/chat').send({});
      expect(writeRes.status).toBe(403);
      expect(writeRes.body.new_url).toBe('https://desk.weiyuji.com');
    });

    it('escapes special HTML characters in URL and archive until date in banner HTML', async () => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      process.env.PICO_WORKBENCH_NEW_URL = 'https://desk.weiyuji.com/?a=1&b="><img src=x onerror=alert(1)>';
      process.env.PICO_WORKBENCH_ARCHIVE_UNTIL = '2027-01-24"><script>alert(1)</script>';
      const app = createTestApp();

      const bannerRes = await request(app).get('/api/banner');
      expect(bannerRes.status).toBe(200);
      expect(bannerRes.body.message).not.toContain('<script>');
      expect(bannerRes.body.message).not.toContain('<img');
      expect(bannerRes.body.message).toContain('&lt;script&gt;');
    });

    it('cannot be bypassed via case, trailing slashes, duplicate slashes, path traversal, or wrong method on allowlisted paths', async () => {
      process.env.PICO_WORKBENCH_READONLY = '1';
      const app = createTestApp();

      const bypassAttempts = [
        ['post', '//api/agents/chat'],
        ['post', '///api///agents///chat///'],
        ['post', '/API/Agents/Chat'],
        ['post', '/api/convos/'],
        ['delete', '/api/convos/'],
        ['post', '//api/convos/update/'],
        ['post', '/api/auth/login/../../agents/chat'],
        ['post', '/api/rum/../agents/chat'],
        ['post', '/api/rummage'],
        ['put', '/api/auth/login'],
        ['delete', '/api/auth/logout'],
        ['delete', '/api/rum/v1/traces'],
        ['post', '/api'],
        ['post', '/api/'],
      ];

      for (const [method, url] of bypassAttempts) {
        const res = await request(app)[method](url).send({});
        expect(res.status).toBe(403);
        expect(res.body.code).toBe('workbench_readonly');
      }
    });
  });
});

describe('eduSso read-only archive integration', () => {
  const SCHOOL = '627bcf3a-a9a8-4047-afcc-3d4878e2a7af';
  const MEMBER_A = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';
  const MEMBER_B = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff';
  const CONVO_ID = '5e5c0000-1155-4000-8000-000000011554';

  let app;

  beforeEach(() => {
    clearArchiveEnv();
    mockFindUser.mockReset();
    mockCreateUser.mockReset();
    mockGetUserById.mockReset();
    mockUpdateUser.mockReset();
    mockSetAuthTokens.mockClear();
    mockGetConvo.mockReset();
    mockImportTaskConversations.mockReset();
    global.fetch = jest.fn();

    const { eduSsoController } = require('../routes/eduSso');
    app = express();
    app.get('/api/auth/edu-sso', eduSsoController);
  });

  afterEach(() => {
    clearArchiveEnv();
    delete global.fetch;
  });

  it('skips importTaskConversations in read-only mode, landing on existing convo or /c/new across multiple users', async () => {
    process.env.PICO_WORKBENCH_READONLY = '1';

    // Teacher A already has the archived conversation in Mongo -> lands on /c/<id> without importing
    global.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        ok: true,
        school_id: SCHOOL,
        membership_id: MEMBER_A,
        display_name: '张老师',
        conversation_id: CONVO_ID,
      }),
    });
    mockFindUser.mockResolvedValueOnce({
      _id: 'user-a',
      eduId: MEMBER_A,
      eduSchoolId: SCHOOL,
      name: '张老师',
    });
    mockGetConvo.mockResolvedValueOnce({ conversationId: CONVO_ID });

    const resA = await request(app).get('/api/auth/edu-sso').query({ ticket: 'ticket-a' });
    expect(resA.status).toBe(302);
    expect(resA.headers.location).toBe(`/c/${CONVO_ID}`);
    expect(mockImportTaskConversations).not.toHaveBeenCalled();
    expect(mockGetConvo).toHaveBeenCalledWith('user-a', CONVO_ID);

    // Teacher B does not have that conversation -> lands on /c/new without importing
    global.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        ok: true,
        school_id: SCHOOL,
        membership_id: MEMBER_B,
        display_name: '李老师',
        conversation_id: CONVO_ID,
      }),
    });
    mockFindUser.mockResolvedValueOnce({
      _id: 'user-b',
      eduId: MEMBER_B,
      eduSchoolId: SCHOOL,
      name: '李老师',
    });
    mockGetConvo.mockResolvedValueOnce(null);

    const resB = await request(app).get('/api/auth/edu-sso').query({ ticket: 'ticket-b' });
    expect(resB.status).toBe(302);
    expect(resB.headers.location).toBe('/c/new');
    expect(mockImportTaskConversations).not.toHaveBeenCalled();
    expect(mockGetConvo).toHaveBeenCalledWith('user-b', CONVO_ID);
  });

  it('still calls importTaskConversations when read-only mode is disabled', async () => {
    process.env.PICO_WORKBENCH_READONLY = '0';

    global.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        ok: true,
        school_id: SCHOOL,
        membership_id: MEMBER_A,
        display_name: '张老师',
        conversation_id: CONVO_ID,
      }),
    });
    mockFindUser.mockResolvedValueOnce({
      _id: 'user-a',
      eduId: MEMBER_A,
      eduSchoolId: SCHOOL,
      name: '张老师',
    });
    mockImportTaskConversations.mockResolvedValueOnce(undefined);
    mockGetConvo.mockResolvedValueOnce({ conversationId: CONVO_ID });

    const res = await request(app).get('/api/auth/edu-sso').query({ ticket: 'ticket-a' });
    expect(res.status).toBe(302);
    expect(res.headers.location).toBe(`/c/${CONVO_ID}`);
    expect(mockImportTaskConversations).toHaveBeenCalledTimes(1);
  });
});

describe('wiring contracts (server/index.js and docker-compose.host.yml)', () => {
  const repoRoot = path.resolve(__dirname, '../../../../..');

  it('mounts picoReadOnlyArchive in server/index.js after health/static and before all /api/* routes', () => {
    const src = fs.readFileSync(path.resolve(__dirname, '../index.js'), 'utf8');
    expect(src).toContain("require('./middleware/picoReadOnlyArchive')");
    const staticIdx = src.indexOf('staticCache(appConfig.paths.assets)');
    const readyzIdx = src.indexOf("app.get('/readyz'");
    const mountIdx = src.indexOf('app.use(picoReadOnlyArchive)');
    const firstApiRouteIdx = src.indexOf("app.use('/api/auth'");

    expect(staticIdx).toBeGreaterThan(-1);
    expect(readyzIdx).toBeGreaterThan(-1);
    expect(mountIdx).toBeGreaterThan(readyzIdx);
    expect(mountIdx).toBeGreaterThan(staticIdx);
    expect(firstApiRouteIdx).toBeGreaterThan(mountIdx);
  });

  it('forwards read-only env vars and bind-mounts middleware + eduSso.js in docker-compose.host.yml', () => {
    const compose = fs.readFileSync(path.join(repoRoot, 'docker-compose.host.yml'), 'utf8');
    const librechatSection = compose.slice(
      compose.indexOf('\n  librechat:'),
      compose.indexOf('\n  pico-edu-gw-host:'),
    );
    expect(librechatSection).toContain('PICO_WORKBENCH_READONLY:');
    expect(librechatSection).toContain('PICO_WORKBENCH_NEW_URL:');
    expect(librechatSection).toContain('PICO_WORKBENCH_ARCHIVE_UNTIL:');
    expect(librechatSection).toContain(
      './apps/librechat/api/server/middleware/picoReadOnlyArchive.js:/app/api/server/middleware/picoReadOnlyArchive.js:ro',
    );
    expect(librechatSection).toContain(
      './apps/librechat/api/server/routes/eduSso.js:/app/api/server/routes/eduSso.js:ro',
    );
  });
});
