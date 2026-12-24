import { formatTurnTokensLabel } from '~/hooks/Pico/formatTokensLabel';
import { useTokensMeter } from '~/hooks/Pico/useTokensMeter';

/** Pins this round's 用量 at the end of the assistant reply. Never cleared. */
export default function TurnTokensFooter({
  messageId,
  isCreatedByUser,
}: {
  messageId?: string | null;
  isCreatedByUser?: boolean;
}) {
  const { turnForMessage } = useTokensMeter();
  if (isCreatedByUser) {
    return null;
  }
  const label = formatTurnTokensLabel(turnForMessage(messageId));
  if (!label) {
    return null;
  }
  return (
    <div
      className="mt-1 flex w-full justify-end px-0.5"
      data-testid="pico-turn-tokens"
      data-message-id={messageId ?? ''}
    >
      <span className="pico-type-aux text-[12px] text-[color:var(--pico-ink-3)]">{label}</span>
    </div>
  );
}
