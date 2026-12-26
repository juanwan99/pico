import { test as base, expect, chromium, type BrowserContext, type Page } from '@playwright/test';
import { createServer as http } from 'node:http';
import { createServer as https } from 'node:https';
import { readFileSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { randomUUID } from 'node:crypto';
import { WebSocketServer, type WebSocket } from 'ws';
import { User, CDPPeer, RelayPeer, type Pick } from './harness';

export let extensionId = '';
export { expect };
export async function clickAllow(page: Page) {
  // Upstream closes the connect page after approval; wait for that completion too.
  await page.getByRole('button', { name: '允许连接', exact: true }).click().catch(error => { if (!page.isClosed()) throw error; });
}
export function waitForConnectPage(context: BrowserContext) {
  return context.waitForEvent('page', p => p.url().includes('/connect.html'));
}

export const test = base.extend<{ env: any, user: User, connect: any, connectCDP: any, connectRelay: any }>({
  env: async ({}, use) => {
    const contents = new Map<string, string>();
    const tickets = new Set<string>();
    const sockets = new Map<string, WebSocket>();
    const state = { requests: 0, upgrades: 0, cookies: '', method: '', ticketMode: '' };
    const handler = (req: any, res: any) => {
      if (req.url?.startsWith('/browser-connect')) {
        const parsed = new URL(req.url, 'https://service.test');
        if (!parsed.searchParams.has('state')) {
          res.statusCode = 200;
          res.setHeader('Content-Type', 'text/html; charset=utf-8');
          res.end('<title>Browser Connect</title>');
          return;
        }
        state.requests++; state.cookies = req.headers.cookie || ''; state.method = req.method;
        if (!state.cookies.includes('session=teacher')) {
          res.statusCode = 302;
          res.setHeader('Location', '/login');
          res.end();
          return;
        }
        if (state.ticketMode === 'hold') {
          res.statusCode = 200;
          res.setHeader('Content-Type', 'text/html; charset=utf-8');
          res.end('<title>Waiting Ticket</title>');
          return;
        }
        const ticket = randomUUID(); tickets.add(ticket);
        const host = req.headers.host!;
        const relay = state.ticketMode === 'bad-relay'
          ? 'wss://other.test/v1/browser-bridge/ws'
          : state.ticketMode === 'loopback-relay'
            ? 'ws://127.0.0.1:9999/v1/browser-bridge/ws'
            : state.ticketMode === 'insecure-relay'
              ? `ws://${host}/v1/browser-bridge/ws`
              : `wss://${host}/v1/browser-bridge/ws`;
        const returnedState = state.ticketMode === 'wrong-state' ? 'wrong' : parsed.searchParams.get('state') || '';
        const ticketPart = state.ticketMode === 'missing-ticket' ? '' : `&ticket=${ticket}`;
        res.statusCode = 302;
        res.setHeader('Location', `/browser-connect#state=${encodeURIComponent(returnedState)}${ticketPart}&relay=${encodeURIComponent(relay)}`);
        res.end();
      } else if (req.url === '/login') {
        res.setHeader('Set-Cookie', 'session=teacher; Secure; HttpOnly; SameSite=None');
        res.end('<title>Login</title>');
      } else {
        const body = contents.get(decodeURI(req.url));
        res.statusCode = body === undefined ? 404 : 200;
        res.end(body);
      }
    };
    const secure = https({
      key: readFileSync(join(process.env.EXT_TEST_TLS_DIR!, 'key.pem')),
      cert: readFileSync(join(process.env.EXT_TEST_TLS_DIR!, 'cert.pem')),
    }, handler);
    const local = http(handler);
    const wss = new WebSocketServer({ noServer: true });
    for (const server of [secure, local]) server.on('upgrade', (req, socket, head) => {
      const url = new URL(req.url!, 'http://localhost');
      const ticket = url.searchParams.get('ticket')!;
      if (url.pathname === '/v1/browser-bridge/ws') {
        state.upgrades++;
        if (!tickets.delete(ticket)) { socket.end('HTTP/1.1 401 Unauthorized\r\n\r\n'); return; }
      }
      wss.handleUpgrade(req, socket, head, ws => {
        if (url.pathname !== '/client') {
          sockets.set(ticket || 'upstream', ws);
          if (!ticket) wss.emit('peer', url.searchParams.get('version') === '2' ? new RelayPeer(ws) : new CDPPeer(ws));
          return;
        }
        const extension = sockets.get(ticket)!;
        ws.on('message', data => extension.send(data.toString()));
        extension.on('message', data => ws.send(data.toString()));
        extension.on('close', () => ws.close());
        ws.on('close', () => extension.close());
      });
    });
    await Promise.all([new Promise<void>(r => secure.listen(0, '127.0.0.1', r)), new Promise<void>(r => local.listen(0, '127.0.0.1', r))]);
    const port = (secure.address() as any).port;
    const prefix = `http://127.0.0.1:${(local.address() as any).port}`;
    const origin = `https://service.test:${port}`;
    const profile = await mkdtemp(resolve(tmpdir(), 'extension-profile-'));
    const context = await chromium.launchPersistentContext(profile, {
      channel: 'chromium', headless: false,
      args: [`--disable-extensions-except=${resolve('dist')}`, `--load-extension=${resolve('dist')}`,
        '--ignore-certificate-errors', '--no-proxy-server', '--host-resolver-rules=MAP service.test 127.0.0.1'],
    });
    const worker = context.serviceWorkers()[0] || await context.waitForEvent('serviceworker');
    extensionId = new URL(worker.url()).hostname;
    const manage = await context.newPage();
    await manage.goto(`chrome-extension://${extensionId}/manage.html`);
    const server = { PREFIX: prefix, PORT: (local.address() as any).port, setContent: (path: string, body: string) => contents.set(path, body) };
    await use({ context, manage, worker, server, origin, prefix, state, sockets, wss, expire: () => tickets.clear() });
    await context.close();
    await rm(profile, { recursive: true });
    for (const ws of wss.clients) ws.terminate();
    await Promise.all([new Promise(r => secure.close(r)), new Promise(r => local.close(r))]);
    wss.close();
  },
  user: async ({ env }, use) => { await use(new User(env.context, env.server)); },
  connect: async ({ env, user }, use) => {
    await use(async (name: string, pick: Pick = {}, version = 3) => {
      const connected = new Promise(resolve => env.wss.once('peer', resolve));
      const page = await env.context.newPage();
      const query = new URLSearchParams({ mcpRelayUrl: env.prefix.replace('http:', 'ws:') + '/upstream?version=' + version, protocolVersion: String(version), client: JSON.stringify({ name }), tabGroupTitle: 'Playwright · ' + name });
      await page.goto(`chrome-extension://${extensionId}/connect.html?${query}`);
      await user.allow(page, pick);
      return await connected;
    });
  },
  connectCDP: async ({ connect }, use) => { await use((name: string) => connect(name)); },
  connectRelay: async ({ connect }, use) => {
    await use(async (name: string) => {
      const client = await connect(name, {}, 2);
      await expect.poll(() => client.eventNames()).toContain('extension.initialized');
      return client;
    });
  },
});
