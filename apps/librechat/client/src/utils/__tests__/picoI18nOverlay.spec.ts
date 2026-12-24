import { createHash } from 'crypto';
import { readFileSync } from 'fs';
import { resolve } from 'path';
import { runInNewContext } from 'vm';
import { createElement } from 'react';
import { RecoilRoot, useRecoilState } from 'recoil';
import { act, fireEvent, render, renderHook } from '@testing-library/react';
import language from '~/store/language';
import { LangSetting } from '~/components/Nav/Settings/controls';
import i18n, {
  changeLanguageSafely,
  detectInitialLanguage,
  initializeI18n,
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

jest.mock('@librechat/client', () => ({}));
jest.mock('~/store', () => jest.requireActual('~/store/language'));
jest.mock('~/components/Nav/SettingsTabs/ToggleSwitch', () => ({}));
jest.mock('~/components/Nav/SettingsTabs/General/Selectors', () => ({
  LangSelector: ({ langcode, onChange }) =>
    require('react').createElement('button', { onClick: () => onChange('fr-FR') }, langcode),
}));

function runLocaleBootstrap() {
  const html = readFileSync(resolve(__dirname, '../../../index.html'), 'utf8');
  const page = new DOMParser().parseFromString(html, 'text/html');
  expect(page.documentElement.lang).toBe('zh-CN');
  for (const script of Array.from(page.scripts)) {
    if (/['"]lang[='"]/.test(script.text)) {
      runInNewContext(script.text, { localStorage, document, console });
    }
  }
}

const canonicalDigest = (table: object) => {
  const hash = createHash('sha256');
  for (const key of Object.keys(table).sort()) {
    hash.update(`${key}\0${(table as Record<string, string>)[key]}\n`);
  }
  return hash.digest('hex');
};

// SHA-256 of canonical `key\0value\n` rows for the pre-migration active tables
// (everything in the old zh-Hans/en tables except the 28/10 dead Pico-only keys),
// plus 19 shared-component strings (#1743) and two shared-link deletion messages (#1689);
// zh-Hans then has 233 half-English backfill strings put fully into Chinese (#1808).
// Both locales describe the personal endpoint's daily allowance exemption (#2046).
const PRE_MIGRATION_ZH_ACTIVE_DIGEST =
  '69189e5674447f1a249f488f270520834296b3c451e1aab72588d18d4ecef113';
const PRE_MIGRATION_EN_ACTIVE_DIGEST =
  '8218f29acc0ca42a1cdb75d151339f4b0f5bc3fe074a947bf0441d4871467b9c';

describe('Pico i18n overlay', () => {
  afterEach(() => {
    jest.restoreAllMocks();
    window.localStorage.clear();
    document.cookie = 'lang=; max-age=0; path=/';
  });

  it('merges overlay layers with brand priority over upstream and backfill', () => {
    expect(Object.keys(upstreamZh).length).toBe(1390);
    expect(Object.keys(zhBackfill).length).toBe(721);
    expect(Object.keys(zhBrand).length).toBe(126);
    expect(Object.keys(enOverride).length).toBe(25);
    expect(Object.keys(picoTranslationZhHans).length).toBe(2116);
    expect(Object.keys(picoTranslationEn).length).toBe(2115);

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

  it.each([
    ['en', upstreamEn.com_ui_share_delete_error],
    ['zh-Hans', upstreamZh.com_ui_share_delete_error],
  ])('localizes a failed shared-link deletion in %s', async (locale, message) => {
    await changeLanguageSafely(locale);
    expect(i18n.t('com_ui_bulk_delete_error')).toBe(message);
  });

  it.each([
    ['en', 'No valid shared links to delete'],
    ['zh-Hans', '没有可删除的有效分享链接'],
  ])('localizes deletion of a shared link with an empty shareId in %s', async (locale, message) => {
    await changeLanguageSafely(locale);
    expect(i18n.t('com_ui_no_valid_items')).toBe(message);
  });

  const ownNames = ['com_nav_lang_norwegian_nynorsk', 'com_ui_skill_name_placeholder'] as const;

  function englishBackfillKeys(table: Record<string, string>) {
    // Match complete names. Only allow token units in counts, savings and balances.
    const names =
      /\b(?:Pico|API|MCP|OAuth|OpenAI|OpenID Connect|OpenID|AWS|Bedrock|Access Key ID|Secret|ID|Enter|URL|URI|JSON|YAML|Markdown|Mermaid|React|HTML|SVG|PDF|SKILL\.md|STT|OBO|ISO|UTC|Cmd|Ctrl|Alt|Esc|Claude|YouTube|Tavily|shadcn\/ui|Responses API|SSE|HTTPS|MB|KB)\b/g;
    return Object.entries(table)
      .filter(
        ([key, value]) => !ownNames.some((name) => key === name && value === upstreamEn[name]),
      )
      .filter(([, value]) =>
        /[A-Za-z]{2,}/.test(
          value
            .replace(/https?:\/\/\S*/g, '')
            .replace(/「Pro」/g, '')
            .replace(/\{\{\d+\}\} tokens\b|省 token\b|\bToken 余额/g, '')
            .replace(/\{\{[^}]*\}\}|\{[^}]*\}/g, '')
            .replace(names, '')
            .replace(/\.(?:zip|skill|md)\b/g, ''),
        ),
      )
      .map(([key]) => key);
  }

  it('keeps English words out of the Chinese backfill (#1808)', () => {
    expect(englishBackfillKeys(zhBackfill)).toEqual([]);
  });

  it.each(['暂无chats', '查看 Responses', '普通 Responses', 'Pro', 'Token', 'token', 'tokens'])(
    'flags ordinary English outside a name or unit in "%s"',
    (value) => {
      expect(englishBackfillKeys({ label: value })).toEqual(['label']);
    },
  );

  it('checks the rest of a label even when it contains an allowed name or unit', () => {
    expect(englishBackfillKeys({ label: 'Responses API 返回 Responses，已用 {{0}} tokens' })).toEqual([
      'label',
    ]);
  });

  it.each(ownNames)('does not exempt arbitrary text under %s', (key) => {
    expect(englishBackfillKeys({ [key]: '查看 chats' })).toEqual([key]);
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

  it.each([
    ['', 'zh-Hans'],
    ['en', 'zh-Hans'],
    ['en-US', 'en-US'],
    ['fr', 'fr'],
    ['zh-CN', 'zh-CN'],
  ])('reads the language cookie %p directly', (cookie, expected) => {
    document.cookie = `lang=${cookie}; path=/`;
    expect(resolvePicoInitialLocale()).toBe(expected);
  });

  it('falls back to zh-Hans for bare English and empty storage, keeping explicit locales', () => {
    expect(resolvePicoInitialLocale()).toBe('zh-Hans');
    expect(detectInitialLanguage()).toBe('zh-Hans');

    window.localStorage.setItem('lang', JSON.stringify('fr'));
    expect(detectInitialLanguage()).toBe('fr');

    window.localStorage.setItem('lang', JSON.stringify('en'));
    expect(detectInitialLanguage()).toBe('zh-Hans');

    window.localStorage.setItem('lang', JSON.stringify('en-US'));
    expect(detectInitialLanguage()).toBe('en');
  });

  it.each(['en-US', 'en-GB', 'en_AU'])('keeps explicit %s across a refresh', async (locale) => {
    localStorage.setItem('lang', JSON.stringify(locale));
    document.cookie = `lang=${locale}; path=/`;
    runLocaleBootstrap();
    expect(localStorage.getItem('lang')).toBe(JSON.stringify(locale));
    expect(document.cookie).toContain(`lang=${locale}`);
    await expect(initializeI18n()).resolves.toBe('en');
    expect(i18n.t('com_ui_task_input_placeholder')).toBe(enOverride.com_ui_task_input_placeholder);
  });

  it('keeps an explicit language cookie when local storage is empty', async () => {
    document.cookie = 'lang=en-US; path=/';
    runLocaleBootstrap();
    await expect(initializeI18n()).resolves.toBe('en');
  });

  it.each<[string, string | null, string, string]>([
    ['en_GB', null, 'en-GB', 'en'],
    ['en', 'fr_Latn_FR', 'fr-Latn-FR', 'fr'],
    ['en', 'fr-FR', 'fr-FR', 'fr'],
    ['en', 'en-US', 'en-US', 'en'],
    ['fr-FR', 'en', 'fr-FR', 'fr'],
    ['en-US', 'fr-FR', 'en-US', 'en'],
    ['zh-Hans', 'fr-FR', 'fr-FR', 'fr'],
    ['en-US', 'zh-Hans', 'en-US', 'en'],
  ])(
    'resolves cookie %s and storage %s consistently on refresh',
    async (cookie, stored, choice, locale) => {
      document.cookie = `lang=${cookie}; path=/`;
      if (stored !== null) {
        localStorage.setItem('lang', JSON.stringify(stored));
      }
      runLocaleBootstrap();
      await jest.isolateModulesAsync(async () => {
        const { snapshot_UNSTABLE } = await import('recoil');
        const { default: language } = await import('~/store/language');
        const lang = snapshot_UNSTABLE().getLoadable(language.lang).valueOrThrow();
        const createdAt = new Date(2026, 11, 15);
        expect(createdAt.toLocaleDateString(lang)).toBe(createdAt.toLocaleDateString(choice));
        expect(lang).toBe(choice);
      });
      await expect(initializeI18n()).resolves.toBe(locale);
      const saved = stored?.replace(/_/g, '-') === choice ? stored : choice;
      expect(localStorage.getItem('lang')).toBe(JSON.stringify(saved));
      expect(document.cookie).toContain(`lang=${cookie === 'en' || cookie === 'zh-Hans' ? choice : cookie}`);
    },
  );

  it('ignores a bare English cookie even before the bootstrap runs', () => {
    document.cookie = 'lang=en; path=/';
    localStorage.setItem('lang', JSON.stringify('fr-FR'));
    expect(detectInitialLanguage()).toBe('fr');
  });

  it('uses the stored choice when the cookie cannot be read', async () => {
    const error = new DOMException('Cookies blocked', 'SecurityError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    localStorage.setItem('lang', '"fr-FR"');
    jest.spyOn(document, 'cookie', 'get').mockImplementation(() => {
      throw error;
    });
    await jest.isolateModulesAsync(async () => {
      const { snapshot_UNSTABLE } = await import('recoil');
      const { default: language } = await import('~/store/language');
      expect(snapshot_UNSTABLE().getLoadable(language.lang).valueOrThrow()).toBe('fr-FR');
    });
    await expect(initializeI18n()).resolves.toBe('fr');
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    localStorage.clear();
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(localStorage.getItem('lang')).toBe('"zh-Hans"');
  });

  it('sets the default cookie when accessing localStorage throws', async () => {
    const error = new DOMException('Storage blocked', 'SecurityError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    jest.spyOn(window, 'localStorage', 'get').mockImplementation(() => {
      throw error;
    });
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(document.cookie).toContain('lang=zh-Hans');
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    expect(log).toHaveBeenCalledTimes(1);
  });

  it('warns once per blocked source when Recoil and i18n start together', async () => {
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    const blockedCookie = new DOMException('Cookies blocked', 'SecurityError');
    const blockedStorage = new DOMException('Storage blocked', 'SecurityError');
    jest.spyOn(document, 'cookie', 'get').mockImplementation(() => {
      throw blockedCookie;
    });
    jest.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw blockedStorage;
    });
    await jest.isolateModulesAsync(async () => {
      const { snapshot_UNSTABLE } = await import('recoil');
      const { default: language } = await import('~/store/language');
      const { initializeI18n } = await import('~/locales/i18n');
      expect(snapshot_UNSTABLE().getLoadable(language.lang).valueOrThrow()).toBe('zh-Hans');
      await expect(initializeI18n()).resolves.toBe('zh-Hans');
    });
    expect(log).toHaveBeenCalledWith(expect.any(String), blockedCookie);
    expect(log).toHaveBeenCalledWith(expect.any(String), blockedStorage);
    expect(log).toHaveBeenCalledTimes(2);
  });

  it('keeps a Recoil selection in storage when writing its cookie fails', async () => {
    document.cookie = 'lang=zh-Hans; path=/';
    const error = new DOMException('Cookies blocked', 'SecurityError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    const cookie = jest.spyOn(document, 'cookie', 'set').mockImplementation(() => {
      throw error;
    });
    const { result } = renderHook(() => useRecoilState(language.lang), { wrapper: RecoilRoot });
    act(() => result.current[1]('en-US'));
    expect(result.current[0]).toBe('en-US');
    expect(localStorage.getItem('lang')).toBe('"en-US"');
    expect(cookie).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    cookie.mockRestore();
    await expect(initializeI18n()).resolves.toBe('en');
    expect(document.cookie).toContain('lang=en-US');
  });

  it('keeps Chinese after switching from French when storage is full', async () => {
    const { result } = renderHook(() => useRecoilState(language.lang), { wrapper: RecoilRoot });
    act(() => result.current[1]('fr-FR'));
    expect(localStorage.getItem('lang')).toBe('"fr-FR"');
    const error = new DOMException('Storage full', 'QuotaExceededError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    const write = jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw error;
    });
    act(() => result.current[1]('zh-Hans'));
    expect(document.cookie).toContain('lang=zh-Hans');
    expect(write).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    expect(localStorage.getItem('lang')).toBeNull();
    write.mockRestore();
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(localStorage.getItem('lang')).toBe('"zh-Hans"');
  });

  it('retains the winning English choice when the cookie later expires', async () => {
    document.cookie = 'lang=en-US; path=/';
    localStorage.setItem('lang', '"fr-FR"');
    const write = jest.spyOn(Storage.prototype, 'setItem');
    const cookie = jest.spyOn(document, 'cookie', 'set');
    await expect(initializeI18n()).resolves.toBe('en');
    await initializeI18n();
    expect(cookie).not.toHaveBeenCalled();
    expect(write).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem('lang')).toBe('"en-US"');
    document.cookie = 'lang=; max-age=0; path=/';
    await expect(initializeI18n()).resolves.toBe('en');
    expect(document.cookie).toContain('lang=en-US');
  });

  it('keeps the settings language and cookie when a Recoil write exceeds quota', async () => {
    const error = new DOMException('Storage full', 'QuotaExceededError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    localStorage.setItem('lang', '"zh-Hans"');
    const cookie = jest.spyOn(document, 'cookie', 'set');
    const write = jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw error;
    });
    const view = render(createElement(RecoilRoot, null, createElement(LangSetting)));
    fireEvent.click(view.getByRole('button'));
    expect(view.getByRole('button').textContent).toBe('fr-FR');
    expect(document.cookie).toContain('lang=fr-FR');
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    expect(log).toHaveBeenCalledTimes(1);
    expect(cookie).toHaveBeenCalledTimes(1);
    expect(write).toHaveBeenCalledTimes(1);
    write.mockRestore();
    await expect(initializeI18n()).resolves.toBe('fr');
    expect(localStorage.getItem('lang')).toBe('"fr-FR"');
    expect(cookie).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['zh-Hans', '', 0, 1],
    ['zh-Hans', 'en', 0, 1],
    ['', 'zh-Hans', 1, 0],
    ['en', 'zh-Hans', 1, 0],
  ] as const)('fills only the missing default for cookie %s and storage %s', async (
    cookie, stored, cookieWrites, storageWrites,
  ) => {
    if (cookie) {
      document.cookie = `lang=${cookie}; path=/`;
    }
    if (stored) {
      localStorage.setItem('lang', JSON.stringify(stored));
    }
    const setCookie = jest.spyOn(document, 'cookie', 'set');
    const write = jest.spyOn(Storage.prototype, 'setItem');
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(document.cookie).toContain('lang=zh-Hans');
    expect(localStorage.getItem('lang')).toBe('"zh-Hans"');
    await initializeI18n();
    expect(setCookie).toHaveBeenCalledTimes(cookieWrites);
    expect(write).toHaveBeenCalledTimes(storageWrites);
  });

  it.each([null, '', '""', 'en', '"en"'])('boots in Chinese for stored %p', async (stored) => {
    if (stored !== null) {
      localStorage.setItem('lang', stored);
    }
    const write = jest.spyOn(Storage.prototype, 'setItem');
    const cookie = jest.spyOn(document, 'cookie', 'set');
    runLocaleBootstrap();
    expect(write).not.toHaveBeenCalled();
    expect(cookie).not.toHaveBeenCalled();
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(write).toHaveBeenCalledTimes(1);
    expect(cookie).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem('lang')).toBe('"zh-Hans"');
    expect(document.cookie).toContain('lang=zh-Hans');
  });

  it('attempts storage once and still sets the cookie when quota is exhausted', async () => {
    const error = new DOMException('Storage full', 'QuotaExceededError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    const write = jest.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw error;
    });
    runLocaleBootstrap();
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(i18n.language).toBe('zh-Hans');
    expect(write).toHaveBeenCalledTimes(1);
    expect(localStorage.getItem('lang')).toBeNull();
    expect(document.cookie).toContain('lang=zh-Hans');
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    write.mockRestore();
    const cookie = jest.spyOn(document, 'cookie', 'set');
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(localStorage.getItem('lang')).toBe('"zh-Hans"');
    expect(cookie).not.toHaveBeenCalled();
    expect(log).toHaveBeenCalledTimes(1);
  });

  it('keeps the stored and in-memory default when the cookie write fails', async () => {
    const error = new DOMException('Cookies blocked', 'SecurityError');
    const log = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    const cookie = jest.spyOn(document, 'cookie', 'set').mockImplementation(() => {
      throw error;
    });
    runLocaleBootstrap();
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(i18n.language).toBe('zh-Hans');
    expect(localStorage.getItem('lang')).toBe('"zh-Hans"');
    expect(cookie).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
    cookie.mockRestore();
    const write = jest.spyOn(Storage.prototype, 'setItem');
    await expect(initializeI18n()).resolves.toBe('zh-Hans');
    expect(document.cookie).toContain('lang=zh-Hans');
    expect(write).not.toHaveBeenCalled();
    expect(log).toHaveBeenCalledTimes(1);
  });

  it('persists only the product default without clobbering explicit choices', () => {
    window.localStorage.setItem('lang', '"fr"');
    persistPicoDefaultLocale('zh-Hans');
    expect(window.localStorage.getItem('lang')).toBe('"fr"');
    expect(document.cookie).toBe('');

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
