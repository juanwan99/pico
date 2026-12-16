import { createContext, useContext, useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { useToastContext } from '@librechat/client';
import { useWatch } from 'react-hook-form';
import debounce from 'lodash/debounce';
import { SetterOrUpdater, useRecoilValue } from 'recoil';
import { LocalStorageKeys, Constants } from 'librechat-data-provider';
import type { TFile } from 'librechat-data-provider';
import type { ExtendedFile } from '~/common';
import { clearAllDrafts, clearDraft, encodeBase64, getDraft, setDraft } from '~/utils';
import { peekPendingConvoId } from '~/utils/picoPendingConvo';
import { getMessagesConversationId } from '~/hooks/Chat/cache';
import { useChatContext, useChatFormContext } from '~/Providers';
import { useGetFiles } from '~/data-provider';
import store from '~/store';

// Only the task-bar submit leaves the composer's draft in place across the stream.
export const ContinueDraftContext = createContext<React.MutableRefObject<string | null> | null>(null);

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
   *  PENDING_CONVO redirect. Set while an `ask_user_question` pause turns the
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
  const { control, getValues, setValue } = useChatFormContext();
  const empty = useWatch({ control, name: 'text' }) === '';
  const { getMessages } = useChatContext();
  const { showToast } = useToastContext();
  const toast = useRef(showToast);
  toast.current = showToast;
  const continueDraft = useContext(ContinueDraftContext);
  const keepingDraft = Boolean(_conversationId && continueDraft?.current === _conversationId);
  const saveDrafts = useRecoilValue<boolean>(store.saveDrafts);
  // A navigation can change the conversation before the old stream flag clears.
  // Only the new-chat cache can identify the destination of a first submission.
  const previousChat = useRef(_conversationId);
  const pendingOwner = useRef<string | null | undefined>(null);
  const sameOwner =
    pendingOwner.current === _conversationId ||
    (pendingOwner.current === Constants.NEW_CONVO &&
      getMessagesConversationId(getMessages(Constants.NEW_CONVO) ?? []) === _conversationId);
  const usePending = isSubmitting && (!pendingOwner.current || sameOwner);
  // localStorage is shared across tabs. Never read an unowned PENDING draft.
  const owner = _conversationId === Constants.NEW_CONVO ? peekPendingConvoId() : _conversationId;
  const conversationId = draftId ?? (usePending && owner
    ? `${Constants.PENDING_CONVO}:${owner}`
    : _conversationId);

  useEffect(() => {
    if (!saveDrafts && previousChat.current !== _conversationId && !sameOwner) {
      setValue('text', '');
      setFiles(new Map());
    }
    previousChat.current = _conversationId;
    if (!isSubmitting) {
      pendingOwner.current = null;
    } else if (usePending) {
      pendingOwner.current = _conversationId;
    }
    if (continueDraft && (!isSubmitting || !keepingDraft)) {
      continueDraft.current = null;
    }
  }, [
    continueDraft, isSubmitting, keepingDraft, usePending, _conversationId,
    saveDrafts, sameOwner, setFiles, setValue,
  ]);

  const [currentConversationId, setCurrentConversationId] = useState<string | null>(null);
  const { data: fileList } = useGetFiles<TFile[]>();
  // History and the running stream can both arrive before the files query on reload.
  const [restoringIds, setRestoringIds] = useState<string[]>([]);
  const fileIds = useMemo(() => [...restoringIds, ...files.keys()], [restoringIds, files]);

  useEffect(() => {
    if (!saveDrafts || currentConversationId !== conversationId || !fileList || !restoringIds.length) {
      return;
    }
    // Retrieve files stored in localStorage from files in fileList and set them to `setFiles`
    // If a file is found with `temp_file_id`, use `temp_file_id` as a key in `setFiles`
    restoringIds.forEach((fileId) => {
      const fileData = fileList.find((f) => f.file_id === fileId);
      const tempFileData = fileList.find((f) => f.temp_file_id === fileId);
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
    setRestoringIds([]);
  }, [saveDrafts, currentConversationId, conversationId, fileList, restoringIds, setFiles]);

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
      // Save the draft of the current conversation before switching
      if (textAreaRef.current.value === '' || textAreaRef.current.value.length === 1) {
        clearDraft(id);
      } else {
        setDraft({ id, value: textAreaRef.current.value });
      }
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
    const saveLatest = () =>
      setDraft({ id: conversationId, value: textAreaRef?.current?.value ?? '' });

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
  }, [conversationId, saveDrafts, textAreaRef]);

  const saveComposerText = useCallback((id: string) => {
    const value = getValues('text');
    if (value.length === 1) {
      localStorage.setItem(LocalStorageKeys.TEXT_DRAFT + id, encodeBase64(value));
    } else {
      setDraft({ id, value });
    }
  }, [getValues]);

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

    // On continue seed the same scoped draft that a resumed stream will read.
    const enteringContinue =
      keepingDraft && usePending && !draftId && currentConversationId === _conversationId;
    // When the first turn gets its id or a stream ends, keep the live composer
    // (including any programmatic reset) only for the same conversation.
    const keepComposer = sameOwner && !draftId &&
      currentConversationId?.startsWith(`${Constants.PENDING_CONVO}:`);
    try {
      if (keepComposer) {
        saveComposerText(conversationId);
        clearAllDrafts(currentConversationId);
      } else if (currentConversationId && !enteringContinue) {
        saveText(currentConversationId);
      }
    } catch (error) {
      console.error(error);
      toast.current({ message: '草稿保存失败', status: 'error' });
    }

    // An outgoing save failure must not leave that draft in the destination chat.
    if (!keepComposer && !enteringContinue) {
      setFiles(new Map());
      restoreText(conversationId);
      setRestoringIds(JSON.parse(
        localStorage.getItem(LocalStorageKeys.FILES_DRAFT + conversationId) || '[]',
      ));
    }
    setCurrentConversationId(conversationId);
  }, [
    currentConversationId,
    conversationId,
    sameOwner,
    keepingDraft,
    usePending,
    _conversationId,
    draftId,
    saveComposerText,
    restoreText,
    saveDrafts,
    saveText,
    setFiles,
  ]);

  useEffect(() => {
    // This useEffect is responsible for saving or removing the current conversation's file drafts
    // in localStorage whenever the file attachments change.
    // It ensures that the file drafts are kept up-to-date and can be restored
    // when the conversation is revisited.

    if (
      !saveDrafts ||
      conversationId == null ||
      conversationId === '' ||
      currentConversationId !== conversationId
    ) {
      return;
    }

    try {
      if (keepingDraft && !draftId) {
        saveComposerText(conversationId);
      } else if (usePending && !draftId && empty && textAreaRef?.current?.value === '') {
        // Queue/steer resets the form without a DOM input event.
        setDraft({ id: conversationId, value: '' });
      }
      if (fileIds.length === 0) {
        localStorage.removeItem(`${LocalStorageKeys.FILES_DRAFT}${conversationId}`);
      } else {
        localStorage.setItem(
          `${LocalStorageKeys.FILES_DRAFT}${conversationId}`,
          JSON.stringify(fileIds),
        );
      }
    } catch (error) {
      console.error(error);
      toast.current({
        message: keepingDraft && isSubmitting ? '已发送，草稿保存失败' : '草稿保存失败',
        status: 'error',
      });
    }
  }, [
    conversationId, saveDrafts, currentConversationId, fileIds,
    keepingDraft, draftId, isSubmitting, empty, usePending, textAreaRef, saveComposerText,
  ]);
};
