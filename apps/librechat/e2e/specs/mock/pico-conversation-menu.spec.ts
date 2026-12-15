import { expect, test } from '@playwright/test';
import { NEW_CHAT_PATH, isAgentsStream, replyPrompt, replyText } from './helpers';

function uniqueLabel(prefix: string) {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

test.describe('pico conversation menu', () => {
  test('H1-H3 pin archive delete stay reachable from the conversation menu', async ({ page }) => {
    const label = uniqueLabel('menu');
    const prompt = replyPrompt(label);
    await page.goto(NEW_CHAT_PATH, { timeout: 10000 });
    const input = page.getByTestId('text-input');
    await input.fill(prompt);
    await Promise.all([page.waitForResponse(isAgentsStream), input.press('Enter')]);
    await expect(page.locator('.user-turn').getByText(prompt)).toBeVisible();
    await expect(page.locator('.agent-turn').getByText(replyText(label))).toBeVisible();

    const conversation = page.getByTestId('convo-item').filter({ hasText: label });
    const trigger = conversation.getByTestId('convo-menu-trigger');
    await expect(trigger).toBeVisible();
    await trigger.click();
    await expect(page.getByTestId('convo-menu-pin')).toBeVisible();
    await expect(page.getByTestId('convo-menu-archive')).toBeVisible();
    await expect(page.getByTestId('convo-menu-delete')).toBeVisible();
    await expect(page.getByTestId('convo-menu-folder')).toBeVisible();
    const [pinResponse] = await Promise.all([
      page.waitForResponse(
        (response) =>
          response.request().method() === 'POST' &&
          new URL(response.url()).pathname === '/api/convos/pin',
      ),
      page.getByTestId('convo-menu-pin').click(),
    ]);
    expect(pinResponse.ok()).toBeTruthy();
    await expect(trigger).toHaveAttribute('aria-expanded', 'false');
    await expect(conversation).toBeVisible();
    await trigger.click();
    await page.getByTestId('convo-menu-archive').click();
    await expect(conversation).toHaveCount(0);
  });
});
