/**
 * Display formatters. None reads a clock or any global: values (and `now`) come in as arguments. Non-finite input never
 * throws: every function returns DASH for NaN and the infinities unless its doc says otherwise.
 */

export const DASH = "—";
/** U+2212, as in the mockup, rather than a hyphen. */
export const MINUS = "−";

const KB = 1024;
const MB = KB * 1024;
const GB = MB * 1024;

/**
 * `toFixed` for digits 0 or 1 with Python's rounding: exact binary ties go to the even digit (Python's format spec),
 * where JavaScript's `toFixed` goes up. Only a few binary fractions are exact ties (x.5 for 0 digits, x.25 and x.75
 * for 1), and for those the scaling below is exact.
 */
function fixedHalfEven(x: number, digits: 0 | 1): string {
  // x * 2 and x * 4 are exact in binary floating point, so these integer tests find true ties and nothing else.
  const isTie =
    digits === 0
      ? Number.isInteger(x * 2) && (x * 2) % 2 === 1
      : Number.isInteger(x * 4) && (x * 4) % 2 === 1;
  if (!isTie) return x.toFixed(digits);
  const floor = Math.floor(x * 10 ** digits);
  const rounded = floor % 2 === 0 ? floor : floor + 1;
  return (rounded / 10 ** digits).toFixed(digits);
}

/**
 * V1's `format_bytes_rate` (modules/system_module.py): GB/s and MB/s with one decimal, KB/s and B/s with none.
 * Negative input is shown as 0 B/s (a rate cannot be negative); non-finite input gives DASH.
 */
export function bytesRate(bytesPerSecond: number): string {
  if (!Number.isFinite(bytesPerSecond)) return DASH;
  const bps = Math.max(0, bytesPerSecond);
  if (bps >= GB) return `${fixedHalfEven(bps / GB, 1)} GB/s`;
  if (bps >= MB) return `${fixedHalfEven(bps / MB, 1)} MB/s`;
  if (bps >= KB) return `${fixedHalfEven(bps / KB, 0)} KB/s`;
  return `${fixedHalfEven(bps, 0)} B/s`;
}

const COMPACT_UNITS = ["", "K", "M", "B", "T"] as const;

/**
 * `412K`, `41.2M`, `1.0B`: one decimal below 100 of a unit, none from 100. Below 1000 the number is shown rounded and
 * unitless. A value that rounds up to 1000 of a unit moves to the next unit (999 999 is `1.0M`).
 */
export function compact(n: number): string {
  if (!Number.isFinite(n)) return DASH;
  const sign = n < 0 ? MINUS : "";
  let value = Math.abs(n);
  let unit = 0;
  while (unit < COMPACT_UNITS.length - 1 && Math.round(value) >= 1000) {
    value /= 1000;
    unit += 1;
  }
  if (unit === 0) return Math.round(value) === 0 ? "0" : `${sign}${String(Math.round(value))}`;
  let digits = Number(value.toFixed(1)) >= 100 ? 0 : 1;
  if (Number(value.toFixed(digits)) >= 1000 && unit < COMPACT_UNITS.length - 1) {
    value /= 1000;
    unit += 1;
    digits = 1;
  }
  return `${sign}${value.toFixed(digits)}${COMPACT_UNITS[unit] ?? ""}`;
}

/** `71%`, or `71.4%` with digits = 1. A negative zero never shows its sign. */
export function percent(n: number, digits = 0): string {
  if (!Number.isFinite(n)) return DASH;
  const text = n.toFixed(digits);
  return `${Number(text) === 0 ? text.replace("-", "") : text}%`;
}

/** `$693.38`, with thousands separators; a negative amount is `−$5.00`. */
export function money(n: number): string {
  if (!Number.isFinite(n)) return DASH;
  const text = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${n < 0 && Number(text.replace(/,/g, "")) !== 0 ? MINUS : ""}$${text}`;
}

/** `+0.8%` and `−0.3%` (a real minus sign). A value that rounds to zero is `0.0%`, unsigned. */
export function signedPercent(n: number, digits = 1): string {
  if (!Number.isFinite(n)) return DASH;
  const text = Math.abs(n).toFixed(digits);
  if (Number(text) === 0) return `${text}%`;
  return `${n < 0 ? MINUS : "+"}${text}%`;
}

/**
 * A chart point's local time: `14:35` (24 h), with the weekday first (`Thu 14:35`) when `withDay` is set. `epochSeconds`
 * is whole seconds since 1970; an unusable value gives DASH.
 */
export function clockTime(epochSeconds: number, withDay = false): string {
  const date = new Date(epochSeconds * 1000);
  if (!Number.isFinite(date.getTime())) return DASH;
  const hhmm = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  return withDay ? `${date.toLocaleDateString("en-US", { weekday: "short" })} ${hhmm}` : hhmm;
}

export type TimeInput = Date | number | string;

function toMs(value: TimeInput): number {
  return value instanceof Date ? value.getTime() : typeof value === "number" ? value : Date.parse(value);
}

/**
 * `58 s ago`, `5 min ago`, `3 h ago`, `2 d ago` (rounded down; under a minute is seconds, under an hour minutes, under
 * a day hours). `from` and `now` are epoch milliseconds, Dates or ISO strings. A `from` in the future (clock skew) is
 * `0 s ago`; an unparseable input gives DASH.
 */
export function timeAgo(from: TimeInput, now: TimeInput): string {
  const seconds = Math.floor((toMs(now) - toMs(from)) / 1000);
  if (!Number.isFinite(seconds)) return DASH;
  if (seconds < 60) return `${String(Math.max(0, seconds))} s ago`;
  if (seconds < 3600) return `${String(Math.floor(seconds / 60))} min ago`;
  if (seconds < 86_400) return `${String(Math.floor(seconds / 3600))} h ago`;
  return `${String(Math.floor(seconds / 86_400))} d ago`;
}

/**
 * The mockup's style, rounded down: `1d 14h`, `6d` (a zero second part is dropped), `2h 17m`, `45m`, `30s`.
 * From a day it is days and hours, from an hour hours and minutes, from a minute minutes only, else seconds.
 * Zero, negative and NaN give `0s`; infinity gives DASH.
 */
export function countdown(seconds: number): string {
  if (seconds === Infinity) return DASH;
  if (Number.isNaN(seconds) || seconds < 1) return "0s";
  const total = Math.floor(seconds);
  const join = (major: number, majorUnit: string, minor: number, minorUnit: string) =>
    minor === 0
      ? `${String(major)}${majorUnit}`
      : `${String(major)}${majorUnit} ${String(minor)}${minorUnit}`;
  if (total >= 86_400) return join(Math.floor(total / 86_400), "d", Math.floor((total % 86_400) / 3600), "h");
  if (total >= 3600) return join(Math.floor(total / 3600), "h", Math.floor((total % 3600) / 60), "m");
  if (total >= 60) return `${String(Math.floor(total / 60))}m`;
  return `${String(total)}s`;
}
