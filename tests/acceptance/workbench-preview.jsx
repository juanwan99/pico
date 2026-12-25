import '~/polyfills/regeneratorRuntime';
import { createRoot } from 'react-dom/client';
import { RecoilRoot } from 'recoil';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MessageContext } from '~/Providers/MessageContext';
import TextPart from '~/components/Chat/Messages/Content/Parts/Text';
import ResultPanel from '~/components/Chat/ResultPanel';
import MainDeliveryStrip from '~/components/Chat/MainDeliveryStrip';
import store from '~/store';
import { initializeI18n } from '~/locales/i18n';
import '@librechat/client/style.css';
import '~/style/pico-workbench.css';
import '~/mobile.css';

await initializeI18n();
const root = createRoot(document.getElementById('root'));
const client = new QueryClient();
window.show = ({ text, streaming = false, user, file, strip }) => {
  root.render(
    <QueryClientProvider client={client}>
      <RecoilRoot key={user.id} initializeState={({ set }) => set(store.user, user)}>
        <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          {file ? (
            strip ? (
              <MainDeliveryStrip key={file.id} artifacts={[file]} />
            ) : (
              <ResultPanel key={file.id} picoArtifacts={[file]} />
            )
          ) : (
            <MessageContext.Provider value={{ isSubmitting: streaming, isLatestMessage: streaming }}>
              <TextPart text={text} showCursor={streaming} isCreatedByUser={false} />
            </MessageContext.Provider>
          )}
        </MemoryRouter>
      </RecoilRoot>
    </QueryClientProvider>,
  );
};
