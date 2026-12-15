jest.mock('uuid', () => ({ v4: jest.fn(() => 'mock-uuid') }));

jest.mock('@librechat/data-schemas', () => ({
  logger: { warn: jest.fn(), debug: jest.fn(), error: jest.fn(), info: jest.fn() },
  runAsSystem: jest.fn((fn) => fn()),
  createTempChatExpirationDate: jest.fn(() => new Date('2030-01-01T00:00:00.000Z')),
}));

jest.mock('librechat-data-provider', () => {
  const actual = jest.requireActual('librechat-data-provider');
  return { ...actual, mergeFileConfig: jest.fn() };
});

jest.mock('@librechat/api', () => ({
  sanitizeFilename: jest.fn((n) => n),
  parseText: jest.fn().mockResolvedValue({ text: '', bytes: 0 }),
  processAudioFile: jest.fn(),
  sendUploadSuccess: jest.fn((res, _sseStream, message, result) => {
    res.status(200).json({ message, ...result });
  }),
  getStorageMetadata: jest.fn(() => ({})),
  getRetentionExpiry: jest.fn(() => ({})),
  getAgentFileRetentionExpiry: jest.fn(() => ({})),
  sweepExpiredFiles: jest.fn(),
  startExpiredFileSweep: jest.fn(),
}));

jest.mock('~/server/services/Files/images', () => ({
  convertImage: jest.fn(),
  resizeAndConvert: jest.fn(),
  resizeImageBuffer: jest.fn(),
}));

jest.mock('~/server/controllers/assistants/v2', () => ({
  addResourceFileId: jest.fn(),
  deleteResourceFileId: jest.fn(),
}));

jest.mock('~/server/controllers/assistants/helpers', () => ({
  getOpenAIClient: jest.fn(),
}));

jest.mock('~/server/services/Tools/credentials', () => ({
  loadAuthValues: jest.fn(),
}));

jest.mock('~/models', () => ({
  createFile: jest.fn().mockResolvedValue({ file_id: 'created-file-id' }),
  getConvo: jest.fn(),
  addAgentResourceFile: jest.fn().mockResolvedValue({}),
}));

jest.mock('~/server/utils/getFileStrategy', () => ({
  getFileStrategy: jest.fn().mockReturnValue('local'),
}));

jest.mock('~/server/services/Config', () => ({
  checkCapability: jest.fn().mockResolvedValue(true),
}));

jest.mock('~/server/utils/queue', () => ({
  LB_QueueAsyncCall: jest.fn(),
}));

jest.mock('~/server/services/Files/strategies', () => ({
  getStrategyFunctions: jest.fn(),
}));

jest.mock('~/server/utils', () => ({
  determineFileType: jest.fn(),
}));

jest.mock('~/server/services/Files/Audio/STTService', () => ({
  STTService: { getInstance: jest.fn() },
}));

const fs = require('fs');
const { getStrategyFunctions } = require('~/server/services/Files/strategies');
const { processAgentFileUpload } = require('./process');

const mockRes = {
  status: jest.fn().mockReturnThis(),
  json: jest.fn().mockReturnValue({}),
};

describe('processAgentFileUpload pico ingest', () => {
  const originalFetch = global.fetch;
  let readFileSpy;

  beforeEach(() => {
    jest.clearAllMocks();
    mockRes.status.mockReturnThis();
    mockRes.json.mockReturnValue({});
    getStrategyFunctions.mockReturnValue({
      handleFileUpload: jest.fn().mockResolvedValue({
        bytes: 42,
        filename: 'upload.bin',
        filepath: '/uploads/upload.bin',
      }),
    });
    readFileSpy = jest
      .spyOn(fs.promises, 'readFile')
      .mockResolvedValue(Buffer.from('年级：三年级二班。\n'));
    global.fetch = jest.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ id: 'art-1', status: 'ok' }),
    });
  });

  afterEach(() => {
    readFileSpy.mockRestore();
    global.fetch = originalFetch;
  });

  test('copies composer attachments into the pico ledger (T-AGENT-PLAIN-V1 F2)', async () => {
    const req = {
      user: { id: 'user-123', tenantId: 'tenant-a' },
      file: {
        path: '/tmp/banqing.md',
        originalname: '%E7%8F%AD%E6%83%85.md',
        filename: 'upload-uuid.md',
        mimetype: 'text/markdown',
      },
      body: { model: 'gpt-4o' },
      headers: {},
      config: { fileConfig: {}, fileStrategy: 'local', ocr: null },
    };
    await processAgentFileUpload({
      req,
      res: mockRes,
      metadata: { file_id: 'file-uuid-123', message_file: true },
    });
    expect(readFileSpy).toHaveBeenCalledTimes(1);
    expect(readFileSpy).toHaveBeenCalledWith('/tmp/banqing.md');
    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [url, init] = global.fetch.mock.calls[0];
    expect(url).toMatch(/\/v1\/files$/);
    expect(init.method).toBe('POST');
    expect(init.headers['X-Pico-Membership-Id']).toBe('user-123');
    const body = JSON.parse(init.body);
    expect(body.filename).toBe('班情.md');
    expect(Buffer.from(body.content_b64, 'base64').toString('utf8')).toBe(
      '年级：三年级二班。\n',
    );
  });
});
