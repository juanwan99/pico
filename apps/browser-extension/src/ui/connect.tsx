// Modified for #1640: configured WSS service; manual selection on every connection.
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


import React, { useCallback, useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Button, ListItem, PageHeader, TabItem } from './tabItem';
import { serviceUrl } from './service';
import * as icons from './icons';

import type { CandidateGroup, Candidates, PageMessage, Selection, SessionOptions } from '../types';

type Status =
  | { type: 'connecting' | 'connected' | 'error', message: string }
  | { type: 'error', versionMismatch: { extensionVersion: string } };

// Version 2 clients send chrome.* commands. Version 3 clients send CDP.
const SUPPORTED_PROTOCOL_VERSIONS = [2, 3];
const params = new URLSearchParams(window.location.search);
const options = sessionOptions();

function sessionOptions(): SessionOptions {
  let clientName = 'unknown';
  try {
    clientName = JSON.parse(params.get('client') || '{}').name || clientName;
  } catch {
  }
  const tabGroup = params.get('tabGroup') === 'false' ? undefined : {
    title: params.get('tabGroupTitle') ?? '助手',
    color: params.get('tabGroupColor') ?? undefined,
  };
  return {
    protocolVersion: requestedProtocolVersion(),
    clientName,
    tabGroup,
    background: params.get('background') === 'true',
    closeTabsOnDisconnect: params.get('closeTabsOnDisconnect') === 'true',
  };
}

async function relayUrlError(relayUrl: string | null): Promise<string | undefined> {
  if (!relayUrl)
    return 'Missing mcpRelayUrl parameter in URL.';
  try {
    const relay = new URL(relayUrl);
    if ((relay.hostname === '127.0.0.1' || relay.hostname === '[::1]') && ['ws:', 'wss:'].includes(relay.protocol))
      return;
    const configured = await serviceUrl();
    if (configured && relay.protocol === 'wss:' && relay.origin === configured.replace(/^https:/, 'wss:'))
      return;
    return '拒绝连接：仅允许本机或已配置服务地址的加密连接。';
  } catch (e) {
    return `Invalid mcpRelayUrl parameter in URL: ${relayUrl}. ${e}`;
  }
}

function requestedProtocolVersion(): number {
  const version = parseInt(params.get('protocolVersion') ?? '', 10);
  return isNaN(version) ? 1 : version;
}

function protocolVersionError(): Status | undefined {
  if (options.protocolVersion > Math.max(...SUPPORTED_PROTOCOL_VERSIONS))
    return { type: 'error', versionMismatch: { extensionVersion: chrome.runtime.getManifest().version } };
  if (options.protocolVersion < Math.min(...SUPPORTED_PROTOCOL_VERSIONS))
    return { type: 'error', message: 'The client uses an unsupported protocol version. Update Playwright MCP or CLI to the latest version.' };
}

const ConnectApp: React.FC = () => {
  const [status, setStatus] = useState<Status | null>(null);
  const [candidates, setCandidates] = useState<Candidates | null>(null);
  const [selection, setSelection] = useState<Selection>({});

  const connect = useCallback(async (selection: Selection) => {
    setCandidates(null);
    const response = await chrome.runtime.sendMessage<PageMessage>({ type: 'connect', options, selection }).catch(e => ({ error: String(e) }));
    if (response?.success)
      setStatus({ type: 'connected', message: `"${options.clientName}" connected.` });
    else
      setStatus({ type: 'error', message: `连接失败：${response?.error || options.clientName}` });
  }, []);

  useEffect(() => {
    const start = async () => {
      const relayUrl = params.get('mcpRelayUrl');
      const urlError = await relayUrlError(relayUrl);
      if (urlError) {
        setStatus({ type: 'error', message: urlError });
        return;
      }
      const versionError = protocolVersionError();
      if (versionError) {
        setStatus(versionError);
        return;
      }
      setStatus({ type: 'connecting', message: `"${options.clientName}" 请求连接助手。` });
      await chrome.runtime.sendMessage<PageMessage>({ type: 'connectionRequested', mcpRelayUrl: relayUrl! });

      setCandidates(await chrome.runtime.sendMessage<PageMessage>({ type: 'getCandidates' }));
    };
    void start();
    // The service worker holds the pending request and stops after 30s without messages.
    const keepalive = setInterval(() => void chrome.runtime.sendMessage<PageMessage>({ type: 'keepalive' }).catch(() => {}), 20_000);
    return () => clearInterval(keepalive);
  }, [connect]);

  const toggleGroup = (groupId: number) => setSelection(selection.groupId === groupId ? {} : { groupId });
  const toggleTab = (tabId: number) => {
    const tabIds = selection.tabIds ?? [];
    setSelection({ tabIds: tabIds.includes(tabId) ? tabIds.filter(id => id !== tabId) : [...tabIds, tabId] });
  };

  return (
    <div className='page'>
      <PageHeader>
        <a className='page-header-link' href='manage.html' target='_blank' rel='noreferrer'>Manage clients</a>
      </PageHeader>
      <div className='card'>
        {status && <StatusBanner status={status} />}

        {status?.type === 'connecting' && (
          <div className='card-body'>
            <div className='warning-banner'>
              {icons.alert()}
              <div>
                连接后，助手可操作你选中的标签页或标签组，也能读取浏览器配置级的 Cookie。
                每次连接都需要你手动确认。可在管理页断开连接。
              </div>
            </div>

            {candidates && <>
              <div className='muted'>
                Select one tab group or some tabs for the client.
                {options.tabGroup && <> You can drag more tabs into the tab group of the client later.</>}
              </div>
              {candidates.groups.length > 0 && (
                <div>
                  <h2 className='list-title'>Tab groups</h2>
                  <div className='list'>
                    {candidates.groups.map(group => (
                      <GroupItem
                        key={group.id}
                        group={group}
                        checked={selection.groupId === group.id}
                        onClick={() => toggleGroup(group.id)}
                      />
                    ))}
                  </div>
                </div>
              )}
              {candidates.tabs.length > 0 && (
                <div>
                  <h2 className='list-title'>Tabs</h2>
                  <div className='list'>
                    {candidates.tabs.map(tab => (
                      <TabItem
                        key={tab.id}
                        tab={tab}
                        checked={!!selection.tabIds?.includes(tab.id!)}
                        onClick={() => toggleTab(tab.id!)}
                      />
                    ))}
                  </div>
                </div>
              )}
            </>}
          </div>
        )}

        {candidates && (
          <div className='card-footer'>
            <div className='muted'>{selectionSummary(selection)}</div>
            <Button variant='primary' onClick={() => connect(selection)}>Allow</Button>
          </div>
        )}
      </div>
    </div>
  );
};

function selectionSummary(selection: Selection): string {
  if (selection.groupId !== undefined)
    return '1 tab group selected.';
  const count = selection.tabIds?.length ?? 0;
  if (count)
    return count === 1 ? '1 tab selected.' : `${count} tabs selected.`;
  return 'Nothing selected. The client gets a new blank tab.';
}

// The colors that Chrome uses for tab groups.
const GROUP_COLORS: Record<string, string> = {
  grey: '#5f6368',
  blue: '#1a73e8',
  red: '#d93025',
  yellow: '#f9ab00',
  green: '#188038',
  pink: '#d01884',
  purple: '#a142f4',
  cyan: '#007b83',
  orange: '#fa903e',
};

const GroupItem: React.FC<{ group: CandidateGroup, checked: boolean, onClick: () => void }> = ({ group, checked, onClick }) => {
  return (
    <ListItem
      icon={<span className='tab-favicon group-dot' style={{ backgroundColor: GROUP_COLORS[group.color] }} />}
      title={group.title || 'Unnamed group'}
      subtitle={`Tab group, ${group.tabs.length === 1 ? '1 tab' : `${group.tabs.length} tabs`}`}
      checked={checked}
      onClick={onClick}
    />
  );
};

const VersionMismatchError: React.FC<{ extensionVersion: string }> = ({ extensionVersion }) => {
  const readmeUrl = 'https://github.com/microsoft/playwright/blob/main/packages/extension/README.md';
  const chromeWebStoreUrl = 'https://chromewebstore.google.com/detail/playwright-extension/mmlmfjhmonkocbjadbfplnigmagldckm';
  return (
    <div>
      Playwright client trying to connect requires newer extension version (current version: {extensionVersion}).{' '}
      Update <a href={chromeWebStoreUrl} target='_blank' rel='noopener noreferrer'>Playwright Extension</a> from the Chrome Web Store to the latest version.{' '}
      See <a href={readmeUrl} target='_blank' rel='noopener noreferrer'>installation instructions</a> for more details.
    </div>
  );
};

const StatusBanner: React.FC<{ status: Status }> = ({ status }) => {
  return (
    <div className={`status-banner ${status.type}`}>
      {status.type === 'connected' && icons.check()}
      {status.type === 'error' && icons.cross()}
      {'versionMismatch' in status ? (
        <VersionMismatchError extensionVersion={status.versionMismatch.extensionVersion} />
      ) : (
        <div>{status.message}</div>
      )}
    </div>
  );
};

const container = document.getElementById('root');
if (container)
  createRoot(container).render(<ConnectApp />);
