import type { ABSplit, ABView, Hygiene, Lineage, LoopDetail, Promotion, Tradeoff } from "./api";
import { scoreText } from "./words";

/*
 * 5.2 UV (U2, plan §6, §8, §9): the loop page's trust parts in words, one summary line each. Levels (plan §3 UI rule):
 * - glance: nothing, or a few words on the story card's "Needs you" / "Doing now" lines where a part needs the user or
 *   is spending ("version 2 can go live", "shadow test running");
 * - summary: each part's one line (the fold's summary, always shown);
 * - detail: the part itself behind the fold (the going-live panel, the slices, the A/B form and answers, the looks per
 *   data version, the trade-off chart and its table).
 * Words from the served fields only: no new numbers, nothing worked out that the collector did not send.
 */

export interface PartLine {
  text: string;
  /** the part asks the user something now: its fold opens by itself (and is never closed under the user's hands) */
  needsUser: boolean;
}

function versionName(n: number | null): string {
  return n === null ? "a version with no number" : `version ${String(n)}`;
}

function capital(s: string): string {
  return `${s[0]?.toUpperCase() ?? ""}${s.slice(1)}`;
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${String(n)} ${n === 1 ? one : many}`;
}

export const TRUST_WORDS = {
  heading: "Checks and going live",
  names: {
    golive: "Going live",
    looks: "Looks at the unseen items",
    slices: "Weak spots",
    ab: "Compare two versions (A/B)",
    tradeoff: "Cost against score",
  },
  unreadable: "The history could not be read: nothing can go live or be put back.",
  leftoverShadow: "A shadow test is still recorded as running: end it to go on.",
  leftoverAB: "An A/B is still recorded as running: end it to go on.",
  noLive: "No version is live yet",
  noAB: "None yet: score two versions on the same items.",
  tooFew: "Two versions in the loop's history are needed for an A/B.",
} as const;

/** The loop's split words ("check days", "unseen days"): the loop's own noun everywhere (D9 P-4). */
export type SplitLabels = Pick<LoopDetail["labels"], "check" | "unseen">;
/** The generic words, for a caller with no loop at hand. */
export const GENERIC_LABELS: SplitLabels = { check: "check items", unseen: "unseen items" };

/** "Looks at the unseen days": the looks part's name, in the loop's own noun (D9 P-4). */
export function looksName(unseenLabel: string): string {
  return `Looks at the ${unseenLabel}`;
}

/** An A/B split in the loop's words: "check days" (dev) or "unseen days" (holdout). */
export function splitLabel(split: ABSplit, labels: SplitLabels): string {
  return split === "dev" ? labels.check : labels.unseen;
}

/** D9 P-6: what a shadow test is, said once where it first shows (the going-live part), in the loop's own noun (P-4). */
export function shadowExplained(nounPlural = "items"): string {
  return `A shadow test scores the new version beside the live one on new ${nounPlural}; the live version keeps working meanwhile.`;
}

/** a shadow result's verdict, after the version's name */
export const SHADOW_RESULT_WORDS = {
  running: "is in its shadow test",
  no_worse: "passed its shadow test (no worse than the live version)",
  worse: "was worse than the live version in its shadow test",
  ended_early: "had its shadow test ended early",
  over_cap: "stopped its shadow test at its cost cap",
  failed: "had a shadow test that failed",
} as const;

/** Going live (shadow, go-live, put back): what is happening or waiting, in one line. */
export function goLiveLine(p: Promotion): PartLine {
  if (!p.readable || p.blocked === "history_unreadable")
    return { text: TRUST_WORDS.unreadable, needsUser: false };
  if (p.shadow !== null)
    return {
      text: `Shadow test of ${versionName(p.shadow.number)} running.`,
      needsUser: false,
    };
  if (p.blocked === "shadow_running") return { text: TRUST_WORDS.leftoverShadow, needsUser: true };
  const live = p.active === null ? TRUST_WORDS.noLive : `Live now: ${versionName(p.active.number)}`;
  const approved = p.candidates.filter((c) => c.state === "approved");
  const runLive = p.blocked === "run_live";
  const wait = runLive ? "; stop the loop first" : "";
  if (approved.length > 1)
    return {
      text: `${String(approved.length)} approved versions can go live${wait}. ${live}.`,
      needsUser: !runLive,
    };
  const only = approved[0];
  if (only !== undefined) {
    const name = capital(versionName(only.number));
    const text =
      only.result !== null
        ? only.recommend === "keep_active"
          ? `${name} ${SHADOW_RESULT_WORDS[only.result.verdict]}: keeping the live version is recommended.`
          : `${name} ${SHADOW_RESULT_WORDS[only.result.verdict]}: it can go live${wait}.`
        : `${name} is approved and can go live${wait}.`;
    // keeping the live version recommended asks nothing (the glance says nothing either): the fold stays folded
    return { text, needsUser: !runLive && only.recommend !== "keep_active" };
  }
  const reverts = p.reverts.length;
  return {
    text:
      reverts > 0
        ? `${live}. ${plural(reverts, "earlier live version")} can be put back.`
        : `${live}. Nothing is waiting to go live.`,
    needsUser: false,
  };
}

/** Looks at the unseen items: the warning line when there is one, else the count against the warning point. */
export function looksLine(h: Hygiene, unseenLabel: string): PartLine {
  // (the collector's line, word for word; at "fresh set needed" it asks the user, as the glance word says)
  if (h.line !== null && h.state !== "ok") return { text: h.line, needsUser: h.state === "fresh_set_needed" };
  if (!h.readable) return { text: "The looks could not be read.", needsUser: false };
  return {
    text: `${plural(h.looks, "look")} at the ${String(h.unseen)} ${unseenLabel}; a warning comes at ${String(h.warn_at)}.`,
    needsUser: false,
  };
}

/** Weak spots (declared slices): how many slices are weak in the newest scored version. Null: no slices at all. */
export function slicesLine(
  detail: Pick<LoopDetail, "slices" | "slices_ignored" | "weakness">,
  labels: SplitLabels = GENERIC_LABELS,
): PartLine | null {
  const newest = detail.weakness.at(-1);
  if (detail.slices === null && detail.slices_ignored === 0) return null;
  if (newest !== undefined)
    return {
      text: `${String(newest.weak)} of ${String(newest.of)} watched spots weak in version ${String(newest.version)}, the newest version scored on the ${labels.check}.`,
      needsUser: false,
    };
  if (detail.slices !== null)
    return { text: `${plural(detail.slices.count, "spot")} watched; none scored yet.`, needsUser: false };
  return {
    text: `No spots watched; ${plural(detail.slices_ignored, "undeclared spot")} ignored.`,
    needsUser: false,
  };
}

/** A/B: running, left over, the newest answer (in the collector's words), or none yet. */
export function abLine(ab: ABView, labels: SplitLabels = GENERIC_LABELS): PartLine {
  if (ab.running !== null)
    return {
      text: `A/B running on ${String(ab.running.items)} ${splitLabel(ab.running.split, labels)}, ${plural(ab.running.looks, "look")} so far.`,
      needsUser: false,
    };
  if (ab.recorded_running !== null) return { text: TRUST_WORDS.leftoverAB, needsUser: true };
  const newest = ab.results[0];
  if (newest !== undefined) {
    const more = ab.results.length - 1;
    return {
      text: `Last answer: ${newest.words}${more > 0 ? ` (${plural(more, "earlier answer")} in the details)` : ""}.`,
      needsUser: false,
    };
  }
  return { text: ab.options.length < 2 ? TRUST_WORDS.tooFew : TRUST_WORDS.noAB, needsUser: false };
}

/** the decimals for a set of costs per run: three when the cheapest is under 10 cents (runs are cheap), else two */
export function costDecimals(costs: readonly number[]): number {
  return costs.length > 0 && Math.min(...costs) < 0.1 ? 3 : 2;
}

/** a cost per run, with the decimals of the set it is shown with (one set, one form: "$0.080 to $0.124") */
export function runCostText(usd: number, decimals = costDecimals([usd])): string {
  return `$${usd.toFixed(decimals)}`;
}

/** Cost against score: how many versions, their cost per run from lowest to highest. Null: no points. */
export function tradeoffLine(t: Tradeoff | null): PartLine | null {
  if (t === null || t.points.length === 0) return null;
  const costs = t.points.map((p) => p.cost_per_run);
  const lo = Math.min(...costs);
  const hi = Math.max(...costs);
  const d = costDecimals(costs);
  const range =
    // D9 P-15: "all" only with two or more versions
    lo === hi
      ? `${t.points.length > 1 ? "all " : ""}${runCostText(lo, d)} a run`
      : `${runCostText(lo, d)} to ${runCostText(hi, d)} a run`;
  return { text: `${plural(t.points.length, "version")}, ${range}.`, needsUser: false };
}

/**
 * Where the live version is on this run's chart, from the lineage (the dashboard's own record, the trust line): "here"
 * with its number in this run, "elsewhere" (the live version comes from another run, or has no appearance recorded in
 * this one), or "unknown" (the record is not read yet, can't be read, or nothing is live).
 */
export type LiveSpot =
  { kind: "here"; number: number } | { kind: "elsewhere"; number: number | null } | { kind: "unknown" };

export function liveSpot(lineage: Lineage | undefined, runId: string): LiveSpot {
  if (lineage === undefined || !lineage.readable || lineage.active === null) return { kind: "unknown" };
  const entry = lineage.entries.find((e) => e.id === lineage.active);
  if (entry === undefined) return { kind: "unknown" };
  const here = entry.appearances.find((a) => a.run_id === runId);
  return here !== undefined
    ? { kind: "here", number: here.number }
    : { kind: "elsewhere", number: entry.number };
}

/** The glance words: what needs the user (story card's "Needs you") and what is spending now ("Doing now"). */
export function trustGlance(detail: Pick<LoopDetail, "promotion" | "ab" | "hygiene">): {
  needs: string[];
  doing: string[];
} {
  const needs: string[] = [];
  const doing: string[] = [];
  const p = detail.promotion;
  if (p !== null && p.readable && p.blocked !== "history_unreadable") {
    if (p.shadow !== null) doing.push("shadow test running");
    else if (p.blocked === "shadow_running") needs.push("end the leftover shadow test");
    else if (p.blocked === null) {
      const approved = p.candidates.filter((c) => c.state === "approved");
      const only = approved[0];
      if (approved.length > 1) needs.push(`${String(approved.length)} versions can go live`);
      else if (only !== undefined && only.recommend !== "keep_active")
        needs.push(`${versionName(only.number)} can go live`);
    }
  }
  const ab = detail.ab;
  if (ab !== null) {
    if (ab.running !== null) doing.push("A/B running");
    else if (ab.recorded_running !== null) needs.push("end the leftover A/B");
  }
  if (detail.hygiene?.state === "fresh_set_needed") needs.push("a fresh unseen set");
  return { needs, doing };
}

/** The story's "Needs you" line with the glance words: "Nothing" gives way to them; a card's question keeps first. */
export function needsWithGlance(needs: string, glance: readonly string[]): string {
  if (glance.length === 0) return needs;
  const words = glance.join("; ");
  return needs === "Nothing" ? capital(words) : `${needs} Also: ${words}.`;
}

/** The story's "Doing now" line with what is spending beside the loop ("…; $2.19 spent of $8.00 · shadow test running"). */
export function doingWithGlance(now: string, glance: readonly string[]): string {
  return glance.length === 0 ? now : `${now} · ${glance.join(" · ")}`;
}

/** one weak slice's words: its name at privacy off, else its place ("slice 3 of 12"), and its score on the check items */
export function weakSliceText(
  slice: number,
  of: number,
  score: number,
  names: readonly string[] | null,
): string {
  const name = names?.[slice - 1];
  return `${name ?? `spot ${String(slice)} of ${String(of)}`}: ${scoreText(score)}`;
}
