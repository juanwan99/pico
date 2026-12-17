import { useState, useEffect, useLayoutEffect, useRef } from 'react';
import axios from 'axios';
import { useToastContext } from '@librechat/client';
import { useWatch } from 'react-hook-form';
import debounce from 'lodash/debounce';
import { SetterOrUpdater, useRecoilValue } from 'recoil';
import { LocalStorageKeys, Constants, EndpointURLs } from 'librechat-data-provider';
import type { TFile } from 'librechat-data-provider';
import type { ExtendedFile } from '~/common';
import { encodeBase64, getDraft, setDraft } from '~/utils';
import { getMessagesConversationId } from '~/hooks/Chat/cache';
import { useChatContext, useChatFormContext } from '~/Providers';
import { useGetFiles, useStreamStatus } from '~/data-provider';
import store from '~/store';

function moveFileDraft(from: string, to: string) {
  const draft = localStorage.getItem(from);
  if (!draft || from === to) return;
  localStorage.setItem(to, draft);
  localStorage.removeItem(from);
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
  const ended = sameOwner
    ? runEnd?.conversationId === _conversationId
    : !status.isFetching && status.data?.active === false;
  // Files and text can each be the only saved part of a draft.
  const draftTransition = (currentId: string | null, prefix: LocalStorageKeys) => {
    const onPending = pendingId != null && currentId === pendingId;
    const reopenPending = saveDrafts && pendingId != null && !onPending &&
      currentId !== _conversationId && localStorage.getItem(prefix + pendingId) != null;
    const usePending = isSubmitting
      // The submit flag may still belong to the previous chat. Open the destination's
      // own pending files now, even if it finished offline and will never reconnect.
      ? !pendingOwner.current || sameOwner ||
        (prefix === LocalStorageKeys.FILES_DRAFT && (onPending || reopenPending))
      : (onPending && !ended) || reopenPending;
    const id = draftId ?? (usePending && pendingId ? pendingId : _conversationId);
    const wasPending = currentId?.startsWith(`${Constants.PENDING_CONVO}:`);
    // Only the same submission or its confirmed real id can receive the draft.
    const leaving = !draftId && wasPending &&
      (onPending || (sameOwner && _conversationId !== Constants.NEW_CONVO));
    const entering = isSubmitting && id === pendingId && currentId === _conversationId;
    return { id, usePending, activePendingId: onPending ? currentId : null, wasPending, entering, leaving };
  };
  const { id: textId, usePending, activePendingId, wasPending, entering, leaving } =
    draftTransition(currentTextId, LocalStorageKeys.TEXT_DRAFT);

  useEffect(() => {
    if (!isSubmitting && (!sameOwner || !usePending)) {
      pendingOwner.current = null;
    } else if (isSubmitting && usePending) {
      pendingOwner.current = _conversationId;
    }
  }, [isSubmitting, sameOwner, usePending, _conversationId]);

  const [currentConversationId, setCurrentConversationId] = useState<string | null>(null);
  const { id: conversationId, entering: enteringFiles, leaving: leavingFiles } =
    draftTransition(currentConversationId, LocalStorageKeys.FILES_DRAFT);
  // Keep draft order while uploads finish. Once visible, a missing id means removal.
  const draftFileIds = useRef(new Map<string, boolean>());
  const { data: fileList } = useGetFiles<TFile[]>();
  const fileKey = useRef('');

  // The first POST can finish after navigation cleared the submission and /c/new cache.
  // Axios captures its response callbacks at dispatch, before the composer can unmount.
  useLayoutEffect(() => {
    if (!saveDrafts || _conversationId !== Constants.NEW_CONVO || !pendingId) return;
    const from = LocalStorageKeys.FILES_DRAFT + pendingId;
    const handler = axios.interceptors.response.use((response) => {
      const { config, data } = response;
      if (config.method !== 'post' || !config.url?.startsWith(`${EndpointURLs.agents}/`) ||
          !data?.streamId || !data.conversationId) return response;
      try {
        if (JSON.parse(config.data).clientRequestId !== owner) return response;
        const to = `${LocalStorageKeys.FILES_DRAFT}${Constants.PENDING_CONVO}:${data.conversationId}`;
        moveFileDraft(from, to);
        if (fileKey.current === from) fileKey.current = to;
      } catch (error) {
        console.error(error);
      }
      return response;
    });
    return () => axios.interceptors.response.eject(handler);
  }, [saveDrafts, _conversationId, pendingId, owner]);

  useEffect(() => {
    if (!saveDrafts || !textId || textId === currentTextId) {
      return;
    }

    // submitMessage resets the form on a regular send. Continue restores its
    // text and useQueueDrain calls ask directly. Only move what is still typed.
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
    textId, currentTextId, entering, wasPending,
    leaving, runEnd, getValues, setValue, textAreaRef, saveDrafts, showToast,
  ]);

  // Queue/steer resets the form without a DOM input event.
  useEffect(() => {
    if (saveDrafts && activePendingId && !draftId && empty && textAreaRef?.current?.value === '') {
      setDraft({ id: activePendingId, value: '' });
    }
  }, [saveDrafts, activePendingId, draftId, empty, textAreaRef]);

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

  const movingFiles = enteringFiles || leavingFiles;
  useEffect(() => {
    if (!saveDrafts || !conversationId) return;

    const draft = draftFileIds.current;
    const previousKey = fileKey.current;
    if (currentConversationId !== conversationId) {
      fileKey.current = LocalStorageKeys.FILES_DRAFT + conversationId;
      if (!movingFiles) return;
    }

    // Queue drain sends its own attachments. A regular send already cleared the map.
    for (const id of files.keys()) draft.set(id, true);
    for (const [id, wasVisible] of draft) {
      if (wasVisible && !files.has(id)) draft.delete(id);
    }
    if (draft.size === 0) {
      localStorage.removeItem(fileKey.current);
    } else {
      localStorage.setItem(fileKey.current, JSON.stringify([...draft.keys()]));
    }
    if (previousKey !== fileKey.current) localStorage.removeItem(previousKey);
  }, [currentConversationId, conversationId, movingFiles, files, saveDrafts]);

  // Recoil can publish a new files map before React commits the local draft id.
  // Only a key change should reset or migrate the composer.
  useEffect(() => {
    if (!saveDrafts || !conversationId || currentConversationId === conversationId) return;

    setCurrentConversationId(conversationId);
    if (!movingFiles) {
      setFiles(new Map());
      const draft = draftFileIds.current;
      draft.clear();
      try {
        const saved: string[] = JSON.parse(localStorage.getItem(fileKey.current) ?? '[]');
        for (const id of saved) draft.set(id, false);
      } catch (error) {
        console.error(error);
      }
      return;
    }

    // Upload success supplies filepath before the delayed progress and ID update.
    // Keep the temporary key so updateFileById can finish the same entry.
    setFiles((current) => {
      const migrated = new Map(current);
      for (const [id, file] of current) {
        if (file.attached || (file.progress < 1 && !file.filepath)) continue;
        migrated.set(id, { ...file, attached: true });
      }
      return migrated;
    });
  }, [currentConversationId, conversationId, movingFiles, saveDrafts, setFiles]);

  useEffect(() => {
    if (!saveDrafts || !conversationId || currentConversationId !== conversationId || !fileList) {
      return;
    }

    // An upload can finish after we return to this chat, even with a populated file list.
    const restored = new Map<string, ExtendedFile>();
    for (const id of draftFileIds.current.keys()) {
      const live = files.get(id);
      if (live) {
        restored.set(id, live);
      } else {
        const file = fileList.find((f) => f.file_id === id || f.temp_file_id === id);
        if (file) restored.set(id, { ...file, progress: 1, attached: true, size: file.bytes });
      }
    }
    if (restored.size > files.size) {
      setFiles((current) => new Map([...restored, ...current]));
    }
  }, [files, conversationId, saveDrafts, currentConversationId, fileList, setFiles]);
};
