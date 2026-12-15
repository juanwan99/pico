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

/** Check before normalization: the English selector saves en-US, not bare en. */
export function resolvePicoInitialLocale(candidate?: string | null): string {
  return !candidate || candidate === 'en' ? PICO_DEFAULT_LOCALE : candidate;
}

/** Persist the product default so the next visit stays Chinese. */
export function persistPicoDefaultLocale(initialLanguage: string): void {
  if (typeof localStorage === 'undefined' || initialLanguage !== PICO_DEFAULT_LOCALE) {
    return;
  }
  try {
    const raw = localStorage.getItem('lang');
    if (!raw || raw === '""' || raw === '"en"' || raw === 'en') {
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
