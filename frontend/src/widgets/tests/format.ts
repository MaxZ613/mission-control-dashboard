import { DASH } from "@/lib/format";

/**
 * A test run's duration: `0.4s` and `9.6s` (tenths under ten seconds), `42s`, `5m 12s` (`5m` when the seconds are
 * zero), `1h 4m` (`2h` when the minutes are zero). Rounded down. Negative, NaN or infinite gives DASH. (`src/lib` has
 * no duration formatter; this one lives with its only user.)
 */
export function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return DASH;
  if (seconds < 10) return `${(Math.floor(seconds * 10) / 10).toFixed(1)}s`;
  const total = Math.floor(seconds);
  if (total < 60) return `${String(total)}s`;
  const join = (major: number, majorUnit: string, minor: number, minorUnit: string) =>
    minor === 0
      ? `${String(major)}${majorUnit}`
      : `${String(major)}${majorUnit} ${String(minor)}${minorUnit}`;
  if (total < 3600) return join(Math.floor(total / 60), "m", total % 60, "s");
  return join(Math.floor(total / 3600), "h", Math.floor((total % 3600) / 60), "m");
}

/** "412 passed · 3 failed · 1 error": passed always, failed and errors when there are any. */
export function countsText(run: { passed: number; failed: number; errors: number }): string {
  const parts = [`${String(run.passed)} passed`];
  if (run.failed > 0) parts.push(`${String(run.failed)} failed`);
  if (run.errors > 0) parts.push(`${String(run.errors)} ${run.errors === 1 ? "error" : "errors"}`);
  return parts.join(" · ");
}
