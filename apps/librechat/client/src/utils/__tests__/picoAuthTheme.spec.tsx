import reactRouter from 'react-router-dom';
import type { TStartupConfig } from 'librechat-data-provider';
import { getByTestId, render } from 'test/layout-test-utils';
import * as endpointQueries from '~/data-provider/Endpoints/queries';
import * as miscDataProvider from '~/data-provider/Misc/queries';
import * as authMutations from '~/data-provider/Auth/mutations';
import * as authQueries from '~/data-provider/Auth/queries';
import AuthLayout from '~/components/Auth/AuthLayout';
import Login from '~/components/Auth/Login';

jest.mock('librechat-data-provider/react-query');

const mockStartupConfig = {
  isFetching: false,
  isLoading: false,
  isError: false,
  data: {
    socialLogins: ['google', 'facebook', 'openid', 'github', 'discord', 'saml'],
    discordLoginEnabled: true,
    facebookLoginEnabled: true,
    githubLoginEnabled: true,
    googleLoginEnabled: true,
    openidLoginEnabled: true,
    openidLabel: 'Test OpenID',
    openidImageUrl: 'http://test-server.com',
    samlLoginEnabled: true,
    samlLabel: 'Test SAML',
    samlImageUrl: 'http://test-server.com',
    ldap: { enabled: false },
    registrationEnabled: true,
    emailLoginEnabled: true,
    socialLoginEnabled: true,
    serverDomain: 'mock-server',
  },
};

jest.mock('react-router-dom', () => ({
  ...jest.requireActual('react-router-dom'),
  useOutletContext: () => ({ startupConfig: mockStartupConfig }),
}));

test('keeps Pico auth card, input and submit styling on the login screen', () => {
  jest
    .spyOn(authMutations, 'useLoginUserMutation')
    //@ts-ignore - we don't need all parameters of the QueryObserverSuccessResult
    .mockReturnValue({
      isLoading: false,
      isError: false,
      mutate: jest.fn(),
      data: {},
      isSuccess: false,
    });
  jest
    .spyOn(authQueries, 'useGetUserQuery')
    //@ts-ignore - we don't need all parameters of the QueryObserverSuccessResult
    .mockReturnValue({ isLoading: false, isError: false, data: {} });
  jest
    .spyOn(endpointQueries, 'useGetStartupConfig')
    //@ts-ignore - we don't need all parameters of the QueryObserverSuccessResult
    .mockReturnValue(mockStartupConfig);
  jest
    .spyOn(authMutations, 'useRefreshTokenMutation')
    //@ts-ignore - we don't need all parameters of the QueryObserverSuccessResult
    .mockReturnValue({
      isLoading: false,
      isError: false,
      mutate: jest.fn(),
      data: { token: 'mock-token', user: {} as never },
    });
  jest
    .spyOn(miscDataProvider, 'useGetBannerQuery')
    //@ts-ignore - we don't need all parameters of the QueryObserverSuccessResult
    .mockReturnValue({ isLoading: false, isError: false, data: {} });
  jest.spyOn(reactRouter, 'useOutletContext').mockReturnValue({
    startupConfig: mockStartupConfig.data,
  });

  render(
    <AuthLayout
      startupConfig={mockStartupConfig.data as TStartupConfig}
      isFetching={mockStartupConfig.isFetching}
      error={null}
      startupConfigError={null}
      header={'Welcome back'}
      pathname="login"
    >
      <Login />
    </AuthLayout>,
  );

  const loginBtn = getByTestId(document.body, 'login-button');
  expect(loginBtn.className).not.toMatch(/green-500/);
  expect(document.querySelector('.pico-auth-card')).toBeTruthy();
  expect(document.querySelector('.pico-auth-input')).toBeTruthy();
});
