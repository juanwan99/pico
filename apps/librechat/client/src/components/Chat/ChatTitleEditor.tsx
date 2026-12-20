/**
 * Header conversation title: click to rename. Auto-name is first-user-turn snippet.
 */
import { useState } from 'react';
import { useToastContext } from '@librechat/client';
import usePicoRenameConvo from '~/hooks/Pico/usePicoRenameConvo';
import { isUnnamedConvoTitle, useFailedTitlePlaceholder } from '~/utils/picoConvoTitle';
import { NotificationSeverity } from '~/common';
import { useLocalize } from '~/hooks';
import { cn, logger } from '~/utils';

type ChatTitleProps = {
  conversationId?: string | null;
  title?: string | null;
};

export default function ChatTitleEditor(props: ChatTitleProps) {
  return <ConversationTitle key={props.conversationId} {...props} />;
}

function ConversationTitle({ conversationId, title }: ChatTitleProps) {
  const placeholder = useFailedTitlePlaceholder(conversationId, title);
  const editableTitle = isUnnamedConvoTitle(title) ? '' : (title ?? '');
  const display = editableTitle || placeholder || '新对话';
  const [editing, setEditing] = useState(false);
  // An untouched input follows the first-turn title when a failed write rolls it back.
  const [manualTitle, setManualTitle] = useState<string>();
  const draft = manualTitle ?? editableTitle;
  const renameConvo = usePicoRenameConvo();
  const { showToast } = useToastContext();
  const localize = useLocalize();

  if (!conversationId || conversationId === 'new') {
    return null;
  }

  const save = async () => {
    const next = draft.trim();
    setEditing(false);
    if (!next || next === title) {
      return;
    }
    try {
      await renameConvo(conversationId, next);
    } catch (error) {
      logger.error('Error renaming conversation', error);
      showToast({
        message: localize('com_ui_rename_failed'),
        severity: NotificationSeverity.ERROR,
        showIcon: true,
      });
    }
  };

  if (editing) {
    return (
      <form
        className="min-w-0 flex-1"
        data-testid="chat-title-form"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      >
        <input
          autoFocus
          data-testid="chat-title-input"
          aria-label="对话标题"
          className="pico-type-body w-full max-w-[min(28rem,70vw)] rounded-md border border-[color:var(--pico-line)] bg-[color:var(--pico-surface)] px-2 py-1 font-medium text-[color:var(--pico-ink)] outline-none"
          value={draft}
          maxLength={100}
          onChange={(event) => {
            const value = event.target.value;
            setManualTitle(value === editableTitle ? undefined : value);
          }}
          onBlur={() => void save()}
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.preventDefault();
              setEditing(false);
            }
          }}
        />
      </form>
    );
  }

  return (
    <button
      type="button"
      data-testid="chat-title"
      title="点击修改标题"
      aria-label={`对话标题 ${display}，点击修改`}
      className={cn(
        'pico-type-body min-w-0 max-w-[min(28rem,70vw)] truncate rounded-md px-2 py-1 text-left font-semibold text-[color:var(--pico-ink)] hover:bg-black/[0.04]',
        isUnnamedConvoTitle(title) && 'text-[color:var(--pico-ink-3)]',
      )}
      onClick={() => {
        setManualTitle(undefined);
        setEditing(true);
      }}
    >
      {display}
    </button>
  );
}
