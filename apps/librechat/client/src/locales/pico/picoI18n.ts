import Cookies from 'js-cookie';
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

// A bare en in either source is unset. Explicit English is saved as en-US.
function readPreferredLocale(cookie: string | null | undefined = Cookies.get('lang')) {
  if (cookie && cookie !== 'en') {
    return cookie;
  }
  if (typeof localStorage === 'undefined') {
    return undefined;
  }
  // Recoil stores JSON-quoted language tags. Older values can be plain tags.
  const stored = localStorage.getItem('lang')?.replace(/^"(.*)"$/, '$1');
  return stored && stored !== 'en' ? stored : undefined;
}

export function resolvePicoInitialLocale(cookie?: string | null): string {
  return readPreferredLocale(cookie) ?? PICO_DEFAULT_LOCALE;
}

/** Persist the product default so the next visit stays Chinese. */
export function persistPicoDefaultLocale(initialLanguage: string): void {
  if (typeof localStorage === 'undefined' || initialLanguage !== PICO_DEFAULT_LOCALE) {
    return;
  }
  try {
    if (!readPreferredLocale()) {
      localStorage.setItem('lang', JSON.stringify(PICO_DEFAULT_LOCALE));
    }
  } catch (error) {
    console.error('[i18n] Failed to persist the default language', error);
  }
}

export function syncPicoDocumentLanguage(locale: string, dir: string): void {
  if (typeof document === 'undefined') {
    return;
  }
  document.documentElement.lang = locale === PICO_DEFAULT_LOCALE ? 'zh-CN' : locale;
  document.documentElement.dir = dir;
}
