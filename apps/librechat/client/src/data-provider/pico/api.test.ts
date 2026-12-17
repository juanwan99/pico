import { createElement } from 'react';
import { render, screen } from '@testing-library/react';
import { getTokenHeader } from 'librechat-data-provider';
import ConvoLink from '~/components/Conversations/ConvoLink';
import { buildConversationStatusMap } from '~/hooks/Pico/usePicoConversationStatusMap';
import {
  getPicoArtifactContent,
  picoAuthedGet,
  picoAuthedPost,
  humanizeRunError,
  labelForLatestRun,
  searchEduSchoolMaterials,
  putEduNamedIds,
  listEduFields,
  listMyPicoArtifacts,
  listPicoConversationArtifacts,
  listMyFolders,
  createMyFolder,
  transferMyArtifact,
} from './api';

jest.mock('librechat-data-provider', () => ({
  getTokenHeader: jest.fn(),
}));

jest.mock('~/utils', () => ({ cn: jest.requireActual('~/utils/cn').default }));

const mockGetTokenHeader = getTokenHeader as jest.MockedFunction<typeof getTokenHeader>;

describe('getPicoArtifactContent', () => {
  const originalFetch = global.fetch;
  let fetchMock: jest.Mock;

  beforeEach(() => {
    fetchMock = jest.fn();
    global.fetch = fetchMock as unknown as typeof fetch;
    mockGetTokenHeader.mockReturnValue('Bearer browser-jwt');
  });

  afterAll(() => {
    global.fetch = originalFetch;
  });

  it.each([
    ['inline', false, '', undefined],
    ['download', true, '?download=true', undefined],
    ['preview', false, '?preview=1', { preview: true }],
  ])('requests the authenticated %s artifact blob', async (_mode, download, query, opts) => {
    const blob = new Blob(['artifact bytes'], { type: 'text/plain' });
    fetchMock.mockResolvedValue({
      ok: true,
      blob: async () => blob,
    });

    await expect(getPicoArtifactContent('artifact-1', download as boolean, opts as { preview?: boolean } | undefined)).resolves.toBe(blob);
    expect(fetchMock).toHaveBeenCalledWith(`/api/pico/v1/artifacts/artifact-1/content${query}`, {
      credentials: 'include',
      headers: expect.objectContaining({
        Authorization: 'Bearer browser-jwt',
      }),
    });
  });

  it('sends Authorization on same-origin LibreChat file download', async () => {
    fetchMock.mockResolvedValue({ ok: true, blob: async () => new Blob(['%PDF']) });
    await picoAuthedGet('/api/files/download/u1/fid');
    expect(fetchMock).toHaveBeenCalledWith('/api/files/download/u1/fid', {
      credentials: 'include',
      headers: expect.objectContaining({
        Authorization: 'Bearer browser-jwt',
      }),
    });
  });

  it('POSTs JSON with the same Authorization header', async () => {
    fetchMock.mockResolvedValue({ ok: true, json: async () => ({ ok: true }) });
    await picoAuthedPost('/api/pico/v1/admin/gateway/accounts/9/refresh');
    expect(fetchMock).toHaveBeenCalledWith('/api/pico/v1/admin/gateway/accounts/9/refresh', {
      method: 'POST',
      credentials: 'include',
      headers: expect.objectContaining({
        Authorization: 'Bearer browser-jwt',
        'Content-Type': 'application/json',
      }),
      body: undefined,
    });
  });
});

describe('labelForLatestRun', () => {
  it.each(['wall.stop', 'spend.stop', 'output.truncated'])('marks %s as paused', (code) => {
    expect(labelForLatestRun({ id: '1', status: 'succeeded', code })).toBe('先停在这里');
    expect(labelForLatestRun({ id: '1', status: 'failed', code })).toBe('先停在这里');
  });

  it.each([
    ['succeeded', '已停止'],
    ['failed', '失败'],
    ['cancelled', '已停止'],
    ['running', '停止中'],
  ])('ignores pause codes after a stop request (%s)', (status, label) => {
    expect(
      labelForLatestRun({ id: '1', status, code: 'output.truncated', cancel_requested: true }),
    ).toBe(label);
  });

  it('keeps the latest status per conversation in a mixed list', () => {
    const rows: [string, string, string | null][] = [
      ['paused', 'succeeded', 'wall.stop'],
      ['done', 'succeeded', null],
      ['truncated', 'failed', 'output.truncated'],
      ['failed', 'failed', 'true_pi.stream_closed'],
      ['active', 'running', null],
      ['stopped', 'cancelled', null],
    ];
    const tasks = rows.map(([id, status, code]) => ({
      id,
      title: id,
      conversation_id: id,
      latest_run: { id, status, code },
    }));
    expect(buildConversationStatusMap(tasks)).toEqual({
      paused: '先停在这里',
      truncated: '先停在这里',
      done: '已完成',
      failed: '失败',
      active: '仍在处理…',
      stopped: '已停止',
    });
  });

  it.each([
    ['先停在这里', 'bg-[color:var(--pico-amber-wash)]', 'text-[color:var(--pico-amber)]'],
    ['已完成', 'bg-[color:var(--pico-mint-wash)]', 'text-[color:var(--pico-mint-dark)]'],
  ])('renders the %s history badge in its own colors', (ledgerStatus, bgClass, fgClass) => {
    render(
      createElement(ConvoLink, {
        ledgerStatus,
        title: '备课',
        isActiveConvo: false,
        isPopoverActive: false,
        onRename: jest.fn(),
        isSmallScreen: false,
        localize: (key) => key,
        children: null,
      }),
    );
    expect(screen.getByTestId('convo-ledger-status')).toHaveClass(bgClass, fgClass);
  });

  it('maps ledger run status to teacher-facing labels', () => {
    expect(labelForLatestRun(null)).toBeNull();
    expect(labelForLatestRun({ id: '1', status: 'running' })).toBe('仍在处理…');
    expect(
      labelForLatestRun({ id: '1', status: 'running', cancel_requested: true }),
    ).toBe('停止中');
    expect(labelForLatestRun({ id: '1', status: 'cancelled' })).toBe('已停止');
    expect(labelForLatestRun({ id: '1', status: 'failed' })).toBe('失败');
    expect(labelForLatestRun({ id: '1', status: 'succeeded' })).toBe('已完成');
    expect(labelForLatestRun({ id: '1', status: 'succeeded', code: 'other' })).toBe('已完成');
  });
});

describe('humanizeRunError', () => {
  it('prefers server user_message', () => {
    expect(humanizeRunError('run owner was lost', '服务维护或重启导致任务中断')).toContain(
      '维护',
    );
  });

  it('maps bare owner-lost English', () => {
    const msg = humanizeRunError('run owner was lost during API restart');
    expect(msg).toMatch(/重启|维护/);
    expect(msg?.toLowerCase()).not.toContain('owner was lost');
  });

  it('maps LibreChat stream terminated English', () => {
    const msg = humanizeRunError(
      'An error occurred while processing the request: terminated',
    );
    expect(msg).toMatch(/重启|维护/);
    expect(msg?.toLowerCase()).not.toContain('terminated');
  });
});

describe('edu school materials client', () => {
  const originalFetch = global.fetch;
  let fetchMock: jest.Mock;

  beforeEach(() => {
    fetchMock = jest.fn();
    global.fetch = fetchMock as unknown as typeof fetch;
    mockGetTokenHeader.mockReturnValue('Bearer browser-jwt');
  });

  afterAll(() => {
    global.fetch = originalFetch;
  });

  it('searches membership materials without dumping', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ items: [{ id: 'a', title: '课时' }], dumped: false }),
    });
    await expect(searchEduSchoolMaterials('课时')).resolves.toEqual({
      items: [{ id: 'a', title: '课时' }],
      dumped: false,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/edu/materials?q=%E8%AF%BE%E6%97%B6',
      expect.objectContaining({ credentials: 'include' }),
    );
  });

  it('searches membership materials for a named field', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ items: [{ id: 'a', title: '课时' }], dumped: false }),
    });
    await searchEduSchoolMaterials('课时', 'field-1');
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/edu/materials?q=%E8%AF%BE%E6%97%B6&field_id=field-1',
      expect.objectContaining({ credentials: 'include' }),
    );
  });

  it('puts named ids only', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ ids: ['aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'], dumped: false }),
    });
    await putEduNamedIds('c1', ['aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee']);
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/edu/named',
      expect.objectContaining({
        method: 'PUT',
        body: JSON.stringify({
          conversation_id: 'c1',
          ids: ['aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'],
          field_id: '',
        }),
      }),
    );
  });

  it('lists school fields', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ fields: [{ id: 'f1', name: '本学期排课' }], dumped: false }),
    });
    await expect(listEduFields()).resolves.toEqual({
      fields: [{ id: 'f1', name: '本学期排课' }],
      dumped: false,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/edu/fields',
      expect.objectContaining({ credentials: 'include' }),
    );
  });

  it('lists my ledger artifacts for 文件页次级区', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        count: 1,
        artifacts: [{ id: 'art-1', title: '家长会通知.html', kind: 'html' }],
      }),
    });
    await expect(listMyPicoArtifacts()).resolves.toEqual({
      count: 1,
      artifacts: [{ id: 'art-1', title: '家长会通知.html', kind: 'html' }],
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/artifacts?mine=true',
      expect.objectContaining({ credentials: 'include' }),
    );
  });

  it('passes limit and offset when paginating my artifacts', async () => {
    fetchMock.mockResolvedValue({ ok: true, json: async () => ({ count: 1, has_more: true, next_offset: 200, artifacts: [{ id: 'art-2', title: '成绩.xlsx', kind: 'xlsx', created_at: '2026-11-20T08:00:00' }] }) });
    const res = await listMyPicoArtifacts(undefined, { limit: 200, offset: 0 });
    expect(res.has_more).toBe(true);
    expect(res.next_offset).toBe(200);
    expect(fetchMock).toHaveBeenCalledWith('/api/pico/v1/artifacts?mine=true&limit=200&offset=0', expect.objectContaining({ credentials: 'include' }));
  });

  it('preserves HTTP status on PicoHttpError when response fails with 403', async () => {
    fetchMock.mockResolvedValue({ ok: false, status: 403, text: async () => JSON.stringify({ detail: { message: '无权限访问' } }) });
    await expect(listEduFields()).rejects.toMatchObject({ status: 403 });
  });

  it('lists conversation artifacts for the result rail', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        count: 1,
        artifacts: [{ id: 'art-c', title: '春天来了.html', kind: 'html' }],
      }),
    });
    await expect(listPicoConversationArtifacts('convo-1')).resolves.toEqual({
      count: 1,
      artifacts: [{ id: 'art-c', title: '春天来了.html', kind: 'html' }],
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/pico/v1/artifacts?conversation_id=convo-1',
      expect.objectContaining({ credentials: 'include' }),
    );
  });

  it('creates a personal folder and transfers via existing land mouth', async () => {
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ folder: { id: 'f1', name: '备课' } }),
    });
    await expect(createMyFolder('备课')).resolves.toEqual({
      folder: { id: 'f1', name: '备课' },
    });
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ folders: [{ id: 'f1', name: '备课' }] }),
    });
    await expect(listMyFolders()).resolves.toEqual({
      folders: [{ id: 'f1', name: '备课' }],
    });
    fetchMock.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ landed: false, code: 'edu.unconfigured' }),
    });
    await expect(transferMyArtifact('art-1', 'field-1', 'copy')).resolves.toEqual({
      landed: false,
      code: 'edu.unconfigured',
    });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/api/pico/v1/my/artifacts/art-1/transfer',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ field_id: 'field-1', mode: 'copy' }),
      }),
    );
  });
});
