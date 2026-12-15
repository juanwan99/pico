import { atom } from 'recoil';
import { PICO_DEFAULT_LOCALE, resolvePicoInitialLocale } from '~/locales/pico/picoI18n';

export { PICO_DEFAULT_LOCALE };

// atomWithLocalStorage would replace the resolved cookie choice with the raw stored value.
const lang = atom<string>({
  key: 'lang',
  default: resolvePicoInitialLocale(),
  effects: [
    ({ onSet }) => {
      onSet((value) => localStorage.setItem('lang', JSON.stringify(value)));
    },
  ],
});
const languageLoading = atom<boolean>({
  key: 'languageLoading',
  default: false,
});

export default { lang, languageLoading };
