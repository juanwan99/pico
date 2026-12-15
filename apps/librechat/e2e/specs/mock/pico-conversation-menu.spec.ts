import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import {
  MOCK_ENDPOINTS,
  NEW_CHAT_PATH,
  messagesView,
  replyPrompt,
  replyText,
  selectMockEndpoint,
  sendMessage,
} from './helpers';

const firstConversation = (page: Page) => page.getByTestId('convo-item').first();

function uniqueLabel(prefix: string) {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

async function openMockChat(page: Page) {
  await page.goto(NEW_CHAT_PATH, { timeout: 10000 });
  await selectMockEndpoint(page, MOCK_ENDPOINTS[0]);
}

async function sendAndExpectReply(page: Page, label: string) {
  const prompt = replyPrompt(label);
  const reply = replyText(label);
  const response = await sendMessage(page, prompt);
  expect(response.ok()).toBeTruthy();
  await expect(messagesView(page).getByText(prompt)).toBeVisible();
  await expect(messagesView(page).getByText(reply)).toBeVisible();
  return { prompt, reply };
}

test.describe('pico conversation menu', () => {
  test('H1-H3 pin archive delete stay reachable from the conversation menu', async ({
    page,
  }) => {
    const label = uniqueLabel('sidebar-organize');
    await openMockChat(page);
    await sendAndExpectReply(page, label);
    const conversation = firstConversation(page);
    await expect(conversation.getByTestId('convo-menu-trigger')).toBeVisible();
    await conversation.getByTestId('convo-menu-trigger').click();
    await expect(page.getByTestId('convo-menu-pin')).toBeVisible();
    await expect(page.getByTestId('convo-menu-archive')).toBeVisible();
    await expect(page.getByTestId('convo-menu-delete')).toBeVisible();
    await expect(page.getByTestId('convo-menu-folder')).toBeVisible();
    await page.getByTestId('convo-menu-pin').click();
    await expect(conversation).toBeVisible();
    await conversation.getByTestId('convo-menu-trigger').click();
    await page.getByTestId('convo-menu-archive').click();
    await expect(page.getByTestId('convo-item').filter({ hasText: label })).toHaveCount(0);
  });
});
