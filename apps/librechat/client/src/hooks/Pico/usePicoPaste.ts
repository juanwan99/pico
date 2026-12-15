import { useCallback, useEffect } from 'react';
import type { useToastContext } from '@librechat/client';
import { EToolResources, isAssistantsEndpoint } from 'librechat-data-provider';
import type { useLocalize } from '~/hooks';
import {
  forceResize,
  insertTextAtCursor,
  resolveUploadRoute,
  captureClipboardFiles,
  clipboardPlainText,
} from '~/utils';

export type UsePicoPasteParams = {
  textAreaRef: React.RefObject<HTMLTextAreaElement>;
  conversationEndpoint?: string | null;
  uploadsDisabled: boolean;
  setFilesLoading: React.Dispatch<React.SetStateAction<boolean>>;
  getUploadOptions: (files: File[]) => (EToolResources | undefined)[];
  routeFiles: (files: File[], toolResource?: EToolResources) => void;
  openModal: (files: File[]) => void;
  showToast: ReturnType<typeof useToastContext>['showToast'];
  localize: ReturnType<typeof useLocalize>;
};

export function usePicoPaste({
  textAreaRef,
  conversationEndpoint,
  uploadsDisabled,
  setFilesLoading,
  getUploadOptions,
  routeFiles,
  openModal,
  showToast,
  localize,
}: UsePicoPasteParams) {
  const handlePaste = useCallback(
    (e: React.ClipboardEvent<HTMLTextAreaElement> | ClipboardEvent) => {
      if (e.defaultPrevented) {
        return;
      }
      const textArea = textAreaRef.current;
      if (!textArea) {
        return;
      }

      const clipboardData = e.clipboardData as DataTransfer | undefined;
      const pastedFiles = captureClipboardFiles(clipboardData, () => {
        e.preventDefault();
        const native = 'nativeEvent' in e ? e.nativeEvent : e;
        native.stopImmediatePropagation?.();
      });
      if (pastedFiles && pastedFiles.length > 0) {
        setFilesLoading(true);
        const timestampedFiles: File[] = [];
        for (const file of pastedFiles) {
          const newFile = new File([file], `clipboard_${+new Date()}_${file.name}`, {
            type: file.type,
          });
          timestampedFiles.push(newFile);
        }

        if (uploadsDisabled) {
          showToast({ message: localize('com_ui_attach_error_disabled'), status: 'error' });
          setFilesLoading(false);
          return;
        }

        /** Assistants use their own upload path; bypass option resolution like drag-and-drop does */
        if (isAssistantsEndpoint(conversationEndpoint)) {
          routeFiles(timestampedFiles);
          return;
        }

        const options = getUploadOptions(timestampedFiles);
        const decision = resolveUploadRoute(timestampedFiles, options);
        if (decision.kind === 'reject') {
          showToast({ message: localize('com_error_files_unsupported'), status: 'error' });
          setFilesLoading(false);
          return;
        }
        if (decision.kind === 'route') {
          routeFiles(timestampedFiles, decision.toolResource);
          if (decision.toolResource === EToolResources.context) {
            showToast({ message: localize('com_ui_file_attached_as_text'), status: 'info' });
          }
          return;
        }
        setFilesLoading(false);
        openModal(timestampedFiles);
        return;
      }
      if (pastedFiles) {
        return;
      }
      const text = clipboardPlainText(clipboardData);
      if (text) {
        insertTextAtCursor(textArea, text);
        forceResize(textArea);
      }
    },
    [
      localize,
      showToast,
      openModal,
      routeFiles,
      conversationEndpoint,
      textAreaRef,
      uploadsDisabled,
      setFilesLoading,
      getUploadOptions,
    ],
  );

  useEffect(() => {
    const onPasteCapture = (ev: ClipboardEvent) => {
      const el = textAreaRef.current;
      if (!el) {
        return;
      }
      const target = ev.target as Node | null;
      if (target !== el && !(target && el.contains(target))) {
        return;
      }
      handlePaste(ev);
    };
    document.addEventListener('paste', onPasteCapture, true);
    return () => document.removeEventListener('paste', onPasteCapture, true);
  }, [handlePaste, textAreaRef]);

  return handlePaste;
}
