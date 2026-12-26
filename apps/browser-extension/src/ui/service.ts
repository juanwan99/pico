// #1640: shared service setting; no deployment address in source.
/// <reference types="vite/client" />
export async function serviceUrl(): Promise<string> {
  const { serviceUrl = import.meta.env.VITE_BROWSER_SERVICE_URL || '' } = await chrome.storage.local.get('serviceUrl');
  return serviceUrl ? new URL(serviceUrl).origin : '';
}

export function validRelay(raw: string, service: URL): boolean {
  try {
    const relay = new URL(raw);
    const loopbackHosts = ['localhost', '127.0.0.1', '[::1]'];
    const relayLoopback = loopbackHosts.includes(relay.hostname);
    if (relayLoopback && ['ws:', 'wss:'].includes(relay.protocol)) return true;
    const serviceLoopback = loopbackHosts.includes(service.hostname);
    const sameHost = relay.hostname === service.hostname || relay.hostname.endsWith(`.${service.hostname}`);
    const protocolOk = serviceLoopback ? ['ws:', 'wss:'].includes(relay.protocol) : relay.protocol === 'wss:';
    return sameHost && protocolOk;
  } catch {
    return false;
  }
}
