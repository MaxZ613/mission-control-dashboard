import { z } from "zod";
import type { AgentsUsage, LaunchItem } from "@/api/agents";
import { money } from "@/lib/format";
import type { LoopRow } from "@/loops/api";

/*
 * C8: the AI spend widget's sums and words (pure). The headline totals are the collected usage the agents API serves
 * (every agent kind; launched runs and loop sessions are collected like any other session, so they are already in it).
 * Launched runs and loops are shown as parts of those totals, never added to them.
 */

/** The share of a limit from which the widget warns ("close to your limit"). */
export const CLOSE_SHARE = 0.8;
/** The largest limit the settings accept (dollars). */
export const MAX_LIMIT = 100_000;

const limit = z.number().positive().max(MAX_LIMIT).optional();

/** The card's limits, in dollars, both optional. Saved with the card in its layout (not a backend setting). */
export const aiSpendSettingsSchema = z.object({ daily: limit, weekly: limit }).default({});
export type AiSpendSettings = z.infer<typeof aiSpendSettingsSchema>;

export type SpendWindow = "today" | "week";

export interface Spend {
  /** dollars, or null when nothing in the window has a price */
  usd: number | null;
  /** every request (and token) in the window is priced: false means the true cost is at least `usd` */
  complete: boolean;
  /** the server hid the amounts (privacy full) */
  masked: boolean;
}

/** A window's total cost over every agent kind: the priced part summed, `complete` only when nothing is unpriced. */
export function windowSpend(data: AgentsUsage, window: SpendWindow): Spend {
  const totals = Object.values(data.windows[window].kinds).filter(
    (t) => t.total > 0 || t.requests > 0 || (t.images ?? 0) > 0,
  );
  const masked = totals.some((t) => t.cost.masked);
  if (totals.length === 0) return { usd: 0, complete: true, masked: false };
  const priced = totals.filter((t) => t.cost.usd !== null);
  const usd = priced.length === 0 ? null : priced.reduce((sum, t) => sum + (t.cost.usd ?? 0), 0);
  return { usd, complete: totals.every((t) => t.cost.complete), masked };
}

export type LimitState = "under" | "close" | "over" | "unknown";

/**
 * Where a total stands against a limit. A partly priced total is a floor: past the limit it is surely over and near it
 * surely close, but below it the true cost may be higher (`under` then comes with a caveat line). No price at all:
 * `unknown`.
 */
export function limitState(spend: Spend, limitUsd: number): LimitState {
  if (spend.usd === null) return "unknown";
  if (spend.usd >= limitUsd) return "over";
  if (spend.usd >= limitUsd * CLOSE_SHARE) return "close";
  return "under";
}

/** "$10" for a whole-dollar limit, else "$12.50". */
export function limitText(usd: number): string {
  return Number.isInteger(usd) ? `$${usd.toLocaleString("en-US")}` : money(usd);
}

/** "today" / "in the last 7 days", as the limit lines say it. */
export const WINDOW_PHRASE: Record<SpendWindow, string> = { today: "today", week: "in the last 7 days" };
/** The row names. */
export const WINDOW_NAME: Record<SpendWindow, string> = { today: "Today", week: "Last 7 days" };

export const STATE_WORDS: Record<Exclude<LimitState, "unknown">, string> = {
  under: "under your limit",
  close: "close to your limit",
  over: "over your limit",
};

/** The launches answer holds the newest 50 launches only (its schema's cap). */
export const LAUNCHES_CAP = 50;

export interface Launched {
  runs: number;
  /** runs with a price (`runs - priced` have none yet) */
  priced: number;
  usd: number;
  /** the answer is full and its oldest launch started inside the window: older runs may be missing */
  capped: boolean;
}

/** The launched agent runs that started in a window (from the server's `since`), and their cost. A script run (a saved
 * job, the stage-end checks) runs no model, so it is left out. */
export function launchedSpend(launches: readonly LaunchItem[], sinceMs: number): Launched {
  let runs = 0;
  let priced = 0;
  let usd = 0;
  let oldest = Number.POSITIVE_INFINITY;
  for (const launch of launches) {
    if (launch.started_at !== null) oldest = Math.min(oldest, Date.parse(launch.started_at));
    if (launch.kind !== "agent" || launch.started_at === null || Date.parse(launch.started_at) < sinceMs)
      continue;
    runs += 1;
    if (launch.cost_usd !== null) {
      priced += 1;
      usd += launch.cost_usd;
    }
  }
  return { runs, priced, usd, capped: launches.length >= LAUNCHES_CAP && oldest >= sinceMs };
}

/** The loops that have not stopped, and what they have spent since they started. */
export function loopSpend(rows: readonly LoopRow[]): { loops: number; usd: number } {
  const live = rows.filter((r) => r.status !== "stopped");
  return { loops: live.length, usd: live.reduce((sum, r) => sum + r.spent_usd, 0) };
}

/** Where the server's window starts (its own `since`, so the parts use the same day boundary as the totals). */
export function windowSince(data: AgentsUsage, window: SpendWindow): number {
  return Date.parse(data.windows[window].since);
}

export const plural = (n: number, one: string, many = `${one}s`): string =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
