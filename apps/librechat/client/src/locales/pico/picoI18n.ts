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
  return value && value !== 'en' ? value.replace(/_/g, '-') : undefined;
}

// Recoil and i18next both resolve the initial language on the same page.
const reportedReadFailures = new Set<string>();

function reportReadFailure(source: string, error: unknown) {
  if (!reportedReadFailures.has(source)) {
    reportedReadFailures.add(source);
    console.warn(`[i18n] Failed to read the language from ${source}`, error);
  }
}

function readCookieLocale() {
  try {
    return preferredLocale(Cookies.get('lang'));
  } catch (error) {
    reportReadFailure('cookie', error);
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
    reportReadFailure('localStorage', error);
    return null;
  }
}

function readPreferredLocale() {
  const cookie = readCookieLocale();
  const stored = readStoredLocale();
  // A previous partial write can leave the product default beside an explicit choice.
  return cookie && cookie !== PICO_DEFAULT_LOCALE ? cookie : stored ?? cookie;
}

export function resolvePicoInitialLocale(): string {
  return readPreferredLocale() ?? PICO_DEFAULT_LOCALE;
}

function writeLocalLocale(locale: string) {
  try {
    localStorage.setItem('lang', JSON.stringify(locale));
  } catch (error) {
    console.warn('[i18n] Failed to store the language in localStorage', error);
    // A stale explicit choice would take precedence over a newly selected Chinese cookie.
    const stored = readStoredLocale();
    if (stored && stored !== locale && readCookieLocale() === locale) {
      try {
        localStorage.removeItem('lang');
      } catch (removeError) {
        console.warn('[i18n] Failed to remove the stale language from localStorage', removeError);
      }
    }
  }
}

function writeCookieLocale(locale: string) {
  try {
    Cookies.set('lang', locale, { expires: 365, sameSite: 'Lax' });
  } catch (error) {
    console.warn('[i18n] Failed to set the language cookie', error);
  }
}

export function writeStoredLocale(locale: string): void {
  // The upstream language selectors also set the cookie before Recoil commits.
  if (readCookieLocale() !== locale) {
    writeCookieLocale(locale);
  }
  writeLocalLocale(locale);
}

/** Synchronize readable preferences with the choice resolved at startup. */
export function persistPicoDefaultLocale(initialLanguage: string): void {
  const cookie = readCookieLocale();
  const stored = readStoredLocale();
  const isExplicit = (value: string | null | undefined) => value && value !== PICO_DEFAULT_LOCALE;
  if (initialLanguage === PICO_DEFAULT_LOCALE && (isExplicit(cookie) || isExplicit(stored))) {
    return;
  }
  if (stored !== null && stored !== initialLanguage) {
    writeLocalLocale(initialLanguage);
  }
  if (cookie === undefined || (cookie === PICO_DEFAULT_LOCALE && cookie !== initialLanguage)) {
    writeCookieLocale(initialLanguage);
  }
}

export function syncPicoDocumentLanguage(locale: string, dir: string): void {
  if (typeof document === 'undefined') {
    return;
  }
  document.documentElement.lang = locale === PICO_DEFAULT_LOCALE ? 'zh-CN' : locale;
  document.documentElement.dir = dir;
}
