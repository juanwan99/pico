import React from 'react';
import { ContentTypes } from 'librechat-data-provider';
import { render, screen } from '@testing-library/react';
import type { TMessageContentParts } from 'librechat-data-provider';

jest.mock('~/utils', () => ({
  mapAttachments: () => ({}),
  filterAttachmentsForPart: (attachments: unknown) => attachments,
  groupSequentialToolCalls: (parts: Array<{ part: unknown; idx: number }>) =>
    parts.map((p) => ({ type: 'single' as const, part: p })),
}));

jest.mock('~/Providers', () => ({
  MessageContext: {
    Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  },
  SearchContext: {
    Provider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  },
}));

jest.mock('~/components/Chat/Messages/Content/Parts', () => ({
  EditTextPart: () => <div data-testid="edit-text-part" />,
  EmptyText: () => <div data-testid="empty-text" />,
}));

jest.mock('~/components/Chat/Messages/Content/MemoryArtifacts', () => ({
  __esModule: true,
  default: () => <div data-testid="memory-artifacts" />,
}));

jest.mock('~/components/Chat/Messages/Content/Parts/PendingSkillCall', () => ({
  __esModule: true,
  default: ({ skillName, loaded }: { skillName: string; loaded: boolean }) => (
    <div data-testid="pending-skill-call" data-skill={skillName} data-loaded={String(loaded)} />
  ),
}));

jest.mock('~/components/Chat/Messages/Content/ToolCallGroup', () => ({
  __esModule: true,
  default: () => <div data-testid="tool-call-group" />,
}));

jest.mock('~/components/Chat/Messages/Content/Container', () => ({
  __esModule: true,
  default: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="container">{children}</div>
  ),
}));

jest.mock('~/components/Chat/Messages/Content/Part', () => ({
  __esModule: true,
  default: ({ part }: { part: TMessageContentParts }) => (
    <div data-testid={`real-part-${part.type}`} />
  ),
}));

jest.mock('~/components/Chat/Messages/Content/ParallelContent', () => ({
  ParallelContentRenderer: () => <div data-testid="parallel-renderer" />,
}));

jest.mock('~/components/Chat/Messages/PicoThinkingChain', () => ({
  __esModule: true,
  default: ({ text, isSubmitting }: { text?: string; isSubmitting?: boolean }) => (
    <div data-testid="pico-thinking-chain" data-submitting={String(Boolean(isSubmitting))}>
      {text}
    </div>
  ),
}));

import ContentParts from '~/components/Chat/Messages/Content/ContentParts';

const baseProps = {
  messageId: 'msg-1',
  isLast: false,
  isSubmitting: false,
  isLatestMessage: false,
  isCreatedByUser: false,
  content: [],
};

describe('Pico ContentParts thinking chain', () => {
  it('shows the thinking chain on the latest assistant turn while submitting', () => {
    render(<ContentParts {...baseProps} isSubmitting isLatestMessage />);
    expect(screen.getByTestId('pico-thinking-chain')).toHaveAttribute('data-submitting', 'true');
  });

  it('keeps THINK parts out of the product column', () => {
    const content: TMessageContentParts[] = [
      { type: ContentTypes.THINK, think: 'secret plan' } as unknown as TMessageContentParts,
      { type: ContentTypes.TEXT, text: 'answer' } as unknown as TMessageContentParts,
    ];
    render(<ContentParts {...baseProps} content={content} />);
    expect(screen.getByTestId('pico-thinking-chain')).toHaveTextContent('secret plan');
    expect(screen.queryByTestId('real-part-think')).toBeNull();
    expect(screen.getByTestId('real-part-text')).toBeTruthy();
  });
});
