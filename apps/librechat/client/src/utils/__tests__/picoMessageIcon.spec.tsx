import React from 'react';
import { RecoilRoot } from 'recoil';
import { render, screen } from '@testing-library/react';
import { EModelEndpoint, type TMessage, type TUser } from 'librechat-data-provider';
import type { TMessageChatContext, TMessageIcon } from '~/common';

jest.mock('librechat-data-provider', () => ({
  ...jest.requireActual('librechat-data-provider'),
  getEndpointField: jest.fn(() => ''),
}));
jest.mock('~/data-provider', () => ({
  useGetEndpointsQuery: jest.fn(() => ({ data: {} })),
}));
jest.mock('~/utils', () => ({
  ...jest.requireActual('~/utils/messages'),
  getIconEndpoint: jest.requireActual('~/utils/endpoints').getIconEndpoint,
  cn: (...args: unknown[]) => args.filter(Boolean).join(' '),
}));
jest.mock('~/hooks', () => {
  const useMessageActions = () => ({
    agent: { name: 'Agent', avatar: { filepath: '/images/agent-avatar.png' } },
  });
  return {
    useMessageActions,
    useMessageHelpers: useMessageActions,
    useLocalize: () => (key: string) => key,
    useAuthContext: () => ({}),
    useAttachments: () => ({}),
    useContentMetadata: () => ({ hasParallelContent: false }),
  };
});
jest.mock('~/Providers', () => ({ MessageContext: jest.requireActual('react').createContext(null) }));
jest.mock('~/components/Chat/Messages/Content/MessageContent', () => () => null);
jest.mock('~/components/Chat/Messages/Content/ContentParts', () => () => null);
jest.mock('~/components/Chat/Messages/Content/SearchContent', () => () => null);
jest.mock('~/components/Chat/Messages/ui/MessageTimestamp', () => () => null);
jest.mock('~/components/Chat/Messages/MinimalHoverButtons', () => () => null);
jest.mock('~/components/Chat/Messages/SearchButtons', () => () => null);
jest.mock('~/components/Chat/Messages/SiblingSwitch', () => () => null);
jest.mock('~/components/Chat/Messages/HoverButtons', () => () => null);
jest.mock('~/components/Chat/TurnPointsFooter', () => () => null);

const iconRenderCount = { current: 0 };

jest.mock('~/components/Endpoints/Icon', () => {
  const EndpointIcon = jest.requireActual('~/components/Endpoints/Icon').default;
  const Icon = (props: Record<string, unknown>) => {
    iconRenderCount.current += 1;
    return (
      <div data-testid="icon" data-user={String(props.isCreatedByUser)}>
        <EndpointIcon {...props} />
      </div>
    );
  };
  Icon.displayName = 'Icon';
  return { __esModule: true, default: Icon };
});

import MessageIcon from '~/components/Chat/Messages/PicoMessageIcon';
import MessageParts from '~/components/Chat/Messages/MessageParts';
import SearchMessage from '~/components/Chat/Messages/SearchMessage';
import MessageRender from '~/components/Chat/Messages/ui/MessageRender';
import ContentRender from '~/components/Messages/ContentRender';
import * as mark from '~/components/Endpoints/WeiyujiMark';
import { defaultAnimalIdForUser, pixelAnimalById } from '~/store/pixelAnimal';
import store from '~/store';

const aiIconData: TMessageIcon = {
  endpoint: EModelEndpoint.openAI,
  model: 'deepseek-chat',
  iconURL: '/assets/openai.svg',
  modelLabel: 'Pico',
  isCreatedByUser: false,
};

const userIconData: TMessageIcon = {
  ...aiIconData,
  isCreatedByUser: true,
};

describe('MessageIcon chat face', () => {
  beforeEach(() => {
    iconRenderCount.current = 0;
  });

  it('renders the 微与积 mark for AI messages, not Codex/OpenAI assets', () => {
    render(<MessageIcon iconData={aiIconData} />);

    const mark = screen.getByAltText('微与积');
    expect(mark).toHaveAttribute('src', '/assets/weiyuji-mark.svg');
    expect(screen.queryByTestId('icon')).not.toBeInTheDocument();
  });

  it('ignores OpenAI/Codex icon URLs on AI messages', () => {
    render(
      <MessageIcon
        iconData={{
          ...aiIconData,
          iconURL: 'https://cdn.openai.com/codex.png',
        }}
      />,
    );

    expect(screen.getByAltText('微与积')).toBeInTheDocument();
  });

  it('renders the user icon without a chat-bubble picker', () => {
    render(<MessageIcon iconData={userIconData} />, { wrapper: RecoilRoot });

    expect(screen.getByTestId('icon')).toHaveAttribute('data-user', 'true');
    expect(screen.queryByAltText('微与积')).not.toBeInTheDocument();
  });

  it('does not re-render the user icon when parent passes new object refs with the same fields', () => {
    const { rerender } = render(<MessageIcon iconData={userIconData} />, { wrapper: RecoilRoot });
    iconRenderCount.current = 0;

    rerender(<MessageIcon iconData={{ ...userIconData }} />);

    expect(iconRenderCount.current).toBe(0);
  });

  it('keeps the mark across streaming chunks without an icon URL', () => {
    const renders = jest.spyOn(mark, 'default');
    const iconData = { ...aiIconData, endpoint: EModelEndpoint.agents, iconURL: undefined };
    const { rerender } = render(<MessageIcon iconData={iconData} />, { wrapper: RecoilRoot });
    rerender(<MessageIcon iconData={{ ...iconData }} />);
    expect(renders).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('img', { name: '微与积' })).toBeInTheDocument();
  });
});

describe.each([
  ['search', SearchMessage],
  ['text', MessageRender],
  ['content', ContentRender],
  ['parts', MessageParts],
] as const)('%s message avatar', (_, Row) => {
  it.each([
    ['teacher-1', aiIconData],
    ['teacher-2', { endpoint: EModelEndpoint.agents }],
  ] as const)('keeps AI and user avatars distinct for %s', (id, iconData) => {
    const user = { id, name: id } as TUser;
    const animal = pixelAnimalById(defaultAnimalIdForUser(id))!;
    const chatContext = { isSubmitting: false } as TMessageChatContext;
    const row = (isCreatedByUser: boolean) => {
      const message = { ...iconData, messageId: 'm1', isCreatedByUser } as TMessage;
      return (
        <RecoilRoot initializeState={({ set }) => set(store.user, user)}>
          <Row message={message} currentEditId={null} chatContext={chatContext} />
        </RecoilRoot>
      );
    };

    const { rerender } = render(row(false));
    expect(screen.getByRole('img', { name: '微与积' })).toHaveAttribute(
      'src',
      '/assets/weiyuji-mark.svg',
    );
    expect(screen.getByTitle('微与积')).toBeInTheDocument();
    rerender(row(true));
    expect(screen.getByTitle(id)).toContainElement(screen.getByRole('img', { name: animal.label }));
    expect(screen.getByRole('img')).toHaveAttribute('src', animal.src);
    expect(screen.queryByAltText('微与积')).not.toBeInTheDocument();
  });
});
