import translationEn from '../en/translation.json';
import translationZhHans from '../zh-Hans/translation.json';
import picoEnOverride from './en.override.json';
import picoZhHansBackfill from './zh-Hans.upstream-backfill.json';
import picoZhHansBrand from './zh-Hans.brand.json';

/** Pico product default locale (Simplified Chinese, not browser English). */
export const PICO_DEFAULT_LOCALE = 'zh-Hans' as const;

/**
 * Merged runtime bundles = upstream LibreChat tables + Pico overlay layers.
 * Precedence (low -> high): upstream < upstream backfill < Pico brand/wording.
 */
export const picoTranslationEn = {
  ...translationEn,
  ...picoEnOverride,
};

export const picoTranslationZhHans = {
  ...translationZhHans,
  ...picoZhHansBackfill,
  ...picoZhHansBrand,
};

const BARE_ENGLISH_LOCALES = new Set(['en', 'en-us', 'en-gb']);

/**
 * Prefer an explicit user choice; otherwise Pico ships in Simplified Chinese.
 * Sandbox / Playwright often leave bare `en` — treat it as unset for product.
 */
export function resolvePicoInitialLocale(candidate?: string | null): string {
  if (!candidate) {
    return PICO_DEFAULT_LOCALE;
  }
  const normalized = String(candidate).replace(/_/g, '-').toLowerCase();
  if (BARE_ENGLISH_LOCALES.has(normalized)) {
    return PICO_DEFAULT_LOCALE;
  }
  return String(candidate);
}

/** Persist the product default so the next visit stays Chinese. */
export function persistPicoDefaultLocale(initialLanguage: string): void {
  if (typeof localStorage === 'undefined' || initialLanguage !== PICO_DEFAULT_LOCALE) {
    return;
  }
  try {
    const raw = localStorage.getItem('lang');
    if (!raw || raw === '"en"' || raw === 'en') {
      localStorage.setItem('lang', JSON.stringify(PICO_DEFAULT_LOCALE));
    }
  } catch {
    /* Storage can throw in private mode; the in-memory default still applies. */
  }
}

export function syncPicoDocumentLanguage(locale: string, dir: string): void {
  if (typeof document === 'undefined') {
    return;
  }
  document.documentElement.lang = locale === PICO_DEFAULT_LOCALE ? 'zh-CN' : locale;
  document.documentElement.dir = dir;
}
