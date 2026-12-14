import { Constants } from 'librechat-data-provider';
import { ensurePendingConvoId } from './picoPendingConvo';

export type PicoUploadFormContext = {
  isConversationUpload: boolean;
  conversationId?: string | null;
  isTemporary: boolean;
  isAssistants: boolean;
  toolResource?: string | null;
};

/**
 * Apply Pico upload FormData rules:
 * 1. Lazily generate/reuse a pending_* conversationId on /c/new non-temporary uploads.
 * 2. Mark non-assistant uploads without an explicit tool_resource as message_file='true'
 *    (Pico paperclip has no LibreChat destination menu).
 */
export function applyPicoUploadForm(formData: FormData, ctx: PicoUploadFormContext): void {
  if (
    ctx.isConversationUpload &&
    ctx.conversationId === Constants.NEW_CONVO &&
    !ctx.isTemporary &&
    formData.get('conversationId') == null
  ) {
    formData.append('conversationId', ensurePendingConvoId());
  }

  if (!ctx.isAssistants && ctx.toolResource == null && formData.get('message_file') == null) {
    formData.append('message_file', 'true');
  }
}

/**
 * Agent uploads carrying message_file='true' are chat attachments whose progress
 * chips still need updateFileById; only non-message agent uploads short-circuit.
 */
export function shouldShortCircuitAgentUpload(agentId: string, formData?: FormData): boolean {
  return Boolean(agentId) && formData?.get?.('message_file') !== 'true';
}
