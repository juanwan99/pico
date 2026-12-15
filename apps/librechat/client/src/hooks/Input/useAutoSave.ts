import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import debounce from 'lodash/debounce';
import { useToastContext } from '@librechat/client';
import { SetterOrUpdater, useRecoilValue } from 'recoil';
import { LocalStorageKeys, Constants } from 'librechat-data-provider';
import type { TFile } from 'librechat-data-provider';
import type { ExtendedFile } from '~/common';
import { clearAllDrafts, encodeBase64, getDraft, isAskAnswerDraftId, setDraft } from '~/utils';
import { ensurePendingConvoId } from '~/utils/picoPendingConvo';
import { useChatFormContext } from '~/Providers';
import { useGetFiles } from '~/data-provider';
import store from '~/store';

// LibreChat's setDraft discards one-character values. A single Chinese
// character can be the entire unsent message.
function saveDraftText(id: string, value: string) {
  if (value.length === 1) {
    localStorage.setItem(LocalStorageKeys.TEXT_DRAFT + id, encodeBase64(value));
  } else {
    setDraft({ id, value });
  }
}

export const useAutoSave = ({
  isSubmitting,
  conversationId: _conversationId,
  draftId,
  textAreaRef,
  setFiles,
  files,
}: {
  isSubmitting?: boolean;
  conversationId?: string | null;
  /** Explicit draft-key override — wins over the conversation id AND the
   *  temporary first-send key. Set while an `ask_user_question` pause turns the
   *  composer into the answer box: the answer phase drafts under its own key,
   *  and the key change itself drives the save/restore swap below, so the
   *  conversation draft is stashed on entry and restored when the question
   *  resolves. */
  draftId?: string | null;
  textAreaRef?: React.RefObject<HTMLTextAreaElement>;
  files: Map<string, ExtendedFile>;
  setFiles: SetterOrUpdater<Map<string, ExtendedFile>>;
}) => {
  // setting for auto-save
  const { getValues, setValue } = useChatFormContext();
  const { showToast } = useToastContext();
  // Opening a toast changes the provider callback. It must not trigger another save.
  const toast = useRef(showToast);
  toast.current = showToast;
  const saveDrafts = useRecoilValue<boolean>(store.saveDrafts);
  // Keep a conversation's draft key throughout its stream. Only a first send lacks a real key.
  const conversationId = useMemo(
    () => draftId ?? (
      saveDrafts && isSubmitting && _conversationId === Constants.NEW_CONVO
        ? ensurePendingConvoId()
        : _conversationId
    ),
    [_conversationId, draftId, isSubmitting, saveDrafts],
  );

  const [currentConversationId, setCurrentConversationId] = useState<string | null>(null);
  const fileIds = useMemo(() => Array.from(files.keys()), [files]);
  const { data: fileList } = useGetFiles<TFile[]>();

  const restoreFiles = useCallback(
    (id: string) => {
      const filesDraft = JSON.parse(
        (localStorage.getItem(`${LocalStorageKeys.FILES_DRAFT}${id}`) ?? '') || '[]',
      ) as string[];

      if (filesDraft.length === 0) {
        setFiles(new Map());
        return;
      }

      // Retrieve files stored in localStorage from files in fileList and set them to `setFiles`
      // If a file is found with `temp_file_id`, use `temp_file_id` as a key in `setFiles`
      filesDraft.forEach((fileId) => {
        const fileData = fileList?.find((f) => f.file_id === fileId);
        const tempFileData = fileList?.find((f) => f.temp_file_id === fileId);
        const { fileToRecover, fileIdToRecover } = fileData
          ? { fileToRecover: fileData, fileIdToRecover: fileId }
          : {
              fileToRecover: tempFileData,
              fileIdToRecover: (tempFileData?.temp_file_id ?? '') || fileId,
            };

        if (fileToRecover) {
          setFiles((currentFiles) => {
            const updatedFiles = new Map(currentFiles);
            updatedFiles.set(fileIdToRecover, {
              ...fileToRecover,
              progress: 1,
              attached: true,
              size: fileToRecover.bytes,
            });
            return updatedFiles;
          });
        }
      });
    },
    [fileList, setFiles],
  );

  const restoreText = useCallback(
    (id: string) => {
      setValue('text', getDraft(id) ?? '');
    },
    [setValue],
  );

  const saveText = useCallback(
    (id: string) => {
      if (!textAreaRef?.current) {
        return;
      }
      saveDraftText(id, textAreaRef.current.value);
    },
    [textAreaRef],
  );

  useEffect(() => {
    // This useEffect is responsible for setting up and cleaning up the auto-save functionality
    // for the text area input. It saves the text to localStorage with a debounce to prevent
    // excessive writes.
    if (!saveDrafts || conversationId == null || conversationId === '') {
      return;
    }

    /** Saves the composer's value AT FLUSH TIME rather than the value captured
     *  when the event fired. A during-run steer/queue consumes the text and
     *  clears the composer programmatically, so a write still in flight would
     *  otherwise land after the submit and restore the just-sent text. */
    const saveLatest = () => saveText(conversationId);

    /** Use shorter debounce for saving text (25ms) to capture rapid typing */
    const handleInputFast = debounce(saveLatest, 25);

    /** Use longer debounce for clearing empty values (850ms) to prevent accidental draft loss */
    const handleInputSlow = debounce(saveLatest, 850);

    const eventListener = (e: Event) => {
      const target = e.target as HTMLTextAreaElement;
      const value = target.value;

      /** Cancel any pending operations to avoid conflicts */
      handleInputFast.cancel();
      handleInputSlow.cancel();

      /** If empty, use long delay to prevent accidental clearing
       * Otherwise use short delay to capture rapid typing */
      if (value === '') {
        handleInputSlow();
      } else {
        handleInputFast();
      }
    };

    const textArea = textAreaRef?.current;
    if (textArea) {
      textArea.addEventListener('input', eventListener);
    }

    return () => {
      if (textArea) {
        textArea.removeEventListener('input', eventListener);
      }
      handleInputFast.cancel();
      handleInputSlow.cancel();
    };
  }, [conversationId, saveDrafts, saveText, textAreaRef]);

  useEffect(() => {
    // This useEffect is responsible for saving the current conversation's draft and
    // restoring the new conversation's draft when switching between conversations.
    // It handles both text and file drafts, ensuring that the user's input is preserved
    // across different conversations.

    if (!saveDrafts || conversationId == null || conversationId === '') {
      return;
    }
    if (conversationId === currentConversationId) {
      return;
    }

    try {
      if (
        currentConversationId?.startsWith('pending_') &&
        !isAskAnswerDraftId(conversationId) &&
        conversationId !== Constants.NEW_CONVO
      ) {
        // Treat text and attachments as one draft. A newly assigned id can
        // already have a draft of its own in another tab.
        const textKey = LocalStorageKeys.TEXT_DRAFT + conversationId;
        const filesKey = LocalStorageKeys.FILES_DRAFT + conversationId;
        if (!getDraft(conversationId) && !localStorage.getItem(filesKey)) {
          const liveText = textAreaRef?.current?.value ?? '';
          if (liveText || fileIds.length) {
            saveDraftText(conversationId, liveText);
            clearAllDrafts(currentConversationId);
            setCurrentConversationId(conversationId);
            return;
          }
          const text = localStorage.getItem(LocalStorageKeys.TEXT_DRAFT + currentConversationId);
          const attachments = localStorage.getItem(
            LocalStorageKeys.FILES_DRAFT + currentConversationId,
          );
          if (text) {
            localStorage.setItem(textKey, text);
          }
          if (attachments) {
            localStorage.setItem(filesKey, attachments);
          }
          clearAllDrafts(currentConversationId);
        }
      } else if (currentConversationId) {
        saveText(currentConversationId);
      }
    } catch (error) {
      console.error(error);
      toast.current({ message: '草稿保存失败', status: 'error' });
    }

    // Saving the outgoing draft must never prevent a composer swap.
    setFiles(new Map());
    restoreText(conversationId);
    restoreFiles(conversationId);
    setCurrentConversationId(conversationId);
  }, [
    currentConversationId,
    conversationId,
    fileIds,
    restoreFiles,
    textAreaRef,
    restoreText,
    saveDrafts,
    saveText,
    setFiles,
  ]);

  const previousSubmitting = useRef(isSubmitting);
  useEffect(() => {
    const streamChanged = previousSubmitting.current !== isSubmitting;
    previousSubmitting.current = isSubmitting;
    if (!saveDrafts || !conversationId || currentConversationId !== conversationId) {
      return;
    }

    try {
      // submitMessage resets the form without an input event. SSE clears
      // storage before ending. Keep the live composer through both changes.
      if (streamChanged && !draftId) {
        saveDraftText(conversationId, getValues('text'));
      }
      if (fileIds.length === 0) {
        localStorage.removeItem(LocalStorageKeys.FILES_DRAFT + conversationId);
      } else {
        localStorage.setItem(LocalStorageKeys.FILES_DRAFT + conversationId, JSON.stringify(fileIds));
      }
    } catch (error) {
      console.error(error);
      toast.current({
        message: streamChanged && isSubmitting ? '已发送，草稿保存失败' : '草稿保存失败',
        status: 'error',
      });
    }
  }, [conversationId, currentConversationId, draftId, fileIds, getValues, isSubmitting, saveDrafts]);
};
