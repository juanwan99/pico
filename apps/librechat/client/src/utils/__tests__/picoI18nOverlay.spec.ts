import { createHash } from 'crypto';
import i18n, {
  changeLanguageSafely,
  detectInitialLanguage,
  syncDocumentLanguage,
} from '~/locales/i18n';
import {
  PICO_DEFAULT_LOCALE,
  persistPicoDefaultLocale,
  picoTranslationEn,
  picoTranslationZhHans,
  resolvePicoInitialLocale,
  syncPicoDocumentLanguage,
} from '~/locales/pico/picoI18n';
import enOverride from '~/locales/pico/en.override.json';
import zhBrand from '~/locales/pico/zh-Hans.brand.json';
import zhBackfill from '~/locales/pico/zh-Hans.upstream-backfill.json';
import upstreamEn from '~/locales/en/translation.json';
import upstreamZh from '~/locales/zh-Hans/translation.json';

const canonicalDigest = (table: object) => {
  const hash = createHash('sha256');
  for (const key of Object.keys(table).sort()) {
    hash.update(`${key}\0${(table as Record<string, string>)[key]}\n`);
  }
  return hash.digest('hex');
};

// SHA-256 of canonical `key\0value\n` rows for the pre-migration active tables
// (everything in the old zh-Hans/en tables except the 28/10 dead Pico-only keys).
const PRE_MIGRATION_ZH_ACTIVE_DIGEST =
  '8352dbd570e2efce45f880f27e8a387afd14f26f8c29ddd27c48953d6365f05a';
const PRE_MIGRATION_EN_ACTIVE_DIGEST =
  '0d79e5aa089a98685b0319ad53456e566544aac252a592fe51415bfe93ad28e6';

describe('Pico i18n overlay', () => {
  afterEach(() => {
    window.localStorage.clear();
  });

  it('merges overlay layers with brand priority over upstream and backfill', () => {
    expect(Object.keys(upstreamZh).length).toBe(1390);
    expect(Object.keys(zhBackfill).length).toBe(702);
    expect(Object.keys(zhBrand).length).toBe(124);
    expect(Object.keys(enOverride).length).toBe(4);
    expect(Object.keys(picoTranslationZhHans).length).toBe(2095);
    expect(Object.keys(picoTranslationEn).length).toBe(2094);

    for (const key of Object.keys(zhBackfill)) {
      expect((upstreamZh as Record<string, string>)[key]).toBeUndefined();
      expect((picoTranslationZhHans as Record<string, string>)[key]).toBe(
        (zhBackfill as Record<string, string>)[key],
      );
    }

    for (const key of Object.keys(upstreamZh)) {
      const expected =
        (zhBrand as Record<string, string>)[key] ??
        (upstreamZh as Record<string, string>)[key];
      expect((picoTranslationZhHans as Record<string, string>)[key]).toBe(expected);
    }

    for (const key of Object.keys(zhBrand)) {
      expect((picoTranslationZhHans as Record<string, string>)[key]).toBe(
        (zhBrand as Record<string, string>)[key],
      );
    }

    for (const key of Object.keys(upstreamEn)) {
      const expected =
        (enOverride as Record<string, string>)[key] ??
        (upstreamEn as Record<string, string>)[key];
      expect((picoTranslationEn as Record<string, string>)[key]).toBe(expected);
    }
    for (const key of Object.keys(enOverride)) {
      expect((picoTranslationEn as Record<string, string>)[key]).toBe(
        (enOverride as Record<string, string>)[key],
      );
    }
  });

  it('matches pre-migration translations for every active key', () => {
    expect(canonicalDigest(picoTranslationZhHans)).toBe(PRE_MIGRATION_ZH_ACTIVE_DIGEST);
    expect(canonicalDigest(picoTranslationEn)).toBe(PRE_MIGRATION_EN_ACTIVE_DIGEST);

    expect(PICO_DEFAULT_LOCALE).toBe('zh-Hans');
    expect(picoTranslationZhHans.com_nav_stop_generating).toBe(
      zhBrand.com_nav_stop_generating,
    );
    expect(picoTranslationZhHans.com_nav_stop_generating).not.toBe(
      (upstreamZh as Record<string, string>).com_nav_stop_generating,
    );
    expect(picoTranslationEn.com_nav_stop_generating).toBe(
      enOverride.com_nav_stop_generating,
    );
    expect(picoTranslationEn.com_nav_stop_generating).not.toBe(
      (upstreamEn as Record<string, string>).com_nav_stop_generating,
    );
  });

  it('falls back to zh-Hans for bare English and empty storage, keeping explicit locales', () => {
    expect(resolvePicoInitialLocale(undefined)).toBe('zh-Hans');
    expect(resolvePicoInitialLocale(null)).toBe('zh-Hans');
    expect(resolvePicoInitialLocale('')).toBe('zh-Hans');
    expect(resolvePicoInitialLocale('en')).toBe('zh-Hans');
    expect(resolvePicoInitialLocale('en-US')).toBe('zh-Hans');
    expect(resolvePicoInitialLocale('en_GB')).toBe('zh-Hans');
    expect(resolvePicoInitialLocale('fr')).toBe('fr');
    expect(resolvePicoInitialLocale('zh-CN')).toBe('zh-CN');

    window.localStorage.clear();
    document.cookie = 'lang=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/';
    expect(detectInitialLanguage()).toBe('zh-Hans');

    window.localStorage.setItem('lang', JSON.stringify('fr'));
    expect(detectInitialLanguage()).toBe('fr');

    window.localStorage.setItem('lang', JSON.stringify('en'));
    expect(detectInitialLanguage()).toBe('zh-Hans');

    window.localStorage.setItem('lang', JSON.stringify('en-US'));
    expect(detectInitialLanguage()).toBe('zh-Hans');
  });

  it('persists only the product default without clobbering explicit choices', () => {
    window.localStorage.clear();
    persistPicoDefaultLocale('zh-Hans');
    expect(window.localStorage.getItem('lang')).toBe('"zh-Hans"');

    window.localStorage.setItem('lang', '"en"');
    persistPicoDefaultLocale('zh-Hans');
    expect(window.localStorage.getItem('lang')).toBe('"zh-Hans"');

    window.localStorage.setItem('lang', '"fr"');
    persistPicoDefaultLocale('zh-Hans');
    expect(window.localStorage.getItem('lang')).toBe('"fr"');

    persistPicoDefaultLocale('fr');
    expect(window.localStorage.getItem('lang')).toBe('"fr"');
  });

  it('keeps active Pico keys across explicit language switches', async () => {
    await expect(changeLanguageSafely('en')).resolves.toBe('en');
    expect(i18n.t('com_ui_task_input_placeholder')).toBe(
      enOverride.com_ui_task_input_placeholder,
    );
    expect(i18n.t('com_ui_settings_label_my_model_endpoint')).toBe(
      enOverride.com_ui_settings_label_my_model_endpoint,
    );
    expect(i18n.t('com_ui_my_model_endpoint_description')).toBe(
      enOverride.com_ui_my_model_endpoint_description,
    );
    expect(i18n.t('com_nav_stop_generating')).toBe(enOverride.com_nav_stop_generating);

    await expect(changeLanguageSafely('zh-Hans')).resolves.toBe('zh-Hans');
    expect(i18n.t('com_ui_task_input_placeholder')).toBe(
      zhBrand.com_ui_task_input_placeholder,
    );
    expect(i18n.t('com_ui_settings_label_my_model_endpoint')).toBe(
      zhBrand.com_ui_settings_label_my_model_endpoint,
    );
    expect(i18n.t('com_ui_my_model_endpoint_description')).toBe(
      zhBrand.com_ui_my_model_endpoint_description,
    );
    expect(i18n.t('com_nav_stop_generating')).toBe(zhBrand.com_nav_stop_generating);
    expect(document.documentElement.lang).toBe('zh-CN');
  });

  it('syncs document language and direction through the Pico helper', () => {
    syncPicoDocumentLanguage('zh-Hans', 'ltr');
    expect(document.documentElement.lang).toBe('zh-CN');
    expect(document.documentElement.dir).toBe('ltr');

    syncPicoDocumentLanguage('ar', 'rtl');
    expect(document.documentElement.lang).toBe('ar');
    expect(document.documentElement.dir).toBe('rtl');

    syncDocumentLanguage('zh-Hans');
    expect(document.documentElement.lang).toBe('zh-CN');
    expect(document.documentElement.dir).toBe('ltr');
  });
});
