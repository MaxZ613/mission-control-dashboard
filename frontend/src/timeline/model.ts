import { money } from "@/lib/format";
import type { PrivacyLevel } from "@/widgets/privacy";
import type { StopReason, Timeline, TimelineLoop } from "./api";

/*
 * Stage 5.2 U3 (plan §10): the timeline and the cost meter, worked out from the served answer only. Pure: every function
 * takes the answer, the privacy level and "now" (epoch ms), so the page, the tests and a restart all derive the same view.
 *
 * Money: every amount comes from a served cost field (a version's `cost_usd`, a kept run's whole `usd`). A missing field
 * is left out (never shown as $0.00). A run's spend that no version carries (its setup and unnumbered tries) is its own
 * "spend" event on the day the run started, so the days, the loops and the month all add up to the same total.
 * Days and months are the viewer's own (local time), as D1 fix round 11 left it to U3.
 */

/** Plan §12 Q5 (the user, 2026-11-25): $500 a month for real loops. The collector does not serve a budget yet (a
 * question for the planner, docs/briefs/s5-2-u3-report.md), so it is a named constant here. */
export const MONTHLY_BUDGET_USD = 500;
/** The meter warns from this share of the budget (§12 Q5: 80 %, i.e. $400). */
export const WARN_SHARE = 0.8;
/** The per-day list shows this many days at first; "Show older days" adds as many again. */
export const DAYS_AT_FIRST = 10;

export type EventKind = "version" | "approval" | "go_live" | "revert" | "stop" | "spend";
/** What a folded loop still shows: its active line (go-lives and reverts) and its stops. */
export const FOLDED_KINDS: ReadonlySet<EventKind> = new Set(["go_live", "revert", "stop"]);

export interface TimelineEvent {
  kind: EventKind;
  repo: string;
  /** epoch seconds; null when the collector did not record when (listed apart, never dropped) */
  at: number | null;
  number: number | null;
  /** a served amount, or null when the field is missing (then no amount is shown) */
  usd: number | null;
  reason: StopReason | null;
}

export interface LoopSummary {
  repo: string;
  name: string;
  /** the name on each line of the per-day list: the loop's label when it has one (shown at every level), else `name` */
  short: string;
  activeNumber: number | null;
  /** all spend of the loop (versions and its runs' other spend); null when no cost field was served at all */
  spendUsd: number | null;
  approved: number;
  approvedThisMonth: number;
  events: number;
  versionsTruncated: number;
  historyIncomplete: boolean;
  readable: boolean;
}

export interface Day {
  key: string;
  /** epoch ms of the day's local midnight */
  start: number;
  spendUsd: number | null;
  /** newest first */
  events: TimelineEvent[];
}

export interface Month {
  key: string;
  spendUsd: number | null;
  approved: number;
  /** spend / approved this month; null when nothing was approved or no cost was recorded this month */
  perApprovedUsd: number | null;
}

export interface TimelineView {
  loops: LoopSummary[];
  /** newest first */
  days: Day[];
  /** events with no time: counted and listed apart */
  undated: TimelineEvent[];
  month: Month;
  totalUsd: number | null;
}

/** Money rounded half up to whole cents at the decimal value served (2.675 is $2.68, not the binary 2.67499…). */
export function cents(usd: number): number {
  return Math.round(Number(`${usd.toFixed(10)}e2`)) / 100;
}

/** `$4.10`, `$1,234.50`: two decimals, thousands separators. */
export function moneyText(usd: number): string {
  return money(cents(usd));
}

function add(a: number | null, b: number | null): number | null {
  return a === null ? b : b === null ? a : a + b;
}

/**
 * The loop's name at this privacy level (plan §11). The goal is free text: at privacy off only (the collector sends it at
 * off only, and the page does not show it otherwise either). The loop's declared name is a label (every level); the
 * repo's name is hidden at full. A repo with neither (only its history is left) is named by its hash.
 */
export function loopName(
  loop: Pick<TimelineLoop, "repo" | "name" | "goal" | "repo_name">,
  privacy: PrivacyLevel,
): string {
  if (privacy === "off" && loop.goal !== null && loop.goal !== "") return loop.goal;
  if (loop.name !== null && loop.name !== "") return loop.name;
  if (privacy !== "full" && loop.repo_name !== null && loop.repo_name !== "") return loop.repo_name;
  return `An unnamed loop (${loop.repo.slice(2, 10)})`;
}

/** The local day key (`2026-12-01`) of epoch seconds. */
export function dayKey(at: number): string {
  const d = new Date(at * 1000);
  return `${String(d.getFullYear())}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** The local month key (`2026-12`) of epoch ms. */
export function monthKey(ms: number): string {
  const d = new Date(ms);
  return `${String(d.getFullYear())}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

/** Every event of one loop, oldest first (undated ones last), with its runs' spend that no version carries. */
export function loopEvents(loop: TimelineLoop, runSpend: Timeline["run_spend"]): TimelineEvent[] {
  const base = { repo: loop.repo, reason: null };
  const events: TimelineEvent[] = [];
  const carried = new Map<string, number>();
  for (const v of loop.versions) {
    events.push({ ...base, kind: "version", at: v.at, number: v.number, usd: v.cost_usd });
    if (v.run_id !== null && v.cost_usd !== null)
      carried.set(v.run_id, (carried.get(v.run_id) ?? 0) + v.cost_usd);
  }
  for (const a of loop.approvals)
    events.push({ ...base, kind: "approval", at: a.at, number: a.number, usd: null });
  // the active line in time order. The collector writes a line each time the live version's record changes (scores,
  // cost, a new run starting from it), so a line for the version already live is no move and is skipped (U3 review 1).
  // A move to a version that was live before is a revert (a put-back); to any other, a go-live.
  const seen = new Set<string>();
  let live: string | null = null;
  for (const step of [...loop.active_line].sort((x, y) => x.at - y.at)) {
    if (step.id === live) continue;
    events.push({
      ...base,
      kind: seen.has(step.id) ? "revert" : "go_live",
      at: step.at,
      number: step.number,
      usd: null,
    });
    seen.add(step.id);
    live = step.id;
  }
  for (const s of loop.stops)
    events.push({ ...base, kind: "stop", at: s.at, number: null, usd: null, reason: s.reason });
  for (const r of runSpend) {
    if (r.repo !== loop.repo || r.usd === null) continue;
    // the run's spend no version carries (setup, unnumbered tries); never negative when the versions' sum is larger
    const rest = Math.max(0, r.usd - (carried.get(r.run_id) ?? 0));
    if (cents(rest) > 0) events.push({ ...base, kind: "spend", at: r.at, number: null, usd: rest });
  }
  return events.sort((x, y) => (x.at ?? Infinity) - (y.at ?? Infinity));
}

function monthRange(nowMs: number): [number, number] {
  const now = new Date(nowMs);
  const start = new Date(now.getFullYear(), now.getMonth(), 1).getTime();
  const end = new Date(now.getFullYear(), now.getMonth() + 1, 1).getTime();
  return [start / 1000, end / 1000];
}

function activeNumber(loop: TimelineLoop): number | null {
  if (loop.active === null) return null;
  const step = loop.active_line.findLast((x) => x.id === loop.active);
  if (step !== undefined && step.number !== null) return step.number;
  const numbers = loop.versions.filter((x) => x.id === loop.active).map((x) => x.number);
  return numbers.length === 0 ? null : Math.min(...numbers);
}

/** The whole view: loops (in the answer's order), the per-day list (newest first) and this month's numbers. */
export function buildTimeline(answer: Timeline, privacy: PrivacyLevel, nowMs: number): TimelineView {
  const [monthStart, monthEnd] = monthRange(nowMs);
  const inMonth = (at: number | null) => at !== null && at >= monthStart && at < monthEnd;
  const byDay = new Map<string, Day>();
  const undated: TimelineEvent[] = [];
  const loops: LoopSummary[] = [];
  let monthSpend: number | null = null;
  let monthApproved = 0;
  let total: number | null = null;
  for (const loop of answer.loops) {
    const events = loopEvents(loop, answer.run_spend);
    let spend: number | null = null;
    let approvedThisMonth = 0;
    for (const e of events) {
      spend = add(spend, e.usd);
      if (inMonth(e.at)) {
        monthSpend = add(monthSpend, e.usd);
        if (e.kind === "approval") approvedThisMonth += 1;
      }
      if (e.at === null) {
        undated.push(e);
        continue;
      }
      const key = dayKey(e.at);
      let day = byDay.get(key);
      if (day === undefined) {
        const d = new Date(e.at * 1000);
        day = {
          key,
          start: new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime(),
          spendUsd: null,
          events: [],
        };
        byDay.set(key, day);
      }
      day.spendUsd = add(day.spendUsd, e.usd);
      day.events.push(e);
    }
    monthApproved += approvedThisMonth;
    total = add(total, spend);
    loops.push({
      repo: loop.repo,
      name: loopName(loop, privacy),
      short: loop.name !== null && loop.name !== "" ? loop.name : loopName(loop, privacy),
      activeNumber: activeNumber(loop),
      spendUsd: spend,
      approved: loop.approvals.length,
      approvedThisMonth,
      events: events.length,
      versionsTruncated: loop.versions_truncated,
      historyIncomplete: loop.history_incomplete,
      readable: loop.readable,
    });
  }
  const days = [...byDay.values()].sort((a, b) => b.start - a.start);
  for (const day of days) day.events.sort((a, b) => (b.at ?? 0) - (a.at ?? 0));
  // no approval, or no cost recorded this month: no figure (never a division by zero, never $0.00 from missing costs)
  const perApprovedUsd = monthApproved === 0 || monthSpend === null ? null : monthSpend / monthApproved;
  return {
    loops,
    days,
    undated,
    month: { key: monthKey(nowMs), spendUsd: monthSpend, approved: monthApproved, perApprovedUsd },
    totalUsd: total,
  };
}

/* --- words --------------------------------------------------------------------------------------------------------- */

export type BudgetLevel = "ok" | "warn" | "over";

export interface Budget {
  level: BudgetLevel;
  /** the bar's fill, 0..1 (full past the budget) */
  fill: number;
  /** whole percent, rounded down (79.9 % reads 79 %, so the words never say 80 % while the bar is not warning) */
  percent: number;
  text: string;
}

/** The bar against the monthly budget: plain under 80 %, a warning from 80 %, a plain line at and past 100 %. */
export function budgetOf(spendUsd: number | null, budgetUsd: number = MONTHLY_BUDGET_USD): Budget {
  const spent = cents(spendUsd ?? 0);
  const share = spent / budgetUsd;
  const percent = Math.floor(Number((share * 100).toFixed(6)));
  const of = moneyText(budgetUsd);
  if (spendUsd === null)
    return { level: "ok", fill: 0, percent: 0, text: `Nothing spent this month (budget ${of})` };
  if (share > 1)
    return {
      level: "over",
      fill: 1,
      percent,
      text: `Over the ${of} monthly budget by ${moneyText(spent - budgetUsd)} (${moneyText(spent)} spent)`,
    };
  if (share === 1)
    return {
      level: "over",
      fill: 1,
      percent,
      text: `The ${of} monthly budget is used up (${moneyText(spent)} spent)`,
    };
  if (share >= WARN_SHARE)
    return {
      level: "warn",
      fill: share,
      percent,
      text: `${moneyText(spent)} of the ${of} monthly budget (${String(percent)}%): getting close to it`,
    };
  return {
    level: "ok",
    fill: share,
    percent,
    text: `${moneyText(spent)} of the ${of} monthly budget (${String(percent)}%)`,
  };
}

/** The open card's approval line: "2 approved · $4.00 per approved improvement this month" (the count is said here,
 * so the open card does not repeat the glance line above the meter). */
export function perApprovedText(month: Month): string {
  if (month.approved === 0) return "No approved improvement yet this month";
  if (month.perApprovedUsd === null)
    return `${String(month.approved)} approved · no cost recorded this month`;
  return `${String(month.approved)} approved · ${moneyText(month.perApprovedUsd)} per approved improvement this month`;
}

const plural = (n: number, one: string, many: string) => `${String(n)} ${n === 1 ? one : many}`;

/** The glance line: "This month: 6 approved, $24.60 spent". */
export function glanceText(month: Month, budget: Budget): string {
  const spent = month.spendUsd === null ? "nothing spent yet" : `${moneyText(month.spendUsd)} spent`;
  const warn = budget.level === "ok" ? "" : ` (${String(budget.percent)}% of budget)`;
  return `This month: ${String(month.approved)} approved, ${spent}${warn}`;
}

/** "Agents waited a median 3 min for you this week", or "not measured yet" when the collector has no median. */
export function waitText(medianS: number | null): string {
  if (medianS === null) return "How long agents waited for you: not measured yet";
  const span =
    medianS < 60
      ? "under a minute"
      : medianS < 90 * 60
        ? `${String(Math.round(medianS / 60))} min`
        : `${(Math.round(medianS / 360) / 10).toFixed(1)} h`;
  return `Agents waited a median ${span} for you this week`;
}

const STOP_WORDS: Record<StopReason, string> = {
  iterations: "stopped: all tries done",
  plateau: "stopped: versions kept being turned down",
  cost_cap: "stopped: cost cap reached",
  wall: "stopped: time limit reached",
  user: "stopped by you",
  crashes: "stopped: too many crashes",
  unseen_used_up:
    "stopped: the unseen set has been scored as often as it safely can be; a fresh set is needed", // 5.2 FX1: the grader pin's hard cap
};

/** One event in words (numbers and fixed labels only). */
export function eventText(e: TimelineEvent): string {
  const v = e.number === null ? "a version" : `version ${String(e.number)}`;
  const cost = e.usd === null ? "" : ` · ${moneyText(e.usd)}`;
  switch (e.kind) {
    case "version":
      return `${v} proposed${cost}`;
    case "approval":
      return `${v} approved`;
    case "go_live":
      return `${v} went live`;
    case "revert":
      return `put back to ${v}`;
    case "stop":
      return e.reason === null ? "stopped" : STOP_WORDS[e.reason];
    case "spend":
      return `setup and other tries${cost}`;
  }
}

/** A folded loop's hidden events of one day in one line: "3 new versions, 1 approved · $1.20". */
export function hiddenText(events: readonly TimelineEvent[]): string {
  const versions = events.filter((e) => e.kind === "version").length;
  const approvals = events.filter((e) => e.kind === "approval").length;
  const spends = events.filter((e) => e.kind === "spend").length;
  const parts = [
    versions > 0 ? plural(versions, "new version", "new versions") : null,
    approvals > 0 ? `${String(approvals)} approved` : null,
    spends > 0 && versions === 0 ? "setup spend" : null,
  ].filter((p): p is string => p !== null);
  const usd = events.reduce<number | null>((sum, e) => add(sum, e.usd), null);
  return `${parts.join(", ")}${usd === null ? "" : ` · ${moneyText(usd)}`}`;
}

export function loopLine(loop: LoopSummary): string {
  const live = loop.activeNumber === null ? "no version live" : `version ${String(loop.activeNumber)} live`;
  const approved = loop.approved === 0 ? "none approved" : `${String(loop.approved)} approved`;
  const spend = loop.spendUsd === null ? "" : ` · ${moneyText(loop.spendUsd)} spent`;
  return `${live} · ${approved}${spend}`;
}
