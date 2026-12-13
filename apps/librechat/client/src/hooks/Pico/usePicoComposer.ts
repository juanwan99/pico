import { useCallback, useEffect, useRef } from 'react';
import { Constants } from 'librechat-data-provider';
import type { TConversation } from 'librechat-data-provider';
import type { ExtendedFile, FileSetter } from '~/common';
import { useComposerAttachInput } from '~/components/Chat/Input/ComposerPlusMenu';
import { useComposerMaterials } from '~/hooks/Pico/useComposerMaterials';
import {
  getPicoModelMode,
  normalizePicoModelMode,
  patchConversationModel,
  patchConversationPlan,
  setPicoModelMode,
  setPicoPlanOn,
} from '~/utils/picoModelPref';

export type UsePicoComposerParams = {
  conversation: TConversation | null;
  conversationId: string;
  files: Map<string, ExtendedFile>;
  setFiles: FileSetter;
  setFilesLoading: React.Dispatch<React.SetStateAction<boolean>>;
  setConversation?: (updater: (prev: TConversation | null) => TConversation | null) => void;
  attachDisabled?: boolean;
};

export function usePicoComposer({
  conversation,
  conversationId,
  files,
  setFiles,
  setFilesLoading,
  setConversation,
  attachDisabled,
}: UsePicoComposerParams) {
  const materials = useComposerMaterials();
  const picoMode = normalizePicoModelMode(conversation?.model || getPicoModelMode());
  // T-PLAN-WIRE T3: 先计划 is this composer only. Never seed from pico:planOn
  // localStorage — that made a leftover toggle send pico_plan on every later "hi".
  const picoPlanOn = Boolean(conversation?.pico_plan);

  const applyPicoMode = useCallback(
    (raw: string) => {
      const id = normalizePicoModelMode(raw);
      setPicoModelMode(id);
      setConversation?.((prev) => patchConversationModel(prev, id) ?? prev);
    },
    [setConversation],
  );

  const applyPicoPlan = useCallback(
    (on: boolean) => {
      setPicoPlanOn(on);
      setConversation?.((prev) => patchConversationPlan(prev, on) ?? prev);
    },
    [setConversation],
  );

  const prevConversationIdRef = useRef(conversationId);
  useEffect(() => {
    const prev = prevConversationIdRef.current;
    prevConversationIdRef.current = conversationId;
    if (conversationId === Constants.NEW_CONVO && prev !== Constants.NEW_CONVO) {
      applyPicoPlan(false);
    }
  }, [conversationId, applyPicoPlan]);

  const attach = useComposerAttachInput({
    conversation,
    files,
    setFiles,
    setFilesLoading,
    disabled: attachDisabled,
    onPicked: undefined,
  });

  return {
    materials,
    picoMode,
    picoPlanOn,
    applyPicoMode,
    applyPicoPlan,
    attach,
  };
}

export type PicoComposerState = ReturnType<typeof usePicoComposer>;
