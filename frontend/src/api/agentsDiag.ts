/**
 * Stage 4 HC-lag: the webview's counters for the agents change notices (docs/briefs/s4-hc-lag-report.md). The notices
 * connection posts them to `POST /api/agents/diag` once a minute, so backend.log has the client's line next to the
 * stream's own and one hand check shows which hop drops the notices. Counts and durations only: never a run, a title,
 * a path or an id. The field list is server.py's (core/agents/stream_diag.py CLIENT_FIELDS), in the same order.
 */

export const DIAG_FIELDS = [
  "interval_s",
  "notices",
  "pings",
  "refetches",
  "deferred",
  "fetch_ok",
  "fetch_aborted",
  "fetch_failed",
  "fetch_max_ms",
  "fetch_slow",
  "opens",
  "errors",
  "tickets",
  "ticket_failures",
  "watchdog",
  "state",
] as const;
export type DiagReport = Record<(typeof DIAG_FIELDS)[number], number>;

/** What is counted per interval (the rest of the report is derived). */
export type DiagCounter =
  | "notices"
  | "pings"
  | "refetches"
  | "deferred"
  | "opens"
  | "errors"
  | "tickets"
  | "ticket_failures"
  | "watchdog";

/** The notices connection: 0 connecting, 1 open, 2 closed, 3 none (between retries, or never opened). */
export type DiagState = 0 | 1 | 2 | 3;

const MAX = 1_000_000_000; // the server's bound per field

function zero(): Record<DiagCounter, number> {
  return {
    notices: 0,
    pings: 0,
    refetches: 0,
    deferred: 0,
    opens: 0,
    errors: 0,
    tickets: 0,
    ticket_failures: 0,
    watchdog: 0,
  };
}

let counts = zero();
/** A fetch longer than this is slow: a notice comes about once a second while an agent works (core/agents poll_s). */
export const SLOW_FETCH_MS = 1000;

let fetches = { ok: 0, aborted: 0, failed: 0, maxMs: 0, slow: 0 };
let state: DiagState = 3;

export function countDiag(name: DiagCounter): void {
  counts[name] = Math.min(counts[name] + 1, MAX);
}

/** One signed agents GET ended: `aborted` by its caller (a refetch that replaced it, an unmount), `failed` otherwise. */
export function noteFetch(ms: number, outcome: "ok" | "aborted" | "failed"): void {
  fetches[outcome] = Math.min(fetches[outcome] + 1, MAX);
  if (!Number.isFinite(ms)) return;
  fetches.maxMs = Math.min(Math.max(fetches.maxMs, Math.round(ms)), MAX);
  if (ms > SLOW_FETCH_MS) fetches.slow = Math.min(fetches.slow + 1, MAX);
}

export function setDiagState(next: DiagState): void {
  state = next;
}

/** This interval's report; the counts start again (the state is kept: it is the connection's current one). */
export function takeDiag(intervalMs: number): DiagReport {
  const report: DiagReport = {
    interval_s: Math.min(Math.max(Math.round(intervalMs / 1000), 0), MAX),
    notices: counts.notices,
    pings: counts.pings,
    refetches: counts.refetches,
    deferred: counts.deferred,
    fetch_ok: fetches.ok,
    fetch_aborted: fetches.aborted,
    fetch_failed: fetches.failed,
    fetch_max_ms: fetches.maxMs,
    fetch_slow: fetches.slow,
    opens: counts.opens,
    errors: counts.errors,
    tickets: counts.tickets,
    ticket_failures: counts.ticket_failures,
    watchdog: counts.watchdog,
    state,
  };
  counts = zero();
  fetches = { ok: 0, aborted: 0, failed: 0, maxMs: 0, slow: 0 };
  return report;
}

/** Tests: everything back to the start. */
export function resetDiag(): void {
  counts = zero();
  fetches = { ok: 0, aborted: 0, failed: 0, maxMs: 0, slow: 0 };
  state = 3;
}
