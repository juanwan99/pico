import translationEn from '~/locales/en/translation.json';
import { picoTranslationEn } from '~/locales/pico/picoI18n';
import { defaultNS } from '~/locales/i18n';

declare module 'i18next' {
  interface CustomTypeOptions {
    defaultNS: typeof defaultNS;
    resources: {
      translation: typeof translationEn & typeof picoTranslationEn;
    };
    strictKeyChecks: true;
  }
}
