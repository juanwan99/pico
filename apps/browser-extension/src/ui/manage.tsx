// Modified for #1640: service setting, one-time ticket connection, no token bypass UI.
/**
 * Copyright (c) Microsoft Corporation.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import React, { useState, useEffect } from 'react';
import { createRoot } from 'react-dom/client';
import { Button, PageHeader, TabItem } from './tabItem';
import { serviceUrl, validRelay } from './service';

import type { PageMessage, SessionStatus } from '../types';

type Connection = {
  id: number;
  clientName: string;
  tabs: chrome.tabs.Tab[];
};

const ManageApp: React.FC = () => {
  const [connections, setConnections] = useState<Connection[]>([]);
  const [address, setAddress] = useState('');
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);

  const save = async () => {
    try {
      const service = new URL(address);
      if (service.protocol !== 'https:')
        throw new Error('服务地址须使用 HTTPS。');
      await chrome.storage.local.set({ serviceUrl: service.origin });
      setAddress(service.origin);
      setMessage('服务地址已保存。');
    } catch (error) {
      setMessage(String(error));
    }
  };

  const connect = async () => {
    setBusy(true);
    setMessage('');
    let ticketTabId: number | undefined;
    let cleanupTicketListeners = () => {};
    try {
      const service = new URL(address.trim());
      if (service.protocol !== 'https:')
        throw new Error('服务地址须使用 HTTPS。');
      await chrome.storage.local.set({ serviceUrl: service.origin });
      setAddress(service.origin);
      const stateBytes = crypto.getRandomValues(new Uint8Array(16));
      const state = Array.from(stateBytes, byte => byte.toString(16).padStart(2, '0')).join('');
      let inspectTicketUrl: ((rawUrl: string) => void) | undefined;
      const returnedPromise = new Promise<{ ticket: string, relay?: string }>((resolve, reject) => {
        let done = false;
        const cleanup = () => {
          chrome.tabs.onUpdated.removeListener(updated);
          chrome.tabs.onRemoved.removeListener(removed);
        };
        cleanupTicketListeners = cleanup;
        const finish = (error?: Error, value?: { ticket: string, relay?: string }) => {
          if (done) return;
          done = true;
          cleanup();
          error ? reject(error) : resolve(value!);
        };
        const handleUrl = (rawUrl: string) => {
          try {
            const url = new URL(rawUrl);
            if (url.origin === service.origin && url.pathname === '/login') {
              ticketTabId = undefined;
              return finish(new Error('请先登录服务，再回来点连接。'));
            }
            if (url.origin !== service.origin || url.pathname !== '/browser-connect' || !url.hash) return;
            const fragment = new URLSearchParams(url.hash.slice(1));
            if (fragment.get('state') !== state) return finish(new Error('签票状态不匹配。'));
            const ticket = (fragment.get('ticket') || '').trim();
            if (!ticket) return finish(new Error('签票页未返回连接票。'));
            const relay = (fragment.get('relay') || '').trim() || undefined;
            if (relay && !validRelay(relay, service)) return finish(new Error('中转地址不符合安全规则。'));
            finish(undefined, { ticket, relay });
          } catch {
            finish(new Error('签票回传地址无效。'));
          }
        };
        inspectTicketUrl = handleUrl;
        const updated = (tabId: number, change: chrome.tabs.OnUpdatedInfo) => {
          if (tabId !== ticketTabId || !change.url) return;
          handleUrl(change.url);
        };
        const removed = (tabId: number) => {
          if (tabId === ticketTabId) finish(new Error('签票页已关闭。'));
        };
        chrome.tabs.onUpdated.addListener(updated);
        chrome.tabs.onRemoved.addListener(removed);
      });
      const ticketTab = await chrome.tabs.create({ url: `${service.origin}/browser-connect?state=${encodeURIComponent(state)}` });
      ticketTabId = ticketTab.id;
      if (ticketTabId === undefined)
        throw new Error('无法打开签票页。');
      const currentTab = await chrome.tabs.get(ticketTabId);
      if (currentTab.url) inspectTicketUrl?.(currentTab.url);
      const returned = await returnedPromise;
      await chrome.tabs.remove(ticketTabId);
      const relay = new URL(returned.relay || (() => {
        const fallback = new URL('/v1/browser-bridge/ws', service);
        fallback.protocol = 'wss:';
        return fallback.href;
      })());
      relay.searchParams.set('ticket', returned.ticket);
      const url = new URL(chrome.runtime.getURL('connect.html'));
      url.search = new URLSearchParams({ mcpRelayUrl: relay.href, protocolVersion: '3', tabGroupTitle: '助手', client: JSON.stringify({ name: '助手' }) }).toString();
      await chrome.tabs.create({ url: url.href });
    } catch (error) {
      if (ticketTabId !== undefined)
        await chrome.tabs.remove(ticketTabId).catch(() => undefined);
      setMessage(String(error));
    } finally {
      cleanupTicketListeners();
      setBusy(false);
    }
  };

  const loadStatus = async () => {
    const response = await chrome.runtime.sendMessage<PageMessage>({ type: 'getStatus' });
    const sessions = response.sessions as SessionStatus[];
    const loaded = await Promise.all(sessions.map(async ({ id, clientName, tabIds }) => {
      const tabs = await Promise.all(tabIds.map(tabId => chrome.tabs.get(tabId).catch(() => undefined)));
      return { id, clientName, tabs: tabs.filter(tab => !!tab) };
    }));
    setConnections(loaded);
  };

  useEffect(() => {
    void serviceUrl().then(setAddress).catch(error => setMessage(String(error)));
    void loadStatus();
    // Each change of a client or of its tabs is also a change of a tab.
    const reload = () => void loadStatus();
    const events = [chrome.tabs.onCreated, chrome.tabs.onUpdated, chrome.tabs.onRemoved];
    for (const event of events)
      event.addListener(reload);
    return () => {
      for (const event of events)
        event.removeListener(reload);
    };
  }, []);

  const openTab = async (tab: chrome.tabs.Tab) => {
    await chrome.tabs.update(tab.id!, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  };

  const disconnect = async (sessionId: number) => {
    await chrome.runtime.sendMessage<PageMessage>({ type: 'disconnect', sessionId });
    await loadStatus();
  };

  return (
    <div className='page'>
      <PageHeader />
      <div className='card card-body'>
        <label>服务地址 <input aria-label='服务地址' type='url' value={address} onChange={event => setAddress(event.target.value)} /></label>
        <Button variant='default' onClick={save}>保存</Button>
        <button className='button primary' disabled={busy || !address} onClick={connect}>连接</button>
        {message && <div role='alert'>{message}</div>}
      </div>
      <h2 className='section-title'>已连接</h2>
      {connections.map(connection => (
        <div className='card connection' key={connection.id}>
          <div className='card-header'>
            <div>
              <h2 className='card-title'>{connection.clientName}</h2>
              <div className='muted'>{connection.tabs.length === 1 ? '1 tab' : `${connection.tabs.length} tabs`}</div>
            </div>
            <Button variant='default' onClick={() => disconnect(connection.id)}>断开</Button>
          </div>
          {connection.tabs.length > 0 && (
            <div className='list'>
              {connection.tabs.map(tab => <TabItem key={tab.id} tab={tab} onClick={() => openTab(tab)} />)}
            </div>
          )}
        </div>
      ))}
      {!connections.length && (
        <div className='card'>
          <div className='status-banner empty'>
            尚未连接。保存服务地址后，点“连接”并选择交给助手的标签页。
          </div>
        </div>
      )}
    </div>
  );
};

// Initialize the React app
const container = document.getElementById('root');
if (container) {
  const root = createRoot(container);
  root.render(<ManageApp />);
}
