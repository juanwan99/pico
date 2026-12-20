import { createHash } from 'node:crypto';
import { expect, test, type Locator } from '@playwright/test';
import { FIRST_TURN_PROMPT, MOCK_REPLY_TEXT, NEW_CHAT_PATH, sendMessage } from './mock/helpers';

// #1683: in each temporary checkout use the same #1728 mock setup and helpers.
// playwright.config.mock.ts discovers only specs/mock/, so run via a temporary
// mock/compare.spec.ts containing: import '../pico-ux-home-header-result.spec';
// Diff the four ARIA lines from --reporter=list. Never publish the raw trees.
async function snapshot(state: string, root: Locator) {
  await expect(root).toBeVisible();
  const tree = await root.ariaSnapshot();
  expect(tree).not.toHaveLength(0);
  console.log('ARIA', state, createHash('sha256').update(tree).digest('hex'));
}

if (process.env.LIBRECHAT_TEST_RUN_HOOK) {
  test('Pico home, chat header and result panel before and after collapse', async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem('unifiedSidebarExpanded', 'false'));
    await page.goto(NEW_CHAT_PATH);
    const home = page.locator('.pico-wb-landing');
    await expect(home.getByRole('heading', { name: 'Pico，我帮你' })).toBeVisible();
    await expect(home.getByTestId('text-input')).toBeVisible();
    await snapshot('home', home);

    await sendMessage(page, FIRST_TURN_PROMPT);
    await expect(page.locator('.agent-turn')).toContainText(MOCK_REPLY_TEXT);
    await expect(page.getByTestId('stop-generation-button')).toBeHidden();
    const header = page.getByTestId('chat-header-column');
    await expect(header.getByTestId('chat-title')).toBeVisible();
    await snapshot('header', header);

    const panel = page.getByTestId('result-panel');
    const toggle = page.getByTestId('result-panel-toggle');
    await toggle.click();
    await expect(toggle).toHaveCount(0);
    await snapshot('expanded', panel);

    await panel.getByTestId('result-panel-close').click();
    await expect(panel).toHaveCount(0);
    await snapshot('collapsed', toggle);
  });
}
