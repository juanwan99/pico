import { useState, useEffect, useLayoutEffect, useCallback, useRef } from 'react';
import axios from 'axios';
import { useToastContext } from '@librechat/client';
import { useWatch } from 'react-hook-form';
import debounce from 'lodash/debounce';
import { SetterOrUpdater, useRecoilValue } from 'recoil';
import { useQueryClient } from '@tanstack/react-query';
import { LocalStorageKeys, Constants, EndpointURLs, MutationKeys } from 'librechat-data-provider';
import type { TFile } from 'librechat-data-provider';
import type { ExtendedFile } from '~/common';
import { encodeBase64, getDraft, isAskAnswerDraftId, setDraft } from '~/utils';
import { hasStreamStartFailed } from '~/utils/messages';
import { getMessagesConversationId } from '~/hooks/Chat/cache';
import { useChatContext, useChatFormContext } from '~/Providers';
import { useGetFiles, useStreamStatus } from '~/data-provider';
import store from '~/store';

function moveFileDraft(from: string, to: string) {
  if (from === to) return;
  try {
    const key = LocalStorageKeys.FILES_DRAFT + from;
    const draft = localStorage.getItem(key);
    if (!draft) return;
    localStorage.setItem(LocalStorageKeys.FILES_DRAFT + to, draft);
    localStorage.removeItem(key);
  } catch (error) {
    console.error(error);
  }
}

function draftFileIds(order: string[], files: Map<string, ExtendedFile>, waiting?: Set<string>) {
  const ids = new Set([...order, ...files.keys()]);
  return [...ids].filter((id) => files.has(id) || waiting?.has(id));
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
  const { getMessages, index } = useChatContext();
  const { showToast } = useToastContext();
  const saveDrafts = useRecoilValue<boolean>(store.saveDrafts);
  const submission = useRecoilValue(store.submissionByIndex(index));
  const runEnd = useRecoilValue(store.runEndByIndex(index));
  // Observe the status fetched by useResumeOnLoad without starting a second request.
  const status = useStreamStatus(_conversationId ?? undefined, false);
  const [currentTextId, setCurrentTextId] = useState<string | null>(null);
  const pendingOwner = useRef<string | null | undefined>(null);
  const sameOwner =
    pendingOwner.current === _conversationId ||
    (pendingOwner.current === Constants.NEW_CONVO &&
      getMessagesConversationId(getMessages(Constants.NEW_CONVO) ?? []) === _conversationId);
  // A reload of /c/new has no submission and cannot reopen the previous first turn.
  const owner = _conversationId === Constants.NEW_CONVO ? submission?.clientRequestId : _conversationId;
  const pendingId = owner ? `${Constants.PENDING_CONVO}:${owner}` : null;
  // Navigation drops isSubmitting too. Only a run-end event settles a live stream.
  // On return, open the scoped draft first, then migrate it if the job ended offline.
  const onPending = pendingId != null && currentTextId === pendingId;
  const ended = sameOwner
    ? runEnd?.conversationId === _conversationId
    : !status.isFetching && status.data?.active === false;
  const reopenPending = saveDrafts && !isSubmitting && pendingId != null && !onPending &&
    currentTextId !== _conversationId &&
    localStorage.getItem(LocalStorageKeys.TEXT_DRAFT + pendingId) != null;
  const usePending = isSubmitting
    ? !pendingOwner.current || sameOwner
    : (onPending && !ended) || reopenPending;
  const textId = draftId ?? (usePending && pendingId ? pendingId : _conversationId);

  useEffect(() => {
    if (!isSubmitting && (!sameOwner || !usePending)) {
      pendingOwner.current = null;
    } else if (isSubmitting && usePending) {
      pendingOwner.current = _conversationId;
    }
  }, [isSubmitting, sameOwner, usePending, _conversationId]);

  const [currentConversationId, setCurrentConversationId] = useState<string | null>(null);
  const wasPending = currentConversationId?.startsWith(`${Constants.PENDING_CONVO}:`);
  const onPendingFiles = wasPending && (currentConversationId === pendingId ||
    (sameOwner && _conversationId !== Constants.NEW_CONVO));
  const reopenFiles = saveDrafts && !isSubmitting && pendingId && !onPendingFiles &&
    currentConversationId !== _conversationId &&
    localStorage.getItem(LocalStorageKeys.FILES_DRAFT + pendingId) != null;
  // On return the old idle status is still visible while messages revalidate.
  const filesEnded = sameOwner
    ? ended || (!isSubmitting && hasStreamStartFailed(getMessages(_conversationId)?.at(-1)))
    : ended && status.isFetchedAfterMount && status.isSuccess;
  const usePendingFiles = isSubmitting ? usePending : (onPendingFiles && !filesEnded) || reopenFiles;
  const conversationId = draftId ?? (usePendingFiles && pendingId ? pendingId : _conversationId);

  // Axios retains the start callback even if navigation unmounts /c/new first.
  useLayoutEffect(() => {
    if (!saveDrafts || _conversationId !== Constants.NEW_CONVO || !pendingId) return;
    // Rename once both the response and the last write under the request id are in.
    let left = false;
    let confirmed: string | undefined;
    const listener = axios.interceptors.response.use((response) => {
      const { config, data } = response;
      if (config.method === 'post' && config.url?.startsWith(`${EndpointURLs.agents}/`) &&
          data?.streamId && JSON.parse(config.data).clientRequestId === owner) {
        confirmed = `${Constants.PENDING_CONVO}:${data.streamId}`;
        if (left) moveFileDraft(pendingId, confirmed);
      }
      return response;
    });
    return () => {
      axios.interceptors.response.eject(listener);
      left = true;
      if (confirmed) moveFileDraft(pendingId, confirmed);
    };
  }, [saveDrafts, _conversationId, owner, pendingId]);

  const queryClient = useQueryClient();
  const deferred = useRef<{ order: string[]; waiting: Set<string> }>();
  const { data: fileList, isLoading: filesLoading } = useGetFiles<TFile[]>();

  const restoreFiles = useCallback(
    (id: string) => {
      const retry = deferred.current;
      const order: string[] = retry?.order ?? JSON.parse(
        localStorage.getItem(LocalStorageKeys.FILES_DRAFT + id) || '[]',
      );
      const waiting = new Set<string>();
      const restored = new Map<string, ExtendedFile>();
      // Only a pending draft can wait for the initial list or its own in-flight uploads.
      const fromPending = retry != null || id === pendingId || (onPendingFiles && id === _conversationId);
      for (const fileId of retry?.waiting ?? order) {
        const file = fileList?.find((f) => f.file_id === fileId) ??
          fileList?.find((f) => f.temp_file_id === fileId);
        if (file) {
          restored.set(fileId, { ...file, progress: 1, attached: true, size: file.bytes });
        } else if (
          fromPending &&
          (filesLoading ||
            queryClient.isMutating({
              mutationKey: [MutationKeys.fileUpload],
              predicate: ({ state }) => state.variables.get('file_id') === fileId,
            }))
        ) {
          waiting.add(fileId);
        }
      }
      deferred.current = waiting.size ? { order, waiting } : undefined;
      if (!retry) {
        setFiles(restored);
      } else if (waiting.size < retry.waiting.size) {
        setFiles((current) => {
          const next = new Map([...current, ...restored]);
          return new Map(draftFileIds(order, next).map((key) => [key, next.get(key)!]));
        });
      }
    },
    [fileList, filesLoading, setFiles, pendingId, onPendingFiles, _conversationId, queryClient],
  );

  useEffect(() => {
    if (!saveDrafts || !textId || textId === currentTextId) {
      return;
    }

    // submitMessage resets the form on a regular send. Continue restores its
    // text and useQueueDrain calls ask directly. Only move what is still typed.
    const entering = isSubmitting && textId === pendingId && currentTextId === _conversationId;
    const wasPending = currentTextId?.startsWith(`${Constants.PENDING_CONVO}:`);
    // Only the same submission or its confirmed real id can receive the draft.
    const leaving = !draftId && wasPending &&
      (onPending || (sameOwner && _conversationId !== Constants.NEW_CONVO));
    try {
      if (currentTextId) {
        const moving = entering || leaving;
        const value = moving ? getValues('text') : textAreaRef?.current?.value;
        const id = moving ? textId : currentTextId;
        if (leaving && !value && runEnd?.conversationId === textId) {
          // SSE clears the draft at completion, then restores the question on early abort.
          setValue('text', getDraft(textId) ?? '');
        } else if (
          value?.length === 1 &&
          (entering || (wasPending && getDraft(currentTextId) === value))
        ) {
          // Carry only a character already staged when continue or queue drain started.
          localStorage.setItem(LocalStorageKeys.TEXT_DRAFT + id, encodeBase64(value));
        } else {
          setDraft({ id, value });
        }
        if (moving) {
          localStorage.removeItem(LocalStorageKeys.TEXT_DRAFT + currentTextId);
        }
      }
    } catch (error) {
      console.error(error);
      showToast({ message: entering ? '已发送，草稿保存失败' : '草稿保存失败', status: 'error' });
    }
    if (!entering && !leaving) {
      setValue('text', getDraft(textId) ?? '');
    }
    setCurrentTextId(textId);
  }, [
    textId, currentTextId, _conversationId, isSubmitting, pendingId, draftId,
    onPending, sameOwner, runEnd, getValues, setValue, textAreaRef, saveDrafts, showToast,
  ]);

  // Queue/steer resets the form without a DOM input event.
  useEffect(() => {
    if (saveDrafts && onPending && !draftId && empty && textAreaRef?.current?.value === '') {
      setDraft({ id: currentTextId, value: '' });
    }
  }, [saveDrafts, onPending, currentTextId, draftId, empty, textAreaRef]);

  useEffect(() => {
    // This useEffect is responsible for setting up and cleaning up the auto-save functionality
    // for the text area input. It saves the text to localStorage with a debounce to prevent
    // excessive writes.
    if (!saveDrafts || textId == null || textId === '') {
      return;
    }

    /** Saves the composer's value AT FLUSH TIME rather than the value captured
     *  when the event fired. A during-run steer/queue consumes the text and
     *  clears the composer programmatically, so a write still in flight would
     *  otherwise land after the submit and restore the just-sent text. */
    const saveLatest = () =>
      setDraft({ id: textId, value: textAreaRef?.current?.value ?? '' });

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
  }, [textId, saveDrafts, textAreaRef]);

  useEffect(() => {
    if (!saveDrafts || conversationId == null || conversationId === '') {
      return;
    }
    if (conversationId === currentConversationId) {
      if (deferred.current) restoreFiles(conversationId);
      return;
    }

    setCurrentConversationId(conversationId);
    if (onPendingFiles && currentConversationId && pendingId && !isAskAnswerDraftId(conversationId)) {
      moveFileDraft(currentConversationId, pendingId);
      if (isSubmitting) return; // Keep the live upload objects when only the owner id changes.
      moveFileDraft(pendingId, conversationId);
    }

    deferred.current = undefined;
    try {
      restoreFiles(conversationId);
    } catch (e) {
      console.error(e);
      setFiles(new Map());
    }
  }, [
    currentConversationId,
    conversationId,
    onPendingFiles,
    pendingId,
    isSubmitting,
    restoreFiles,
    saveDrafts,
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

    // Keep each pending upload in its original slot, including across run end.
    const pending = deferred.current;
    const fileIds = pending ? draftFileIds(pending.order, files, pending.waiting) : [...files.keys()];
    if (fileIds.length === 0) {
      localStorage.removeItem(`${LocalStorageKeys.FILES_DRAFT}${conversationId}`);
    } else {
      localStorage.setItem(
        `${LocalStorageKeys.FILES_DRAFT}${conversationId}`,
        JSON.stringify(fileIds),
      );
    }
  }, [files, conversationId, saveDrafts, currentConversationId]);
};
