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

// undefined is unset (including bare en); null is unreadable and must not be overwritten.
function preferredLocale(value: string | undefined) {
  return value && value !== 'en' ? value : undefined;
}

function readCookieLocale() {
  try {
    return preferredLocale(Cookies.get('lang'));
  } catch (error) {
    console.warn('[i18n] Failed to read the language cookie', error);
    return null;
  }
}

function readStoredLocale() {
  try {
    if (typeof localStorage === 'undefined') {
      return null;
    }
    // Recoil stores JSON-quoted language tags. Older values can be plain tags.
    return preferredLocale(localStorage.getItem('lang')?.replace(/^"(.*)"$/, '$1'));
  } catch (error) {
    console.warn('[i18n] Failed to read the language from localStorage', error);
    return null;
  }
}

export function resolvePicoInitialLocale(): string {
  const locale = readCookieLocale() ?? readStoredLocale();
  return locale?.replace(/_/g, '-') ?? PICO_DEFAULT_LOCALE;
}

export function storePicoLocale(locale: string): void {
  try {
    localStorage.setItem('lang', JSON.stringify(locale));
  } catch (error) {
    console.warn('[i18n] Failed to store the language in localStorage', error);
  }
}

/** Persist the product default so the next visit stays Chinese. */
export function persistPicoDefaultLocale(initialLanguage: string): void {
  if (initialLanguage !== PICO_DEFAULT_LOCALE) {
    return;
  }
  const cookie = readCookieLocale();
  const stored = readStoredLocale();
  const choice = cookie ?? stored;
  if (choice && choice !== PICO_DEFAULT_LOCALE) {
    return;
  }
  if (stored === undefined) {
    storePicoLocale(PICO_DEFAULT_LOCALE);
  }
  if (cookie === undefined && typeof document !== 'undefined') {
    try {
      document.cookie = `lang=${PICO_DEFAULT_LOCALE};path=/;max-age=31536000;SameSite=Lax`;
    } catch (error) {
      console.warn('[i18n] Failed to set the default language cookie', error);
    }
  }
}

export function syncPicoDocumentLanguage(locale: string, dir: string): void {
  if (typeof document === 'undefined') {
    return;
  }
  document.documentElement.lang = locale === PICO_DEFAULT_LOCALE ? 'zh-CN' : locale;
  document.documentElement.dir = dir;
}
