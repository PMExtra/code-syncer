// Every text of the interface comes from here (REQ-UI-01, design §15.1).
import elementZhCn from "element-plus/es/locale/lang/zh-cn";
import type { Language } from "element-plus/es/locale";
import { createI18n } from "vue-i18n";

import { ApiError } from "@/api/client";
import zhCN from "@/locales/zh-CN.json";

export type MessageSchema = typeof zhCN;

export const LOCALES = ["zh-CN"] as const;
export type Locale = (typeof LOCALES)[number];
const DEFAULT_LOCALE: Locale = "zh-CN";
const STORAGE_KEY = "code-syncer.locale";

export const elementLocales: Record<Locale, Language> = { "zh-CN": elementZhCn };

/** The locale chosen in this browser, else the browser's language, else the default. */
export function pickLocale(
  stored: string | null = localStorage.getItem(STORAGE_KEY),
  preferred: readonly string[] = navigator.languages ?? [],
): Locale {
  const known = (tag: string | null | undefined): Locale | undefined =>
    LOCALES.find((l) => l === tag) ??
    LOCALES.find((l) => tag && l.split("-")[0] === tag.split("-")[0]);
  return known(stored) ?? preferred.map(known).find(Boolean) ?? DEFAULT_LOCALE;
}

export const i18n = createI18n<[MessageSchema], Locale, false>({
  legacy: false,
  locale: pickLocale(),
  fallbackLocale: DEFAULT_LOCALE,
  messages: { "zh-CN": zhCN },
});

/** A localized text for an API error: by its code, else the Server's own message. */
export function errorText(error: unknown): string {
  const { t, te } = i18n.global;
  if (error instanceof ApiError) {
    const key = `errors.${error.code}`;
    if (te(key)) return t(key, { message: error.message });
    return error.message || t("errors.unknown");
  }
  return error instanceof Error && error.message ? error.message : t("errors.unknown");
}

/** The localized text of an error code from a run, a result or a probe. */
export function codeText(code: string | null | undefined, message = ""): string {
  return code ? errorText(new ApiError(0, code, message)) : "";
}
