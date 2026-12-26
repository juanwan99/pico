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
    return '缺少中转地址。';
  try {
    const relay = new URL(relayUrl);
    const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(relay.hostname);
    const configured = await serviceUrl();
    if (configured) {
      const service = new URL(configured);
      const sameHost = relay.hostname === service.hostname || relay.hostname.endsWith(`.${service.hostname}`);
      const protocolOk = relay.protocol === 'wss:' || (loopback && relay.protocol === 'ws:');
      if (sameHost && protocolOk && (loopback || relay.port === service.port || (!relay.port && !service.port))) return;
    }
    return '拒绝连接：仅允许本机或已配置服务地址的加密连接。';
  } catch (e) {
    return `中转地址无效：${String(e)}`;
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
    return { type: 'error', message: '连接协议版本不受支持，请更新连接端。' };
}

const ConnectApp: React.FC = () => {
  const [status, setStatus] = useState<Status | null>(null);
  const [candidates, setCandidates] = useState<Candidates | null>(null);
  const [selection, setSelection] = useState<Selection>({});

  const connect = useCallback(async (selection: Selection) => {
    setCandidates(null);
    const response = await chrome.runtime.sendMessage<PageMessage>({ type: 'connect', options, selection }).catch(e => ({ error: String(e) }));
    if (response?.success)
      setStatus({ type: 'connected', message: `“${options.clientName}”已连接。` });
    else
      setStatus({ type: 'error', message: `连接失败：${response?.error || options.clientName}` });
  }, []);

  useEffect(() => {
    const start = async () => {
      history.replaceState(null, '', chrome.runtime.getURL('connect.html'));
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
        <a className='page-header-link' href='manage.html' target='_blank' rel='noreferrer'>管理连接</a>
      </PageHeader>
      <div className='card'>
        {status && <StatusBanner status={status} />}

        {status?.type === 'connecting' && (
          <div className='card-body'>
            <div className='warning-banner'>
              {icons.alert()}
              <div>
                连接后，助手可操作你选中的标签页或标签组，也能读取浏览器配置级的登录信息。
                每次连接都需要你手动确认。可在管理页断开连接。
              </div>
            </div>

            {candidates && <>
              <div className='muted'>
                请选择一个标签组或若干标签。
                {options.tabGroup && <> 之后也可以把更多标签拖入该连接的标签组。</>}
              </div>
              {candidates.groups.length > 0 && (
                <div>
                  <h2 className='list-title'>标签组</h2>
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
                  <h2 className='list-title'>标签页</h2>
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
            <Button variant='primary' onClick={() => connect(selection)}>允许连接</Button>
          </div>
        )}
      </div>
    </div>
  );
};

function selectionSummary(selection: Selection): string {
  if (selection.groupId !== undefined)
    return '已选择 1 个标签组。';
  const count = selection.tabIds?.length ?? 0;
  if (count)
    return count === 1 ? '已选择 1 个标签页。' : `已选择 ${count} 个标签页。`;
  return '未选择标签，连接端会得到一个空白标签页。';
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
      title={group.title || '未命名标签组'}
      subtitle={`标签组，${group.tabs.length === 1 ? '1 个标签页' : `${group.tabs.length} 个标签页`}`}
      checked={checked}
      onClick={onClick}
    />
  );
};

const VersionMismatchError: React.FC<{ extensionVersion: string }> = ({ extensionVersion }) => {
  return <div>连接端需要更新扩展版本（当前版本：{extensionVersion}）。</div>;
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
