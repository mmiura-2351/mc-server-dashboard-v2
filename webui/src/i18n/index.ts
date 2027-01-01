import { en } from "./en.ts";
import { ja } from "./ja.ts";

// Keys are derived from the shipped English dictionary, so a missing key fails
// typecheck. No i18n library — WEBUI_SPEC.md Section 7.5 only requires that all
// strings sit behind a dictionary; English is shipped, Japanese is a sibling
// object with the same keys.
export type TranslationKey = keyof typeof en;

export type Language = "en" | "ja";

const dictionaries: Record<Language, Record<TranslationKey, string>> = {
  en,
  ja,
};

const STORAGE_KEY = "mcsd.lang";

// `t()` is called at module/render time across the whole app, so the active
// language is kept in a module-level variable rather than threaded through
// React context. A language switch persists the choice, updates this variable,
// and notifies subscribers so the app re-renders against the new dictionary —
// `App` renders its routes again (see subscribeLanguage / App.tsx) so
// every `t()` call re-evaluates.
//
// It does not call `location.reload()`: a reload tears down any in-flight
// session-refresh rotation, whose Set-Cookie can be dropped while the API has
// already committed the rotation, leaving a revoked refresh token in the cookie
// jar.
let currentLanguage: Language = "en";

// Subscribers notified when the active language changes (`App`, which renders
// its routes again so `t()` re-evaluates). A plain Set keeps this free of React;
// `useSyncExternalStore` in App.tsx adapts it.
const languageSubscribers = new Set<() => void>();

/** Subscribe to language changes; returns an unsubscribe function. */
export function subscribeLanguage(callback: () => void): () => void {
  languageSubscribers.add(callback);
  return () => {
    languageSubscribers.delete(callback);
  };
}

function detectLanguage(): Language {
  const stored = localStorage.getItem(STORAGE_KEY);
  if (stored === "en" || stored === "ja") {
    return stored;
  }
  return navigator.language.startsWith("ja") ? "ja" : "en";
}

// `<html lang>` names the active language too: a screen reader picks its voice by
// it, and a browser decides by it whether to offer a translation.
function activate(lang: Language): void {
  currentLanguage = lang;
  document.documentElement.lang = lang;
}

/** Resolve the active language on boot (localStorage override, else browser). */
export function initLanguage(): void {
  activate(detectLanguage());
}

export function getLanguage(): Language {
  return currentLanguage;
}

/**
 * Persist the chosen language and notify subscribers so the app re-renders
 * against the new dictionary. A no-op when the language is unchanged.
 */
export function setLanguage(lang: Language): void {
  if (lang === currentLanguage) {
    return;
  }
  localStorage.setItem(STORAGE_KEY, lang);
  activate(lang);
  for (const callback of languageSubscribers) {
    callback();
  }
}

/**
 * Look up a string in the active dictionary, optionally substituting `{token}`
 * placeholders from `params`. Keeping interpolation in `t()` lets a string
 * embed a runtime value (count/bytes/name) as one key in natural word order per
 * language, instead of concatenating fragment keys around the value in English
 * order (which Japanese cannot read naturally).
 *
 * Tokens with no matching param are left verbatim. Values are stringified.
 *
 * `{token:one|other}` picks a form by the number in `params[token]`: `one`
 * where the active language's plural rules say "one", `other` for every other
 * count, so English writes "{count} {count:file|files}". Japanese has one form
 * and writes the word alone.
 */
export function t(
  key: TranslationKey,
  params?: Record<string, string | number>,
): string {
  const template = dictionaries[currentLanguage][key];
  if (params === undefined) {
    return template;
  }
  return template.replace(
    /\{(\w+)(?::([^{}|]*)\|([^{}|]*))?\}/g,
    (match, token: string, one?: string, other?: string) => {
      if (!(token in params)) {
        return match;
      }
      if (one === undefined || other === undefined) {
        return String(params[token]);
      }
      const form = new Intl.PluralRules(currentLanguage).select(
        Number(params[token]),
      );
      return form === "one" ? one : other;
    },
  );
}
