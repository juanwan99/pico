import { test, expect, extensionId } from './fixtures';
import { chromium } from '@playwright/test';
import { readFileSync, existsSync } from 'node:fs';

async function configure(env: any, login = true) {
  if (login) {
    const page = await env.context.newPage();
    await page.goto(env.origin + '/login'); await page.close();
  }
  await env.manage.getByLabel('服务地址').fill(env.origin);
  await env.manage.getByRole('button', { name: '保存', exact: true }).click();
  await expect(env.manage.getByText('服务地址已保存。')).toBeVisible();
  await env.manage.reload();
  await expect(env.manage.getByLabel('服务地址')).toHaveValue(env.origin);
}
async function request(env: any) {
  let initialUrl = '';
  const pending = new Promise<any>(resolve => {
    const onPage = (p: any) => {
      const check = (url: string) => {
        if (!url.includes('/connect.html')) return;
        initialUrl = url;
        env.context.off('page', onPage);
        p.off('framenavigated', onNav);
        resolve(p);
      };
      const onNav = (frame: any) => { if (frame === p.mainFrame()) check(frame.url()); };
      p.on('framenavigated', onNav);
      check(p.url());
    };
    env.context.on('page', onPage);
  });
  await env.manage.getByRole('button', { name: '连接', exact: true }).click();
  return { page: await pending, initialUrl };
}
async function approve(env: any, user: any, pick: any) {
  const { page, initialUrl } = await request(env);
  const query = new URL(initialUrl).searchParams;
  expect(query.get('protocolVersion')).toBe('3');
  expect(query.get('tabGroupTitle')).toBe('助手');
  expect(query.has('token')).toBe(false);
  const relay = new URL(query.get('mcpRelayUrl')!);
  expect(relay.origin).toBe(env.origin.replace('https:', 'wss:'));
  expect(relay.searchParams.get('ticket')).toBeTruthy();
  await expect.poll(() => page.url()).toBe(`chrome-extension://${extensionId}/connect.html`);
  if (env.capture) await page.screenshot({ path: test.info().outputPath('02-picker.png'), fullPage: true });
  const ticket = relay.searchParams.get('ticket')!;
  await user.allow(page, pick);
  await expect.poll(() => env.sockets.has(ticket)).toBe(true);
  const browser = await chromium.connectOverCDP(env.prefix.replace('http:', 'ws:') + '/client?ticket=' + ticket);
  expect(env.state.method).toBe('GET');
  expect(env.state.cookies).toContain('session=teacher');
  return browser;
}

test('ticket → manual pick → server Playwright reads, clicks, fills; disconnect and reconnect', async ({ env, user }) => {
  user.definePage('Teacher', '<button onclick="this.textContent=\'Done\'">Go</button><input aria-label="Name">');
  const own = await user.openTab('Teacher'); await user.openTab('Private');
  const mate = await user.openTab('Group mate');
  await configure(env); env.capture = true;
  await env.manage.screenshot({ path: test.info().outputPath('01-manage.png'), fullPage: true });
  const browser = await approve(env, user, { tabs: ['Teacher'] });
  const pages = browser.contexts()[0].pages();
  expect(await Promise.all(pages.map(p => p.title()))).toEqual(['Teacher']);
  await pages[0].getByRole('button', { name: 'Go' }).click();
  await expect(own.getByRole('button')).toHaveText('Done');
  await pages[0].getByLabel('Name').fill('Teacher edits');
  await expect(own.getByLabel('Name')).toHaveValue('Teacher edits');
  await own.getByLabel('Name').fill('Teacher local revision');
  await expect(pages[0].getByLabel('Name')).toHaveValue('Teacher local revision');
  await own.screenshot({ path: test.info().outputPath('03-controlled.png') }); env.capture = false;
  await expect(browser.contexts()[0].addCookies([{ name: 'blocked', value: 'test', url: env.prefix }])).rejects.toThrow('is not allowed');
  expect(await user.tab('Teacher')).toEqual({ group: '助手', badge: '✓' });
  await env.manage.getByRole('button', { name: '断开', exact: true }).click();
  await expect.poll(() => browser.isConnected()).toBe(false);
  await expect(env.manage.locator('.connection')).toHaveCount(0);
  await user.dragIntoGroupOf('Group mate', 'Teacher');
  const next = await approve(env, user, { group: '助手' });
  expect((await Promise.all(next.contexts()[0].pages().map(p => p.title()))).sort()).toEqual(['Group mate', 'Teacher']);
  await own.close();
  await expect.poll(() => next.contexts()[0].pages().length).toBe(1);
  await mate.close();
  await expect.poll(() => next.contexts()[0].pages().length).toBe(0);
  await env.manage.getByRole('button', { name: '断开', exact: true }).click();
  await expect.poll(() => next.isConnected()).toBe(false);
});

test('401 opens login, asks teacher to log in, never opens relay', async ({ env }) => {
  await configure(env, false);
  const pending = env.context.waitForEvent('page', (p: any) => p.url() === env.origin + '/login');
  await env.manage.getByRole('button', { name: '连接', exact: true }).click();
  const login = await pending;
  await expect(login).toHaveTitle('Login');
  await expect(env.manage.getByRole('alert')).toContainText('请先登录');
  expect(env.state.requests).toBe(1); expect(env.state.upgrades).toBe(0);
});

for (const [mode, expectedAlert] of [
  ['wrong-state', '状态不匹配'],
  ['missing-ticket', '未返回连接票'],
  ['bad-relay', '不符合安全规则'],
  ['loopback-relay', '不符合安全规则'],
  ['insecure-relay', '不符合安全规则'],
] as const) test(`${mode} ticket response is refused`, async ({ env }) => {
  await configure(env);
  env.state.ticketMode = mode;
  try {
    await env.manage.getByRole('button', { name: '连接', exact: true }).click();
    await expect(env.manage.getByRole('alert')).toContainText(expectedAlert);
    expect(env.state.requests).toBe(1);
    expect(env.state.upgrades).toBe(0);
  } finally {
    env.state.ticketMode = '';
  }
});

test('closing the ticket page resets the connect button', async ({ env }) => {
  await configure(env);
  env.state.ticketMode = 'hold';
  try {
    const pending = env.context.waitForEvent('page');
    await env.manage.getByRole('button', { name: '连接', exact: true }).click();
    const ticket = await pending;
    await ticket.waitForURL(/\/browser-connect\?state=/);
    await ticket.close();
    await expect(env.manage.getByRole('alert')).toContainText('签票页已关闭');
    await expect(env.manage.getByRole('button', { name: '连接', exact: true })).toBeEnabled();
  } finally {
    env.state.ticketMode = '';
  }
});

test('connecting with unsaved address saves it before opening ticket page', async ({ env }) => {
  const login = await env.context.newPage();
  await login.goto(env.origin + '/login');
  await login.close();
  await env.manage.getByLabel('服务地址').fill(env.origin);
  const { page } = await request(env);
  await page.close();
  await env.manage.reload();
  await expect(env.manage.getByLabel('服务地址')).toHaveValue(env.origin);
});

for (const reason of ['invalid', 'expired']) test(`${reason} ticket fails once without refreshing or reconnecting`, async ({ env, user }) => {
  await user.openTab('Teacher'); await configure(env);
  const { page, initialUrl } = await request(env);
  if (reason === 'expired') env.expire();
  else {
    const url = new URL(initialUrl);
    const relay = new URL(url.searchParams.get('mcpRelayUrl')!);
    relay.searchParams.set('ticket', 'invalid'); url.searchParams.set('mcpRelayUrl', relay.href);
    await page.goto(url.href);
  }
  await page.locator('.tab-item').filter({ hasText: 'Teacher' }).getByRole('checkbox').check();
  await page.getByRole('button', { name: '允许连接', exact: true }).click();
  await expect(page.locator('.status-banner.error')).toContainText('连接失败');
  // A second render and a later management action must not obtain another ticket.
  await env.manage.reload();
  expect(env.state.requests).toBe(1); expect(env.state.upgrades).toBe(1);
});

test('unconfigured hosts and insecure remote relay are refused; token cannot bypass selection', async ({ env }) => {
  await configure(env);
  for (const relay of ['wss://other.test/relay', env.origin.replace('https:', 'ws:') + '/relay']) {
    const page = await env.context.newPage();
    const query = new URLSearchParams({ mcpRelayUrl: relay, protocolVersion: '3' });
    await page.goto(`chrome-extension://${extensionId}/connect.html?${query}`);
    await expect(page.locator('.status-banner.error')).toContainText('拒绝');
    expect(env.sockets.size).toBe(0); await page.close();
  }
  const ticket = await request(env);
  await ticket.page.goto(ticket.initialUrl + '&token=unused&resumeSession=true');
  await expect(ticket.page.getByRole('button', { name: '允许连接', exact: true })).toBeVisible();
  expect(env.state.upgrades).toBe(0);
  await expect(env.manage.locator('.auth-token-code')).toHaveCount(0);
});


test('empty state requires explicit approval, concurrent connections keep separate tab ownership', async ({ env, user }) => {
  await configure(env);
  await expect(env.manage.locator('.connection')).toHaveCount(0);
  await user.openTab('Second');
  const first = await approve(env, user, {});
  expect(first.contexts()[0].pages()).toHaveLength(1);
  const second = await approve(env, user, { tabs: ['Second'] });
  expect(await Promise.all(second.contexts()[0].pages().map(p => p.title()))).toEqual(['Second']);
  expect(await first.contexts()[0].pages()[0].title()).not.toBe('Second');
  const groups = await user.groups();
  expect(groups.filter(g => g.title === '助手')).toHaveLength(2);
  expect(new Set(groups.map(g => g.color)).size).toBe(2);
  await env.manage.getByRole('button', { name: '断开', exact: true }).first().click();
  await expect.poll(() => first.isConnected()).toBe(false);
  expect(second.isConnected()).toBe(true);
});

test('manifest and provenance', async () => {
  for (const file of ['manifest.json', 'dist/manifest.json']) {
    const manifest = JSON.parse(readFileSync(file, 'utf8'));
    expect(manifest).not.toHaveProperty('key');
    expect(manifest).not.toHaveProperty('host_permissions');
    expect(manifest.name).toBe('助手'); expect(manifest.action.default_title).toBe('助手');
    expect(manifest.permissions).toEqual(['debugger', 'activeTab', 'tabs', 'tabGroups', 'storage']);
  }
  for (const file of ['LICENSE', 'NOTICE', 'UPSTREAM.md']) expect(existsSync(file)).toBe(true);
});
