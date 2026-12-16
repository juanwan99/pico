jest.mock(
  '@librechat/data-schemas',
  () => ({
    logger: { info: jest.fn(), warn: jest.fn(), debug: jest.fn(), error: jest.fn() },
    getTenantId: jest.fn(() => undefined),
    DEFAULT_SESSION_EXPIRY: 900000,
    DEFAULT_REFRESH_TOKEN_EXPIRY: 604800000,
  }),
  { virtual: true },
);
jest.mock(
  'librechat-data-provider',
  () => ({
    ErrorTypes: {},
    SystemRoles: { USER: 'USER', ADMIN: 'ADMIN' },
    errorsToString: jest.fn(),
  }),
  { virtual: true },
);
jest.mock(
  '@librechat/api',
  () => ({
    math: jest.fn((val, fallback) => (val ? Number(val) : fallback)),
    shouldUseSecureCookie: jest.fn(() => false),
    setCloudFrontCookies: jest.fn(() => true),
    getCloudFrontConfig: jest.fn(() => ({
      domain: 'https://cdn.example.com',
      imageSigning: 'cookies',
      cookieDomain: '.example.com',
      privateKey: 'test-private-key',
      keyPairId: 'K123ABC',
    })),
    parseCloudFrontCookieScope: jest.fn(() => null),
  }),
  { virtual: true },
);
jest.mock('~/models', () => ({
  getUserById: jest.fn(),
  generateToken: jest.fn(),
  generateRefreshToken: jest.fn(),
  createSession: jest.fn(),
}));
jest.mock('~/strategies/validators', () => ({ registerSchema: {} }));
jest.mock('~/server/services/Config', () => ({ getAppConfig: jest.fn() }));
jest.mock('~/server/utils', () => ({ sendEmail: jest.fn() }));

const { setCloudFrontCookies, getCloudFrontConfig } = require('@librechat/api');
const {
  getUserById,
  generateToken,
  generateRefreshToken,
  createSession,
} = require('~/models');
const { setAuthTokens } = require('./AuthService');

describe('setAuthTokens Pico SSO cookie SameSite', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    getCloudFrontConfig.mockReturnValue({
      domain: 'https://cdn.example.com',
      imageSigning: 'cookies',
      cookieDomain: '.example.com',
      privateKey: 'test-private-key',
      keyPairId: 'K123ABC',
    });
    setCloudFrontCookies.mockReturnValue(true);
    getUserById.mockResolvedValue({ _id: 'user-123', tenantId: 'tenantA' });
    generateToken.mockResolvedValue('mock-access-token');
    generateRefreshToken.mockReturnValue('mock-refresh-token');
    createSession.mockResolvedValue({
      session: { expiration: new Date(Date.now() + 604800000) },
      refreshToken: 'mock-refresh-token',
    });
  });

  it('keeps SameSite=strict on password login', async () => {
    const res = { cookie: jest.fn() };
    await setAuthTokens('user-123', res);
    expect(res.cookie).toHaveBeenCalledWith(
      'refreshToken',
      'mock-refresh-token',
      expect.objectContaining({ sameSite: 'strict' }),
    );
  });

  it('sets SameSite=Lax when edu SSO asks (cross-site first hop)', async () => {
    const res = { cookie: jest.fn() };
    await setAuthTokens('user-123', res, null, null, { sameSite: 'lax' });
    expect(res.cookie).toHaveBeenCalledWith(
      'refreshToken',
      'mock-refresh-token',
      expect.objectContaining({ sameSite: 'lax' }),
    );
    expect(res.cookie).toHaveBeenCalledWith(
      'token_provider',
      'librechat',
      expect.objectContaining({ sameSite: 'lax' }),
    );
  });
});
