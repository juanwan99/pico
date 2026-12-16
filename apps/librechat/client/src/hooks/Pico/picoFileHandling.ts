import { applyPicoUploadForm, shouldShortCircuitAgentUpload } from '~/utils/picoUploadForm';

/** Shared by the composer picker, paste/drop and agent attachments. */
export const picoFileHandling = {
  applyUploadForm: applyPicoUploadForm,
  shouldShortCircuitAgentUpload,
  initialFile: (file: File) => ({ filename: file.name }),
};
