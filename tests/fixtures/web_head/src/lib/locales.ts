/**
 * Single source of truth for languages.
 * To launch a language: set `enabled: true`, translate src/messages/<code>.json
 * (missing keys fall back to English) and add localized content in src/data/*.
 */
export const LOCALE_CONFIG = {
  en: { label: "English", hreflang: "en", intl: "en-US", og: "en_US", dir: "ltr", enabled: true },
  tr: { label: "Türkçe", hreflang: "tr", intl: "tr-TR", og: "tr_TR", dir: "ltr", enabled: true },
  es: { label: "Español", hreflang: "es", intl: "es-ES", og: "es_ES", dir: "ltr", enabled: false },
  de: { label: "Deutsch", hreflang: "de", intl: "de-DE", og: "de_DE", dir: "ltr", enabled: false },
  fr: { label: "Français", hreflang: "fr", intl: "fr-FR", og: "fr_FR", dir: "ltr", enabled: false },
} as const;

export type Locale = keyof typeof LOCALE_CONFIG;
export const ALL_LOCALES = Object.keys(LOCALE_CONFIG) as Locale[];
export const DEFAULT_LOCALE: Locale = "en";
/** false: "/" always opens English unless the visitor picked a language. true: also use the browser language. */
export const AUTO_DETECT_LANGUAGE = false;

export const locales = (Object.keys(LOCALE_CONFIG) as Locale[]).filter((l) => LOCALE_CONFIG[l].enabled);
export const isLocale = (l: string): l is Locale => (locales as string[]).includes(l);

export type Localized<T> = { en: T } & Partial<Record<Locale, T>>;
/** Pick a localized value, falling back to English, then to `fallback`. */
export const loc = <T,>(v: Partial<Record<Locale, T>> | undefined, locale: Locale, fallback: T): T =>
  (v?.[locale] || v?.en || fallback) as T;
