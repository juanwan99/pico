import { defineConfig } from '@playwright/test';
import { resolve } from 'node:path';
export default defineConfig({
  testDir: './tests', workers: 1, timeout: 20000, expect: { timeout: 4000 }, retries: 0,
  outputDir: resolve('../../.gpt-out/browser-extension/test-results'), reporter: 'list',
});
