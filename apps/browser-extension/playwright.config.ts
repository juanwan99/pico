import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './tests', workers: 1, timeout: 20000, expect: { timeout: 4000 }, retries: 0,
  globalSetup: './tests/global-setup.ts', reporter: 'list',
});
