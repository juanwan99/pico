import type { EToolResources } from 'librechat-data-provider';

export type UploadRouteDecision =
  | { kind: 'reject' }
  | { kind: 'route'; toolResource: EToolResources | undefined }
  | { kind: 'ask' };

/**
 * Pico chat: one destination — this-turn message attach (AI use).
 * Images and documents share the paperclip; no LibreChat cabinet menu.
 */
export const resolveUploadRoute = (
  fileList: File[],
  options: (EToolResources | undefined)[],
): UploadRouteDecision => {
  if (fileList.length === 0 || options.length === 0) {
    return { kind: 'reject' };
  }
  return { kind: 'route', toolResource: undefined };
};
