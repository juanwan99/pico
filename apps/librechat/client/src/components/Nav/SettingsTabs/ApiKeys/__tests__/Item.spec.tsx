import React from 'react';
import '@testing-library/jest-dom/extend-expect';
import { useDeleteAgentApiKeyMutation } from 'librechat-data-provider/react-query';
import type { TAgentApiKeyListItem } from 'librechat-data-provider';
import { render, fireEvent } from 'test/layout-test-utils';
import i18n, { changeLanguageSafely, i18nInitPromise } from '~/locales/i18n';
import Item from '../Item';

jest.mock('librechat-data-provider/react-query', () => ({
  ...jest.requireActual('librechat-data-provider/react-query'),
  useDeleteAgentApiKeyMutation: jest.fn(),
}));

const mockDelete = useDeleteAgentApiKeyMutation as jest.Mock;

const baseKey: TAgentApiKeyListItem = {
  id: 'key-1',
  name: 'CI Pipeline',
  keyPrefix: 'lc-abc123',
  createdAt: '2026-06-01T00:00:00Z',
};

function renderItem(apiKey = baseKey) {
  return render(
    <ul>
      <Item apiKey={apiKey} />
    </ul>,
  );
}

beforeEach(() => {
  mockDelete.mockReturnValue({ mutate: jest.fn(), isLoading: false });
});

describe('Item', () => {
  let previousLanguage: string;

  beforeEach(async () => {
    await i18nInitPromise;
    previousLanguage = i18n.language;
    await changeLanguageSafely('en');
  });

  afterEach(async () => {
    await changeLanguageSafely(previousLanguage);
  });

  it('renders the name, prefix, and readable metadata', () => {
    const { getByText } = renderItem();
    expect(getByText('CI Pipeline')).toBeInTheDocument();
    expect(getByText(/lc-abc123/)).toBeInTheDocument();
    expect(getByText(/Never used/)).toBeInTheDocument();
    expect(getByText(/No expiration/)).toBeInTheDocument();
  });

  it('shows the expiring badge within 14 days', () => {
    const expiresAt = new Date(Date.now() + 5 * 86400000).toISOString();
    const { getByText } = renderItem({ ...baseKey, expiresAt });
    expect(getByText(/Expires in \d+ days/)).toBeInTheDocument();
  });

  it('uses the singular badge at exactly 1 day', () => {
    const expiresAt = new Date(Date.now() + 12 * 3600000).toISOString();
    const { getByText } = renderItem({ ...baseKey, expiresAt });
    expect(getByText('Expires in 1 day')).toBeInTheDocument();
  });

  it('shows the expired badge for past expiry', () => {
    const { getByText } = renderItem({ ...baseKey, expiresAt: '2020-01-01T00:00:00Z' });
    expect(getByText('Expired')).toBeInTheDocument();
  });

  it('exposes a labelled delete button that opens the delete dialog', async () => {
    const { getByRole, findByText } = renderItem();
    const deleteButton = getByRole('button', { name: 'Delete API key CI Pipeline' });
    expect(deleteButton).toBeInTheDocument();

    fireEvent.click(deleteButton);
    expect(await findByText(/This action cannot be undone/)).toBeInTheDocument();
  });
});

describe('Item (zh-Hans expiry badges)', () => {
  let previousLanguage: string;

  beforeEach(async () => {
    await i18nInitPromise;
    previousLanguage = i18n.language;
    await changeLanguageSafely('zh-Hans');
  });

  afterEach(async () => {
    await changeLanguageSafely(previousLanguage);
  });

  it('shows the Chinese expiring badge within 14 days', () => {
    const expiresAt = new Date(Date.now() + 4.5 * 86400000).toISOString();
    const { getByText } = renderItem({ ...baseKey, expiresAt });
    expect(getByText('5 天后过期')).toBeInTheDocument();
  });

  it('shows the Chinese singular badge at exactly 1 day', () => {
    const expiresAt = new Date(Date.now() + 12 * 3600000).toISOString();
    const { getByText } = renderItem({ ...baseKey, expiresAt });
    expect(getByText('1 天后过期')).toBeInTheDocument();
  });

  it('shows the Chinese expired badge for past expiry', () => {
    const { getByText } = renderItem({ ...baseKey, expiresAt: '2020-01-01T00:00:00Z' });
    expect(getByText('已过期')).toBeInTheDocument();
  });
});
