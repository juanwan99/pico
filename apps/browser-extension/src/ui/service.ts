// #1640: shared service setting; no deployment address in source.
/// <reference types="vite/client" />
export async function serviceUrl(): Promise<string> {
  const { serviceUrl = import.meta.env.VITE_BROWSER_SERVICE_URL || '' } = await chrome.storage.local.get('serviceUrl');
  return serviceUrl ? new URL(serviceUrl).origin : '';
}
