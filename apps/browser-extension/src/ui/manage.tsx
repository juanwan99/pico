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
import { serviceUrl } from './service';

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
    try {
      const service = new URL(await serviceUrl());
      const response = await fetch(new URL('/v1/browser-bridge/ticket', service), {
        method: 'POST', credentials: 'include',
      });
      if (response.status === 401) {
        await chrome.tabs.create({ url: new URL('/login', service).href });
        throw new Error('请先登录服务，再回来点连接。');
      }
      if (!response.ok)
        throw new Error(`取连接票失败（${response.status}）。`);
      const { ticket } = await response.json();
      const relay = new URL('/v1/browser-bridge/ws', service);
      relay.protocol = 'wss:';
      relay.searchParams.set('ticket', ticket);
      const url = new URL(chrome.runtime.getURL('connect.html'));
      url.search = new URLSearchParams({ mcpRelayUrl: relay.href, protocolVersion: '3', tabGroupTitle: '助手', client: JSON.stringify({ name: '助手' }) }).toString();
      await chrome.tabs.create({ url: url.href });
    } catch (error) {
      setMessage(String(error));
    } finally {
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
