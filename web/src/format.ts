// Dates, times and numbers in the interface's language (REQ-UI-01).
import { i18n } from "@/i18n";

const locale = () => i18n.global.locale.value;

export function dateTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const value = new Date(iso);
  if (Number.isNaN(value.getTime())) return iso;
  return new Intl.DateTimeFormat(locale(), {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(value);
}

export function number(value: number): string {
  return new Intl.NumberFormat(locale()).format(value);
}

/** How long something took, e.g. "1分钟 5秒", in the current language. */
export function duration(startIso: string | null, endIso: string | null): string {
  if (!startIso || !endIso) return "";
  const seconds = Math.max(0, Math.round((Date.parse(endIso) - Date.parse(startIso)) / 1000));
  const parts: string[] = [];
  const units: [number, Intl.NumberFormatOptions["unit"]][] = [
    [Math.floor(seconds / 3600), "hour"],
    [Math.floor((seconds % 3600) / 60), "minute"],
    [seconds % 60, "second"],
  ];
  for (const [amount, unit] of units) {
    if (amount > 0 || (unit === "second" && parts.length === 0)) {
      parts.push(
        new Intl.NumberFormat(locale(), { style: "unit", unit, unitDisplay: "short" }).format(amount),
      );
    }
  }
  return parts.join(" ");
}

export function shortSha(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 10) : "";
}
