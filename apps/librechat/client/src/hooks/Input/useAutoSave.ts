import { useState, useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import axios from 'axios';
import { useQueryClient } from '@tanstack/react-query';
import { useToastContext } from '@librechat/client';
import { useWatch } from 'react-hook-form';
import debounce from 'lodash/debounce';
import { SetterOrUpdater, useRecoilValue } from 'recoil';
import { LocalStorageKeys, Constants, EndpointURLs, QueryKeys } from 'librechat-data-provider';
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
  const assignedFirstTurn =
    pendingOwner.current === Constants.NEW_CONVO && _conversationId !== Constants.NEW_CONVO &&
    getMessagesConversationId(getMessages(Constants.NEW_CONVO) ?? []) === _conversationId;
  const sameOwner = pendingOwner.current === _conversationId || assignedFirstTurn;
  // A reload of /c/new has no submission and cannot reopen the previous first turn.
  const owner = _conversationId === Constants.NEW_CONVO ? submission?.clientRequestId : _conversationId;
  const pendingId = owner ? `${Constants.PENDING_CONVO}:${owner}` : null;
  // Navigation drops isSubmitting too. Only a run-end event settles a live stream.
  // On return, open the scoped draft first, then migrate it if the job ended offline.
  const onPending = pendingId != null && currentTextId === pendingId;
  const runEndedHere = runEnd?.conversationId === _conversationId;
  const ended = sameOwner ? runEndedHere : !status.isFetching && status.data?.active === false;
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
  // A resumed stream can replace another without an intervening idle render.
  // Only first-turn assignment can change the key of the same file draft.
  const onPendingFiles = wasPending && (currentConversationId === pendingId || assignedFirstTurn);
  const reopenFiles = saveDrafts && pendingId && !onPendingFiles &&
    currentConversationId !== _conversationId &&
    localStorage.getItem(LocalStorageKeys.FILES_DRAFT + pendingId) != null;
  // On return the old idle status is still visible while messages revalidate.
  const endedOffline = !sameOwner && ended && status.isFetchedAfterMount && status.isSuccess;
  const filesEnded = runEndedHere || endedOffline ||
    (sameOwner && !isSubmitting && hasStreamStartFailed(getMessages(_conversationId)?.at(-1)));
  // A batched reconnect can confirm the destination before the old submit flag clears.
  const submittingHere = submission?.conversation?.conversationId === _conversationId;
  const resumingHere = submittingHere && submission && 'resumeStreamId' in submission &&
    !!submission.resumeStreamId;
  const usePendingFiles = reopenFiles ||
    (isSubmitting ? submittingHere || usePending || onPendingFiles : onPendingFiles && !filesEnded);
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
  const { data: fileList, isFetching } = useGetFiles<TFile[]>();
  const lastFileList = useRef(fileList);
  const loadingFiles = fileList === undefined || isFetching;
  const [missingIds, setMissingIds] = useState<string[] | null>(null);
  const fileIds = useMemo(
    () => Array.from(new Set([...(missingIds ?? []), ...files.keys()])),
    [missingIds, files],
  );

  // The first GET can predate successful uploads. Their mutations write to this same
  // cache while it is fetching. Keep those changes only until this request settles,
  // even if the composer unmounts before the response.
  useEffect(() => {
    if (!saveDrafts || !isFetching) return;
    const cache = queryClient.getQueryCache();
    const query = cache.find<TFile[]>([QueryKeys.files]);
    if (!query || query.state.fetchStatus !== 'fetching') return;

    // Landing uploads may already have populated the cache before ChatForm mounted.
    let uploads = query.state.data ?? [];
    const removed = new Set<string>();
    const unsubscribe = cache.subscribe((event) => {
      if (event.query !== query) return;
      if (event.type === 'removed') return unsubscribe();
      if (event.type !== 'updated') return;
      const { data, fetchStatus } = query.state;
      if (fetchStatus !== 'idle') {
        if (!data) return;
        for (const file of uploads) {
          if (!data.some((row) => row.file_id === file.file_id)) removed.add(file.file_id);
        }
        uploads = data;
        return;
      }

      unsubscribe();
      if (event.action.type !== 'success' || event.action.manual || !data) return;
      if (!uploads.length && !removed.size) return;
      // Keep the upload's temp_file_id: the composer still uses it as the draft key.
      const uploaded = new Set(uploads.map((file) => file.file_id));
      queryClient.setQueryData<TFile[]>([QueryKeys.files], [
        ...uploads,
        ...data.filter((file) => !uploaded.has(file.file_id) && !removed.has(file.file_id)),
      ]);
    });
    return () => {
      if (!uploads.length && !removed.size) unsubscribe();
    };
  }, [queryClient, isFetching, saveDrafts]);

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
    const sameDraft = conversationId === currentConversationId;
    const previous = lastFileList.current;
    lastFileList.current = fileList;
    if (sameDraft && (loadingFiles || (missingIds === null && previous === fileList))) return;

    if (!sameDraft) {
      setCurrentConversationId(conversationId);
      if (resumingHere && currentConversationId && currentConversationId === _conversationId &&
          conversationId === pendingId) {
        moveFileDraft(currentConversationId, conversationId);
        return;
      }
      if (onPendingFiles && currentConversationId && pendingId && !isAskAnswerDraftId(conversationId)) {
        moveFileDraft(currentConversationId, pendingId);
        if (isSubmitting) return; // Keep live uploads when only the owner id changes.
        moveFileDraft(pendingId, conversationId);
      }
    }

    // A partial cache can resolve new uploads, but cannot expire older draft ids.
    // On list arrival restore only the missing part, keeping edits to the visible part.
    const restored = new Map<string, ExtendedFile>();
    const missing: string[] = [];
    try {
      const ids: string[] = sameDraft ? missingIds ?? [] : JSON.parse(
        localStorage.getItem(LocalStorageKeys.FILES_DRAFT + conversationId) || '[]',
      );
      for (const id of ids) {
        const file = fileList?.find((row) => row.file_id === id || row.temp_file_id === id);
        if (file) {
          restored.set(id, { ...file, progress: 1, attached: true, size: file.bytes });
        } else if (loadingFiles) {
          missing.push(id);
        }
      }
    } catch (e) {
      console.error(e);
    }
    setMissingIds(loadingFiles ? missing : null);
    setFiles((current) => {
      if (!sameDraft) return restored;
      const merged = new Map(restored);
      for (const [id, file] of current) {
        // After restoration, only a previously cached file can be confirmed deleted.
        const uncached = missingIds === null && !previous?.some((row) => row.file_id === file.file_id);
        if (uncached || file.progress < 1 || fileList?.some((row) => row.file_id === file.file_id)) {
          merged.set(id, file);
        }
      }
      return merged.size === current.size && !restored.size ? current : merged;
    });
  }, [
    currentConversationId,
    _conversationId,
    resumingHere,
    conversationId,
    onPendingFiles,
    fileList,
    missingIds,
    loadingFiles,
    pendingId,
    isSubmitting,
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

    if (fileIds.length === 0) {
      localStorage.removeItem(`${LocalStorageKeys.FILES_DRAFT}${conversationId}`);
    } else {
      localStorage.setItem(
        `${LocalStorageKeys.FILES_DRAFT}${conversationId}`,
        JSON.stringify(fileIds),
      );
    }
  }, [files, conversationId, saveDrafts, currentConversationId, fileIds]);
};
