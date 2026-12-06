import { http, type HttpHandler } from "msw";
import { AGENTS_BASE, signedJson } from "@/test/agents";
import { timelineSchema, type Timeline, type TimelineLoop, type TimelineVersion } from "./api";
import realistic from "./__fixtures__/realistic.json";

/*
 * Stage 5.2 U3's test data. TIDY: small loops built here, one rule at a time (each failure points at one rule).
 * REALISTIC: tools/demo_timeline.py's answer at a fixed "now" (2026-12-18 12:00 UTC), shaped like real use: three loops
 * over five weeks with several runs each, setup spend no version carries, a revert, a loop stopped at its cost cap with no
 * approval, a version whose cost was not recorded, a repo with only its history left, and 1 Dec in the middle.
 */

export const REALISTIC_NOW_MS = realistic.now * 1000;
export const REALISTIC: Timeline = timelineSchema.parse(realistic.answer);
/** The same with a fourth loop that spent $430 today (the meter past 80 %). */
export const REALISTIC_HEAVY: Timeline = timelineSchema.parse(realistic.heavy);

export const EMPTY: Timeline = {
  ok: true,
  format: 1,
  loops: [],
  version_spend_by_day: [],
  run_spend: [],
  transfer: [],
};

/** Epoch seconds of a local date at noon (so a day's events stay in that day whatever the test machine's zone). */
export function noon(year: number, month: number, day: number, hour = 12, minute = 0): number {
  return new Date(year, month - 1, day, hour, minute).getTime() / 1000;
}

/** The value, or a test failure naming what was missing (instead of a non-null assertion). */
export function must<T>(value: T | null | undefined, what = "a value"): T {
  if (value === null || value === undefined) throw new Error(`expected ${what}`);
  return value;
}

export const REPO_A = "h:00000000000000a1";
export const REPO_B = "h:00000000000000b2";

export function vid(n: number, repo = REPO_A): string {
  const hex = (repo.slice(2) + n.toString(16)).padStart(40, "0").slice(-40);
  return `${hex}:${"e".repeat(64)}`;
}

export function version(
  n: number,
  at: number | null,
  cost: number | null,
  run = "run-1",
  repo = REPO_A,
): TimelineVersion {
  return { id: vid(n, repo), number: n, at, state: "rejected", run_id: run, cost_usd: cost };
}

export function loop(over: Partial<TimelineLoop> = {}): TimelineLoop {
  return {
    repo: REPO_A,
    name: "calendar",
    goal: "Schedules your day",
    repo_name: "mc-loop-calendar",
    readable: true,
    history_incomplete: false,
    active: null,
    versions: [],
    versions_total: 0,
    versions_truncated: 0,
    approvals: [],
    stops: [],
    active_line: [],
    ...over,
  };
}

export function answer(loops: TimelineLoop[], runSpend: Timeline["run_spend"] = []): Timeline {
  return { ok: true, format: 1, loops, version_spend_by_day: [], run_spend: runSpend, transfer: [] };
}

/** The timeline route on the MSW server (signed with the demo key); an empty timeline by default. */
export function timelineHandlers(
  body: Timeline | (() => Timeline) = EMPTY,
  onPost?: (body: Record<string, unknown>) => void,
): HttpHandler[] {
  return [
    http.post(`${AGENTS_BASE}/api/agents/loops/timeline`, async ({ request }) => {
      onPost?.((await request.clone().json()) as Record<string, unknown>);
      return signedJson(request, typeof body === "function" ? body() : body);
    }),
  ];
}
