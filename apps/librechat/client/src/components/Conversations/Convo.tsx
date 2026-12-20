import React, { memo, useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { Pin } from 'lucide-react';
import { useRecoilValue } from 'recoil';
import { useParams } from 'react-router-dom';
import { Constants } from 'librechat-data-provider';
import { useToastContext, useMediaQuery } from '@librechat/client';
import type { TConversation } from 'librechat-data-provider';
import { useNavigateToConvo, useLocalize, useShiftKey } from '~/hooks';
import ConversationEndpointIcon from './ConversationEndpointIcon';
import { areConversationRenderPropsEqual } from './utils';
import { NotificationSeverity } from '~/common';
import { ConvoOptions } from './ConvoOptions';
import RenameForm from './RenameForm';
import { cn, logger } from '~/utils';
import ConvoLink from './ConvoLink';
import { useConversationLedgerStatus } from '~/hooks/Pico/PicoConversationStatusContext';
import usePicoRenameConvo from '~/hooks/Pico/usePicoRenameConvo';
import { useFailedTitlePlaceholder } from '~/utils/picoConvoTitle';
import store from '~/store';

interface ConversationProps {
  conversation: TConversation;
  retainView: () => void;
  toggleNav: () => void;
  isGenerating?: boolean;
}

function Conversation({
  conversation,
  retainView,
  toggleNav,
  isGenerating = false,
}: ConversationProps) {
  const params = useParams();
  const localize = useLocalize();
  const { showToast } = useToastContext();
  const { navigateToConvo } = useNavigateToConvo();
  const currentConvoId = useMemo(() => params.conversationId, [params.conversationId]);
  const renameConvo = usePicoRenameConvo();
  const activeConvos = useRecoilValue(store.allConversationsSelector);
  const isSmallScreen = useMediaQuery('(max-width: 768px)');
  const isShiftHeld = useShiftKey();
  const { conversationId, title = '' } = conversation;
  const placeholder = useFailedTitlePlaceholder(conversationId, title);
  const display = placeholder ?? title;
  const editableTitle = placeholder ? '' : (title ?? '');
  const ledgerStatus = useConversationLedgerStatus(conversationId);

  const [titleInput, setTitleInput] = useState(editableTitle);
  const [renaming, setRenaming] = useState(false);
  const [isPopoverActive, setIsPopoverActive] = useState(false);
  // Always mount so pin/archive/delete/folder stay one click away (not hover-only).
  const [hasInteracted, setHasInteracted] = useState(false);

  const previousTitle = useRef(editableTitle);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const original = previousTitle.current;
    if (editableTitle !== original) {
      setTitleInput((draft) => (!renaming || draft === original ? editableTitle : draft));
      previousTitle.current = editableTitle;
    }
  }, [editableTitle, renaming]);

  const isActiveConvo = useMemo(() => {
    if (conversationId === Constants.NEW_CONVO) {
      return currentConvoId === Constants.NEW_CONVO;
    }

    if (currentConvoId !== Constants.NEW_CONVO) {
      return currentConvoId === conversationId;
    } else {
      const latestConvo = activeConvos?.[0];
      return latestConvo === conversationId;
    }
  }, [currentConvoId, conversationId, activeConvos]);

  const handleRename = () => {
    setIsPopoverActive(false);
    setTitleInput(editableTitle);
    setRenaming(true);
  };

  const handleRenameSubmit = async (newTitle: string) => {
    if (!conversationId || newTitle === editableTitle) {
      setRenaming(false);
      return;
    }

    try {
      await renameConvo(conversationId, newTitle.trim() || localize('com_ui_untitled'));
      setRenaming(false);
    } catch (error) {
      logger.error('Error renaming conversation', error);
      setTitleInput(editableTitle);
      showToast({
        message: localize('com_ui_rename_failed'),
        severity: NotificationSeverity.ERROR,
        showIcon: true,
      });
      setRenaming(false);
    }
  };

  const handleCancelRename = () => {
    setTitleInput(editableTitle);
    setRenaming(false);
  };

  const handleMouseEnter = useCallback(() => {
    if (!hasInteracted) {
      setHasInteracted(true);
    }
  }, [hasInteracted]);

  const handleMouseLeave = useCallback(() => {
    if (!isPopoverActive) {
      setHasInteracted(false);
    }
  }, [isPopoverActive]);

  const handleBlur = useCallback(
    (e: React.FocusEvent<HTMLDivElement>) => {
      // Don't reset if focus is moving to a child element within this container
      if (e.currentTarget.contains(e.relatedTarget as Node)) {
        return;
      }
      if (!isPopoverActive) {
        setHasInteracted(false);
      }
    },
    [isPopoverActive],
  );

  const handlePopoverOpenChange = useCallback((open: boolean) => {
    setIsPopoverActive(open);
    if (!open) {
      requestAnimationFrame(() => {
        const container = containerRef.current;
        if (container && !container.contains(document.activeElement)) {
          setHasInteracted(false);
        }
      });
    }
  }, []);

  const handleNavigation = (ctrlOrMetaKey: boolean) => {
    if (ctrlOrMetaKey && !isGenerating) {
      toggleNav();
      const baseUrl = window.location.origin;
      const path = `/c/${conversationId}`;
      window.open(baseUrl + path, '_blank');
      return;
    }

    if (currentConvoId === conversationId || isPopoverActive) {
      return;
    }

    toggleNav();

    if (typeof title === 'string' && title.length > 0) {
      document.title = title;
    }

    navigateToConvo(conversation, {
      currentConvoId,
    });
  };

  const convoOptionsProps = {
    title,
    isPinned: conversation.pinned,
    retainView,
    renameHandler: handleRename,
    isActiveConvo,
    conversationId,
    chatProjectId: conversation.chatProjectId,
    isPopoverActive,
    setIsPopoverActive: handlePopoverOpenChange,
    isShiftHeld: isActiveConvo ? isShiftHeld : false,
  };

  const generatingSpinner = (
    <svg
      className="h-5 w-5 flex-shrink-0 animate-spin text-text-primary"
      viewBox="0 0 24 24"
      fill="none"
      aria-label={localize('com_ui_generating')}
    >
      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="3" />
      <path
        className="opacity-75"
        fill="currentColor"
        d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
      />
    </svg>
  );

  let actionVisibilityClassName = 'pointer-events-auto max-w-[28px] scale-x-100 opacity-100';
  if (isGenerating) {
    actionVisibilityClassName = 'pointer-events-none w-5 scale-x-100 opacity-100';
  }

  let actionWidthClassName = '';
  if (!isGenerating && !isPopoverActive && isActiveConvo && isShiftHeld) {
    actionWidthClassName = 'max-w-[60px]';
  } else if (!isGenerating) {
    actionWidthClassName = 'max-w-[28px]';
  }

  const showConvoOptions = !renaming;
  const actionContent = isGenerating
    ? generatingSpinner
    : showConvoOptions && <ConvoOptions {...convoOptionsProps} />;

  return (
    <div
      ref={containerRef}
      className={cn(
        'group relative flex min-h-12 w-full items-start rounded-lg py-1.5 outline-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-black dark:focus-visible:ring-white md:min-h-9',
        isActiveConvo || isPopoverActive
          ? 'bg-surface-active-alt before:absolute before:bottom-1 before:left-0 before:top-1 before:w-0.5 before:rounded-full before:bg-black dark:before:bg-white'
          : 'hover:bg-surface-active-alt',
      )}
      role="button"
      tabIndex={renaming ? -1 : 0}
      aria-label={localize('com_ui_conversation_label', {
        title: display || localize('com_ui_untitled'),
      })}
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
      onFocus={handleMouseEnter}
      onBlur={handleBlur}
      onClick={(e) => {
        if (renaming) {
          return;
        }
        if (e.button === 0) {
          handleNavigation(e.ctrlKey || e.metaKey);
        }
      }}
      onKeyDown={(e) => {
        if (renaming) {
          return;
        }
        if (e.target !== e.currentTarget) {
          return;
        }
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          handleNavigation(false);
        }
      }}
      style={{ cursor: renaming ? 'default' : 'pointer' }}
      data-testid="convo-item"
    >
      {renaming ? (
        <RenameForm
          titleInput={titleInput}
          setTitleInput={setTitleInput}
          onSubmit={handleRenameSubmit}
          onCancel={handleCancelRename}
          localize={localize}
        />
      ) : (
        <ConvoLink
          isActiveConvo={isActiveConvo}
          isPopoverActive={isPopoverActive}
          title={display}
          ledgerStatus={ledgerStatus}
          onRename={handleRename}
          isSmallScreen={isSmallScreen}
          localize={localize}
        >
          <ConversationEndpointIcon conversation={conversation} size={20} context="menu-item" />
        </ConvoLink>
      )}
      {conversation.pinned === true && (
        <Pin className="icon-sm mr-1 shrink-0 text-text-primary" aria-hidden="true" />
      )}
      <div
        className={cn(
          'mr-2 flex origin-left items-center justify-center',
          actionVisibilityClassName,
          actionWidthClassName,
        )}
        // Removing aria-hidden to fix accessibility issue: ARIA hidden element must not be focusable or contain focusable elements
        // but not sure what its original purpose was, so leaving the property commented out until it can be cleared safe to delete.
        // aria-hidden={!(isPopoverActive || isActiveConvo)}
      >
        {/* Only render ConvoOptions when user interacts (hover/focus) or for active conversation */}
        {actionContent}
      </div>
    </div>
  );
}

// Virtualized rows are reused by index. Keep the draft with its conversation.
export default memo(function ConversationRow(props: ConversationProps) {
  return <Conversation key={props.conversation.conversationId} {...props} />;
}, areConversationRenderPropsEqual);
