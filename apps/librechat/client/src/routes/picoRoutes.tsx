import type { RouteObject } from 'react-router-dom';

export const loadSkillsView = () =>
  import('~/components/Skills/layouts/SkillsView').then((m) => ({
    Component: m.default,
  }));

export const loadAgentMarketplace = () =>
  Promise.all([
    import('~/components/Agents/Marketplace'),
    import('~/components/Agents/MarketplaceContext'),
  ]).then(([market, ctx]) => {
    function AgentMarketplaceRoute() {
      return (
        <ctx.MarketplaceProvider>
          <market.default />
        </ctx.MarketplaceProvider>
      );
    }
    return { Component: AgentMarketplaceRoute };
  });

const loadCapabilityHub = () =>
  import('~/components/Workbench/CapabilityHubPage').then((m) => ({
    Component: m.default,
  }));

const loadConnectorDetail = () =>
  import('~/components/Workbench/ConnectorDetailPage').then((m) => ({
    Component: m.default,
  }));

const loadAssistantPage = () =>
  import('~/components/Workbench/AssistantPage').then((m) => ({
    Component: m.default,
  }));

const loadAutomationPage = () =>
  import('~/components/Workbench/AutomationPage').then((m) => ({
    Component: m.default,
  }));

const loadMoreHub = () =>
  import('~/components/Workbench/MoreHubPage').then((m) => ({
    Component: m.default,
  }));

const loadGatewayAdmin = () =>
  import('~/components/Workbench/GatewayAdminPage').then((m) => ({
    Component: m.default,
  }));

const loadFilesHub = () =>
  import('~/components/Workbench/FilesHubPage').then((m) => ({
    Component: m.default,
  }));

const loadWorkspaceHub = () =>
  import('~/components/Workbench/WorkspaceHubPage').then((m) => ({
    Component: m.default,
  }));

export const loadShareRoute = () =>
  import('./ShareRoute').then((m) => ({
    Component: m.default,
  }));

export const loadOAuthSuccess = () =>
  import('~/components/OAuth/OAuthSuccess').then((m) => ({
    Component: m.default,
  }));

export const loadOAuthError = () =>
  import('~/components/OAuth/OAuthError').then((m) => ({
    Component: m.default,
  }));

export const loadRoot = () =>
  import('./Root').then((m) => ({
    Component: m.default,
  }));

export const loadChatRoute = () =>
  import('./ChatRoute').then((m) => ({
    Component: m.default,
  }));

export const loadSearch = () =>
  import('./Search').then((m) => ({
    Component: m.default,
  }));

export const picoWorkbenchRoutes: RouteObject[] = [
  {
    path: 'assistants',
    lazy: loadAssistantPage,
  },
  {
    path: 'capability',
    lazy: loadCapabilityHub,
  },
  {
    path: 'capability/connectors/:connectorId',
    lazy: loadConnectorDetail,
  },
  {
    path: 'skills/manage',
    lazy: loadSkillsView,
  },
  {
    path: 'automation',
    lazy: loadAutomationPage,
  },
  {
    path: 'more',
    lazy: loadMoreHub,
  },
  {
    path: 'admin/gateway',
    lazy: loadGatewayAdmin,
  },
  {
    path: 'more/files',
    lazy: loadFilesHub,
  },
  {
    path: 'workspaces',
    lazy: loadWorkspaceHub,
  },
];
