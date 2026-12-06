import type {
  Advice,
  CeilingRow,
  ChartPoint,
  DatasetReason,
  GainView,
  Move,
  NextAction,
  HeadroomState,
  LoopCard,
  LoopDetail,
  LoopRow,
  LoopView,
  NoiseLabel,
  RepeatsView,
  ReportedCount,
  Segment,
  StopReason,
  Step,
  FeedLine,
  LineageEntry,
  TryOutcome,
} from "./api";
import { NOT_RECORDED } from "./api";
import { activeAt, builtOn, feedKind, proposedVersions, type RunPoints } from "./feedFold";

/*
 * Stage 5.1 C6: the loop in plain words (plan §8, review L4). Splits are only ever named through the view model's
 * `labels` ("practice days", "check tasks", "unseen days"); every score that is compared carries better / worse / within
 * the noise; crashes and turn-downs are worded apart. Numbers come from the view model, never from parsing a sentence.
 */

/** A score as the feed writes it (three decimals), so the page and the feed read the same. */
export function scoreText(value: number): string {
  return value.toFixed(3);
}

/** A difference with its sign ("+0.070", "-0.004"). */
export function signedText(value: number): string {
  return `${value >= 0 ? "+" : "-"}${Math.abs(value).toFixed(3)}`;
}

export function moneyText(value: number): string {
  return `$${value.toFixed(2)}`;
}

/** The noise bar in plain words (planner review L-e): what a change had to pass to count (C9 U-6: one number form). */
export function needText(bar: number): string {
  return `it needed more than ${scoreText(bar)} to count`;
}

/** The noise label in words: every compared number carries one. */
export const NOISE_WORDS: Record<NoiseLabel, string> = {
  better: "better, beyond the noise",
  worse: "worse, beyond the noise",
  within_noise: "within the noise",
};

/** The same, as a short tag (chart tooltips, chips). */
export const NOISE_SHORT: Record<NoiseLabel, string> = {
  better: "better",
  worse: "worse",
  within_noise: "within noise",
};

export function stopText(
  reason: StopReason,
  view: { iterations: number; plateau?: number; crashLimit?: number; unseen?: string },
): string {
  switch (reason) {
    case "iterations":
      return `Stopped: all ${String(view.iterations)} tries done`;
    case "plateau":
      return `Stopped: ${String(view.plateau ?? 0)} versions in a row were rejected by the rules`;
    case "cost_cap":
      return "Stopped: the next step would have passed the cost cap";
    case "wall":
      return "Stopped: the loop's time limit was reached";
    case "user":
      return "Stopped by you";
    case "crashes":
      return `Stopped: ${String(view.crashLimit ?? 3)} crashes in a row`;
    case "unseen_used_up": // 5.2 FX1: the grader pin's hard cap on unseen looks
      return `Stopped: the ${view.unseen ?? "unseen items"} have been scored as often as they safely can be. A fresh set of ${view.unseen ?? "unseen items"} is needed to go on.`;
  }
}

/** What the loop is doing, in a few words (the list row and the story card's third line share it). */
export function doingText(
  step: Step,
  tryingVersion: number | null,
  iteration: number,
  iterations: number,
  labels: { practice: string; check: string; unseen: string },
  /** K, the check re-runs at setup, from the view's gain (null: unknown, so no number is shown) */
  reruns: number | null = null,
): string {
  const of = `try ${String(iteration)} of ${String(iterations)}`;
  const trying = tryingVersion === null ? "a new version" : `version ${String(tryingVersion)}`;
  switch (step) {
    case "setting_up": {
      const k = reruns === null ? "re-runs" : `${String(reruns)} re-runs`;
      return `Setting up: scoring the starting version and measuring the noise (${k} on ${labels.check})`;
    }
    case "proposing":
      return `Writing a new version (${of})`;
    case "checking_rules":
      return `Checking ${trying} against the rules (${of})`;
    case "scoring_practice":
      return `Trying ${trying} on ${labels.practice} (${of})`;
    case "scoring_check":
      return `Trying ${trying} on ${labels.check} (${of})`;
    case "scoring_unseen":
      return `Trying ${trying} on ${labels.unseen} (${of})`;
    case "waiting_for_slot":
      return `Waiting for its turn to run (${of})`;
    case "between_tries":
      return `Between tries (${String(iteration)} of ${String(iterations)} done)`;
    case "stopped":
      return "Stopped";
  }
}

function labelsOf(nounPlural: string) {
  return { practice: `practice ${nounPlural}`, check: `check ${nounPlural}`, unseen: `unseen ${nounPlural}` };
}

/** The Loops list's state line: "Running: trying version 9, 3 of 10", "Waiting for your OK", "Stopped: ...". */
export function rowState(row: LoopRow): string {
  if (row.status === "stopped") {
    const stop =
      row.stop_reason === null
        ? "Stopped"
        : stopText(row.stop_reason, {
            iterations: row.iterations,
            plateau: row.turndowns,
            crashLimit: row.crashes,
          });
    return row.pending_version === null
      ? stop
      : `${stop}; version ${String(row.pending_version)} waits for your OK`;
  }
  if (row.status === "setting_up") return "Setting up: measuring the starting version";
  const doing =
    row.trying_version !== null
      ? `trying version ${String(row.trying_version)}, ${String(row.iteration)} of ${String(row.iterations)}`
      : row.step === "waiting_for_slot"
        ? `waiting for its turn to run, ${String(row.iteration)} of ${String(row.iterations)}`
        : `try ${String(row.iteration)} of ${String(row.iterations)}`;
  if (row.pending_version !== null)
    return `Waiting for your OK on version ${String(row.pending_version)} (still running: ${doing})`;
  return `Running: ${doing}`;
}

/** The list row's labels for the lines of a story (the plural noun from the row). */
export function rowLabels(row: LoopRow) {
  return labelsOf(row.noun_plural);
}

/** The story card's four lines (plan §8.1). */
export interface Story {
  improving: string;
  /** C9 U-4: what the best line is about, in the Loops list's words ("Approved version", "Waiting for your OK") */
  bestTitle: string;
  best: string;
  now: string;
  needs: string;
  /** RG: the smallest visible gain, from the gate's own bar (the full explanation; D9 P-5: folded under gainShort) */
  gain: string;
  /** D9 P-5: its short line ("about 0.057 (rough)"); null: the explanation alone is short enough */
  gainShort: string | null;
}

export function storyLines(view: LoopView): Story {
  const { story, labels } = view;
  const unseen = labels.unseen;
  const pending = story.pending;
  const best = pending === null ? { version: story.active.version, unseen: story.active.unseen } : pending;
  const base = story.baseline;
  const activeStatus = view.chart.points.find((p) => p.version === story.active.version)?.status;
  const bestTitle =
    pending !== null
      ? "Waiting for your OK"
      : best.version === base.version || activeStatus === "start"
        ? "Starting version"
        : activeStatus === "approved"
          ? "Approved version"
          : "Version in use";
  let bestLine: string;
  if (best.unseen === null) {
    bestLine = `Measuring version ${String(best.version)} first: no score on ${unseen} yet`;
  } else if (best.version === base.version) {
    bestLine = `Version ${String(best.version)}, ${scoreText(best.unseen)} on ${unseen}; no better version yet`;
  } else {
    const baseText =
      base.unseen === null
        ? `the baseline (version ${String(base.version)}) has no score on ${unseen}`
        : `the baseline, version ${String(base.version)}, scores ${scoreText(base.unseen)}`;
    // best_vs_baseline compares AVERAGE item scores against the latest bar: when those averages are not the main
    // scores just printed, say which numbers the word is about, so a number and its word never disagree
    let label: string;
    if (story.best_vs_baseline === null) label = ", so the two are not compared (no noise measure for it)";
    else {
      const bestMean = view.chart.points.find((p) => p.version === best.version)?.unseen_mean ?? null;
      const baseMean = base.unseen_mean;
      const means =
        bestMean !== null &&
        baseMean !== null &&
        (differs(bestMean, best.unseen) || differs(baseMean, base.unseen))
          ? ` (on the average per ${view.loop.noun}: ${scoreText(bestMean)} against ${scoreText(baseMean)})`
          : "";
      label = `: ${NOISE_WORDS[story.best_vs_baseline]}${means}`;
    }
    bestLine = `Version ${String(best.version)}, ${scoreText(best.unseen)} on ${unseen}; ${baseText}${label}`;
  }
  const now = story.now;
  const money = `${moneyText(now.spent_usd)} spent of ${moneyText(now.cost_cap_usd)}`;
  let nowLine: string;
  if (view.status === "stopped") {
    nowLine = `${view.stop_reason === null ? "Stopped" : stopText(view.stop_reason, { iterations: now.iterations, plateau: view.streaks.plateau, crashLimit: view.streaks.crash_limit, unseen: view.labels.unseen })}; ${money}`;
  } else {
    const doing = doingText(
      now.step,
      now.trying_version,
      now.iteration,
      now.iterations,
      labels,
      view.gain?.reruns ?? null,
    );
    const building =
      now.waiting_for_ok && view.status === "running"
        ? `, building on version ${String(now.building_on)} while it waits for your OK`
        : "";
    nowLine = `${doing}${building}; ${money}`;
  }
  const needsLine =
    story.needs.kind === "approve" && story.needs.version !== null
      ? `Approve version ${String(story.needs.version)}?`
      : "Nothing";
  return {
    improving: loopTitle(view.loop),
    bestTitle,
    best: bestLine,
    now: nowLine,
    needs: needsLine,
    gain: gainText(view.gain, labels, view.loop.noun),
    gainShort: gainShort(view.gain),
  };
}

/**
 * C9 U-2/U-15: a loop in words: its goal, or its name when the goal is not served (planned at privacy semi and full).
 */
export function loopTitle(loop: { name: string; goal: string | null }): string {
  return loop.goal ?? loop.name;
}

/** True when two scores read differently at three decimals (a missing one always differs). */
function differs(a: number, b: number | null): boolean {
  return b === null || scoreText(a) !== scoreText(b);
}

/**
 * The value a version's unseen score is DRAWN at: the average item score, the scale the noise bar is measured on
 * (C5a contract: `unseen_mean`), so the band, the baseline and the points share one scale. The main score (which may
 * be pooled differently) is in the tooltip and the table.
 */
export function unseenValue(p: { unseen: number | null; unseen_mean: number | null }): number | null {
  return p.unseen_mean ?? p.unseen;
}

/** A chart point's tooltip: the scores, and the judgement against the version it was compared with. */
export function pointText(
  point: ChartPoint,
  labels: LoopView["labels"],
  baselineVersion: number,
  noun = "item",
  /** C9 U-1: why the rules rejected it, in words (from its feed line; null when not known) */
  reason: string | null = null,
): string {
  const parts = [`Version ${String(point.version)}`];
  if (point.practice !== null) parts.push(`${scoreText(point.practice)} on ${labels.practice}`);
  if (point.unseen !== null) parts.push(`${scoreText(point.unseen)} on ${labels.unseen}`);
  // the chart and the bar use the average item score; say it when it is not the main score (a pooled metric)
  if (point.unseen_mean !== null && differs(point.unseen_mean, point.unseen))
    parts.push(`average per ${noun} ${scoreText(point.unseen_mean)}`);
  let verdict: string;
  if (!passed(point)) verdict = notPassedText(point, reason);
  else if (point.label !== null && point.improvement !== null && point.bar !== null)
    verdict = `${JUDGED[point.label]} (${signedText(point.improvement)}; ${needText(point.bar)})`;
  else if (point.version === baselineVersion) verdict = "the starting point";
  else verdict = `not judged on ${labels.unseen} (${STATUS_WORDS[point.status]})`;
  // a version that did not pass already has a colon in its verdict ("rejected by the rules: ..."): one colon per line
  return `${parts.join(", ")}${passed(point) ? ": " : "; "}${verdict}`;
}

const JUDGED: Record<NoiseLabel, string> = {
  better: "better than the version it was judged against, beyond the noise",
  worse: "worse than the version it was judged against, beyond the noise",
  within_noise: "within the noise of the version it was judged against",
};

/** C9 U-9: the rules' rejections and the user's own Turn down are worded apart. */
export const STATUS_WORDS: Record<ChartPoint["status"], string> = {
  start: "the starting version",
  candidate: "still being tried",
  turned_down: "rejected by the rules",
  crashed: "crashed",
  not_picked: "not picked",
  carded: "waiting for your OK",
  superseded: "superseded",
  approved: "approved by you",
  rejected: "turned down by you",
  dropped: "dropped",
};

/** C9 U-1: the statuses that did not pass. Whatever its numbers, such a version is never drawn or worded as a win. */
export const NOT_PASSED: ReadonlySet<ChartPoint["status"]> = new Set(["turned_down", "crashed", "rejected"]);

export function passed(point: Pick<ChartPoint, "status">): boolean {
  return !NOT_PASSED.has(point.status);
}

/** The judgement the chart may show: none for a version that did not pass (it gets the neutral mark instead). */
export function shownLabel(point: Pick<ChartPoint, "status" | "label">): NoiseLabel | null {
  return passed(point) ? point.label : null;
}

/** The within-noise rejection's words (reasonWords), so notPassedText can tell them apart. */
const WITHIN_NOISE_REASON = "the gain was within the noise";

/**
 * A version that did not pass, status first: "rejected by the rules: too few days changed between versions to tell it
 * from luck, though +0.100 looked better". The numbers come after, so they never read as the verdict.
 */
export function notPassedText(point: ChartPoint, reason: string | null): string {
  const lead = `${STATUS_WORDS[point.status]}${reason === null ? "" : `: ${reason}`}`;
  if (point.label === null || point.improvement === null) return lead;
  const n = signedText(point.improvement);
  if (point.label === "better") return `${lead}, though ${n} looked better`;
  if (point.label === "worse") return `${lead}; it was also worse (${n})`;
  // the reason already says it was within the noise: give the number, not the same words twice
  if (reason === WITHIN_NOISE_REASON) return `${STATUS_WORDS[point.status]}: only ${n}, within the noise`;
  return `${lead}; ${n} was within the noise`;
}

/** The table's judgement cell: a version that did not pass leads with its status (C9 U-1). */
export function judgedText(point: ChartPoint, reason: string | null): string {
  if (!passed(point)) return notPassedText(point, reason);
  if (point.label === null || point.improvement === null || point.bar === null)
    return STATUS_WORDS[point.status];
  return `${NOISE_SHORT[point.label]} (${signedText(point.improvement)}; ${needText(point.bar)})`;
}

/** The rules' reason codes (the runner's REASON_CODES labels, served in each turn-down feed line's details) in words. */
export function reasonWords(code: string, noun: string, nounPlural: string): string | null {
  const words: Record<string, string> = {
    outside_harness: "it edited files outside the part the loop may change",
    claude_settings: "it added settings for Claude",
    link_or_submodule: "it added a link to another folder or repository",
    harness_export_refused: "its files could not be read",
    grader_changed: "it changed the grader's files",
    repeat: "it was the same as an earlier version",
    // 5.2 LX2 (review 1): D2's kind-repeat skip, so a skipped try says why
    repeat_kind: "too like earlier tries that made no clear difference",
    too_many_files: "too many files",
    library_full: "the skill library is full",
    file_too_long: "a file was over the size budget",
    too_long: "it was over the size budget",
    line_too_long: "a line was too long",
    add_only: "the skill library is add-only",
    patch_too_big: "the change was too big",
    failed_check: "it broke a rule",
    not_better_on_check: `not better on the check ${nounPlural}`,
    could_not_judge: "it could not be judged",
    within_noise: WITHIN_NOISE_REASON,
    not_better: "not better",
    all_ties: `every ${noun} tied`,
    too_few_changed: `too few ${nounPlural} changed between versions to tell it from luck`,
    not_on_enough_items: `not better on enough ${nounPlural}`,
    broke_items: `it broke ${nounPlural} that passed before`,
    not_picked: "another version was picked",
    cost_bar: "it cost more per run without a large enough gain",
    slice_worse: "it made one watched spot worse",
  };
  return Object.hasOwn(words, code) ? (words[code] ?? null) : null;
}

/**
 * Why the rules rejected `version`, from its turn-down feed line's reason code (the feed keeps the newest 200 lines, so
 * an old one may be gone: then null, and the status is said alone). Never parsed from the sentence.
 */
export function rejectReason(
  view: Pick<LoopView, "feed" | "loop"> & Partial<Pick<LoopView, "slices">>,
  version: number,
): string | null {
  for (const line of view.feed) {
    const { version: v, reason, gate, slice } = line.details;
    if (v === version && typeof reason === "string" && typeof gate === "string") {
      if (reason === "slice_worse" && typeof slice === "number") return sliceWorse(view, slice);
      return reasonWords(reason, view.loop.noun, view.loop.noun_plural);
    }
  }
  return null;
}

/**
 * 5.2 D5 fix round (L5): which slice the slice guard turned a version down for. Its name only when the collector served
 * the names (privacy off); otherwise its index, "slice 2 of 3". Rendering only: the stored line keeps the index.
 */
function sliceWorse(view: Partial<Pick<LoopView, "slices">>, slice: number): string {
  const slices = view.slices ?? null;
  const name = slices?.names?.[slice - 1];
  if (name !== undefined) return `it made ${name} worse`;
  return slices === null
    ? "it made one watched spot worse"
    : `it made spot ${String(slice)} of ${String(slices.count)} worse`;
}

/** Best of N in words, for each try that tried more than one version. */
export function bestOfLines(view: LoopView): string[] {
  return view.tries
    .filter((t) => t.tried > 1)
    .map((t) => {
      const picked =
        t.picked === null
          ? "none could be picked"
          : `picked version ${String(t.picked)}, the best on ${view.labels.check}`;
      return `Try ${String(t.iteration)}: tried ${String(t.tried)} versions at once; ${picked}; the ${String(t.tried)} attempts cost ${moneyText(t.cost_usd)}`;
    });
}

/**
 * The promotion card's one question (plan §8.2). D9 P-5 (the user, 2026-12-02): one line at a glance, the gain and
 * Approve: "Version 3 beat version 1 on unseen days by +0.070 · cost $1.70 · Approve?". The noise numbers (the bar it
 * had to clear, the verdict) and the count of unseen items are in the card's Details (Improvement, Compared with).
 */
export function cardQuestion(card: LoopCard, labels: LoopView["labels"]): string {
  const gain = `by ${signedText(card.improvement)}`;
  const cost = `cost ${moneyText(card.cost_usd)}`;
  // C9 E-8: a superseding version was judged against the ACTIVE version, never against the card it replaces
  if (card.replaces !== null && card.parent !== null && card.parent !== card.against)
    // (which version it builds on is a detail: the one line keeps what it was judged against, C9 E-8's point, and
    // "instead" does not fit the one line at 1280: what it replaces and builds on belong in its Details)
    return `Version ${String(card.version)} beat active version ${String(card.against)} on ${labels.unseen} ${gain} · ${cost} · Approve ${String(card.version)}?`;
  return `Version ${String(card.version)} beat version ${String(card.against)} on ${labels.unseen} ${gain} · ${cost} · Approve?`;
}

/** "superseded by version N": the card that replaced it (following the chain to the newest one known). */
export function supersededBy(card: LoopCard, detail: Pick<LoopDetail, "card" | "superseded">): number | null {
  const all = [...detail.superseded, ...(detail.card === null ? [] : [detail.card])];
  const next = all.find((c) => c.replaces === card.id);
  return next === undefined ? null : next.version;
}

/** "2 versions in a row rejected by the rules (the loop stops at 4) · no crashes in a row (it stops at 3)" (plan §6.5). */
export function streakText(view: LoopView): string {
  const { turndowns, plateau, crashes, crash_limit: limit } = view.streaks;
  const count = (n: number, one: string, many: string) =>
    n === 0 ? `no ${many}` : `${String(n)} ${n === 1 ? one : many}`;
  const first = count(turndowns, "version", "versions");
  return `${first.charAt(0).toUpperCase()}${first.slice(1)} in a row rejected by the rules (the loop stops at ${String(plateau)}) · ${count(crashes, "crash", "crashes")} in a row (it stops at ${String(limit)})`;
}

/* --- RG: readable gains (docs/briefs/s5-rg-readable-gains.md) ------------------------------------------------------- */

/* C9 U-6: every number on the 0-1 scale is in the score form (0.037), never as points or percents. */

/** The smallest visible gain, from the gate's own bar (loop page and story card). */
export function gainText(gain: GainView | null, labels: LoopView["labels"], noun: string): string {
  if (gain === null) return "Not known yet: this loop's collector does not report it.";
  const who = gain.baseline ? "the baseline's" : "the starting version's";
  if (gain.bar === null)
    // before the re-runs nothing says the scale, and loop.json's margins are set for 0-1 shares (RG review L4: kept)
    return `Not known yet: it needs ${who} ${String(gain.reruns)} re-runs on ${labels.check} (at least the fixed margin, ${scoreText(gain.margin)}).`;
  const first =
    gain.source === "first_estimate"
      ? gain.caveat !== null
        ? // D9 P-3: "rough" is said once, on the card's short line (gainShort) and the band note; not again here
          ` (a first estimate from ${String(gain.reruns)} re-runs: the full bar comes once a try is judged on the ${labels.unseen}, and is usually wider)`
        : " (a first estimate from the re-runs; once a version is judged the bar can be higher)"
      : "";
  const repeats =
    gain.repeats > 1
      ? ` The bar is smaller than with one run because each ${noun} is averaged over ${String(gain.repeats)} runs.`
      : "";
  return `With ${String(gain.check_items)} ${labels.check} and ${String(gain.unseen_items)} ${labels.unseen} and today's spread, changes smaller than about ${scoreText(gain.bar)} can't be told from noise${first}.${repeats}`;
}

/**
 * D9 P-5: the story card's short "Smallest visible gain" ("about 0.057 (rough)"): one line at 360 px;
 * the explanation (gainText) folds under it. Null when the short line would only repeat the explanation.
 */
export function gainShort(gain: GainView | null): string | null {
  // (not known yet, or not reported: the explanation is one short line itself, so it shows alone)
  if (gain === null || gain.bar === null) return null;
  return `about ${scoreText(gain.bar)}${gain.source === "first_estimate" ? " (rough)" : ""}`;
}

/**
 * The headroom warning (null inside the band): a baseline near the best leaves no room to show a gain; one that
 * scores too little shows mostly failures. `who` is "the baseline", "version 7" or "this version".
 */
export function headroomWarning(
  state: HeadroomState | null,
  share: number | null,
  who: string,
  checkLabel: string,
  nounPlural: string,
  direction: "max" | "min" = "max",
): string | null {
  if (state === null || share === null || state === "inside") return null;
  const lower = direction === "min" ? " (lower is better)" : "";
  if (state === "little_room")
    return `This loop has little room to show a gain: ${who} already scores ${scoreText(share)} on the ${checkLabel}${lower}. Use harder ${nounPlural} or a smaller model.`;
  return `This loop may find it hard to show a gain: ${who} scores only ${scoreText(share)} on the ${checkLabel}${lower}. Use easier ${nounPlural} or a larger model.`;
}

/** The loop page's headroom warning, from the view (null until the check re-runs are scored, or inside the band). */
export function headroomText(view: LoopView): string | null {
  const h = view.headroom;
  if (h === null) return null;
  // 5.2 LX: D4's "Above / Below the band" advice is the same fact (the same headroom() over the same start-version
  // re-runs, loop_runner._headroom_view and advice_of): only the advice shows, as it carries the suggested moves
  if (view.story.advice.some((a) => a.sentence === "above_band" || a.sentence === "below_band")) return null;
  const who = h.baseline ? "the baseline" : `version ${String(h.version)}, where this run starts,`;
  return headroomWarning(h.state, h.share, who, view.labels.check, view.loop.noun_plural, h.direction);
}

/** "3 runs per version on the unseen days" and what those scorings cost, in plain words (C9 U-11). */
export function repeatsText(repeats: RepeatsView, labels: LoopView["labels"]): string {
  if (repeats.runs === 1) return `1 run per version on the ${labels.unseen}.`;
  return `${String(repeats.runs)} runs per version on the ${labels.unseen}: scoring them has cost ${moneyText(repeats.unseen_cost_usd)} so far, about ${moneyText(repeats.extra_usd)} more than one run each would have.`;
}

/** The setup's cost estimate (list prices), the same sums as the collector's summary line (loop_runner.cost_outline). */
export function costOutline(
  e: { propose: number; practice: number; check: number; unseen: number },
  bestOf: number,
  repeats: number,
  reruns: number,
) {
  return {
    setup: e.practice + reruns * e.check + repeats * e.unseen,
    perTry: bestOf * (e.propose + e.practice + e.check) + repeats * e.unseen,
    unseen: repeats * e.unseen,
  };
}

export function setupCostText(
  e: { propose: number; practice: number; check: number; unseen: number },
  bestOf: number,
  repeats: number,
  unseenLabel: string,
  reruns: number,
): string {
  const c = costOutline(e, bestOf, repeats, reruns);
  // C9 U-7: one setup number, with the noise re-runs (the K scorings on the check items) split out of it
  return `Estimate (list prices): setup about ${moneyText(c.setup)} (noise re-runs ${moneyText(reruns * e.check)}); each try at most about ${moneyText(c.perTry)}, of which ${moneyText(c.unseen)} is the ${unseenLabel} (${String(repeats)} × ${moneyText(e.unseen)}).`;
}

/** The paired check can never pass with fewer than 5 unseen items (0.5 ** 4 = 0.0625 > 0.05). */
export const MIN_CHANGED = 5;

/** C9 U-13: the paired test's name in the loop's own unit ("the day-by-day check", "the task-by-task check"). */
export function pairedName(noun: string): string {
  return `the ${noun}-by-${noun} check`;
}

/**
 * The singular of a loop's plural noun where only the plural is served (guided setup's pin answer): "days" → "day",
 * "entries" → "entry"; anything else reads "item".
 */
export function singularOf(nounPlural: string): string {
  if (/^[a-z]+ies$/i.test(nounPlural)) return `${nounPlural.slice(0, -3)}y`;
  // "boxes", "statuses", "batches", "dishes", "quizzes" don't lose just the "s": those read "item"
  if (/(x|s|z|ch|sh)es$/i.test(nounPlural)) return "item";
  if (/^[a-z]+[^s]s$/i.test(nounPlural)) return nounPlural.slice(0, -1);
  return "item";
}

export function pairedWarning(
  unseen: number,
  repeats: number,
  unseenLabel: string,
  noun: string,
): string | null {
  if (repeats <= 1 || unseen >= MIN_CHANGED) return null;
  return `Only ${String(unseen)} ${unseenLabel}: with more than one run per version, ${pairedName(noun)} needs at least ${String(MIN_CHANGED)}, so no version could pass. Use 1 run per version or add ${unseenLabel}.`;
}

/** How long ago, in words ("just now", "4 min ago", "2 h ago"). */
export function agoText(seconds: number): string {
  if (seconds < 45) return "just now";
  if (seconds < 3600) return `${String(Math.max(1, Math.round(seconds / 60)))} min ago`;
  if (seconds < 86_400) return `${String(Math.round(seconds / 3600))} h ago`;
  return `${String(Math.round(seconds / 86_400))} d ago`;
}

/** A feed detail's key in words (the fold shows code names and ids, labelled). */
export const DETAIL_WORDS: Record<string, string> = {
  version: "version",
  commit: "commit",
  parent: "built on",
  key: "step id",
  card: "card id",
  replaces: "replaces card",
  gate: "rule",
  reason: "reason code",
  iteration: "try",
  split: "set",
  run_id: "run id",
  estimate: "next step's estimate",
  check: "free check",
};

/* --- 5.2 D4: the outer loop in words ------------------------------------------------------------------------------- */

/** The suggested next moves (fixed list), as the page says them. */
export const MOVE_WORDS: Record<Move, string> = {
  new_input: "a new input",
  more_data: "more data",
  relabel_data: "relabel data",
  harder_task: "a harder task",
  stop: "stop",
};

/** What the user did next (fixed list), as the picker says them. */
export const NEXT_ACTION_WORDS: Record<NextAction, string> = {
  changed_input: "I changed the input",
  changed_data: "I changed the data",
  changed_task: "I changed the task",
  ran_again: "I ran it again",
  stopped: "I stopped",
  nothing: "Nothing",
};

/** "Suggested next: a harder task, a new input or stop." */
export function movesText(advice: Advice): string {
  const words = advice.moves.map((m) => MOVE_WORDS[m]);
  const last = words.pop();
  return `Suggested next: ${words.length > 0 ? `${words.join(", ")} or ${last ?? ""}` : (last ?? "")}.`;
}

/* --- 5.2 D6: unseen-set hygiene in words --------------------------------------------------------------------------- */

/** Why the data's version changed (the grader's fixed reason). */
export const DATASET_REASON_WORDS: Record<DatasetReason, string> = {
  re_export: "the data was exported again",
  split_moved: "the split moved",
  items_added: "items were added",
  unknown: "the reason was not reported",
};

function reported(n: ReportedCount, what: (n: number) => string): string {
  return n === "not_reported" ? "not reported" : what(n);
}

/**
 * One dataset segment in words (the details fold): where it starts on the chart, why, its looks at the unseen items, and
 * for a change the counts the grader sent: the former unseen items that moved and the looks they carried with them.
 */
export function segmentText(
  seg: Segment,
  noun: string,
  nounPlural: string,
  labels: LoopView["labels"],
): string {
  const items = (n: number) => `${String(n)} ${n === 1 ? noun : nounPlural}`;
  const from = seg.version === null ? "" : ` from version ${String(seg.version)}`;
  const looks = `${String(seg.looks)} ${seg.looks === 1 ? "look" : "looks"} at the ${labels.unseen}`;
  if (seg.action === "seen") return `Data version 1${from}: ${looks}.`;
  const why = DATASET_REASON_WORDS[seg.reason ?? "unknown"];
  const moved = reported(
    seg.moved_from_unseen,
    (n) => `${items(n)} moved from the ${labels.unseen} to the ${labels.check}`,
  );
  const carried = reported(seg.looks_carried, (n) => `${String(n)} ${n === 1 ? "look" : "looks"}`);
  const added = reported(seg.new_items, (n) => items(n));
  const shadow = reported(seg.to_shadow, (n) => items(n));
  return (
    `Data version ${String(seg.segment)}${from} (${why}): ${looks}. ` +
    `Moved: ${moved}; looks carried with them: ${carried}. New: ${added}; to a waiting shadow: ${shadow}.`
  );
}

/** D9 P-17: what a "free check" is, said once where the word first shows on the loop page. */
export function freeCheckText(checkLabel: string): string {
  return `A free check is a simple rule with no AI and no cost, scored on the same ${checkLabel} as the starting version.`;
}

/** Whether a line (the collector's own words) uses "free check". */
export function mentionsFreeCheck(text: string): boolean {
  return /free check/i.test(text);
}

/** One free check's line next to the starting version (detail level): its name only at privacy off. */
export function ceilingText(row: CeilingRow, total: number, checkLabel: string): string {
  const who = `Free check ${String(row.check)} of ${String(total)}${row.name === null ? "" : ` (${row.name})`}`;
  if (row.status === "waiting") return `${who}: not run yet (it runs before any paid step).`;
  if (row.status === "failed") return `${who}: gave no result.`;
  if (row.status === "not_free") return `${who}: not used (its result named a model call or a cost).`;
  return `${who}: ${row.score === null ? "—" : scoreText(row.score)} on the ${checkLabel} (no AI, no cost).`;
}

/* --- 5.2 LX2: the activity feed folded by try ------------------------------------------------------------------------ */

/**
 * A try's outcome as one fixed word, from its version's status. LX's A/B outcome words where they fit (approved,
 * rejected, crashed); the rules' rejection and the user's own turn-down stay worded apart (C9 U-9). The start and a
 * version still being tried have none.
 */
export const TRY_STATUS_WORDS: Partial<Record<ChartPoint["status"], string>> = {
  turned_down: "rejected",
  crashed: "crashed",
  carded: "waiting for your OK",
  approved: "approved",
  rejected: "turned down by you",
  superseded: "superseded by a later version",
  not_picked: "not picked",
  dropped: "dropped",
};

/**
 * The statuses a version gets after its try ended (the user's decision on its card, or a later card replacing it): only
 * these override the try's own record, so a card the user then approved reads "approved". A rules verdict comes from
 * the record (a version skipped as too like an earlier one is marked turned down, but its try was skipped: review 1).
 */
export const AFTER_TRY: ReadonlySet<ChartPoint["status"]> = new Set([
  "carded",
  "approved",
  "rejected",
  "superseded",
]);

/** The same from the try's own record. A skip says its reason when the line serves one (else the exact repeat's). */
export const TRY_OUTCOME_WORDS: Record<TryOutcome, string> = {
  card: "waiting for your OK",
  turned_down: "rejected",
  crash: "crashed",
  skipped: "skipped",
  dropped: "dropped",
};
const SKIPPED_SAME = "the same as an earlier version";

/** A try still under way, and one the run stopped before it had any outcome. */
export const TRY_RUNNING = "still running";
export const TRY_UNFINISHED = "ended before a result";

function versionsText(numbers: readonly number[]): string {
  const sorted = [...numbers].sort((a, b) => a - b).map(String);
  const last = sorted.pop() ?? "";
  return `versions ${sorted.join(", ")} and ${last}`;
}

type TryView = Pick<LoopView, "status" | "tries" | "chart" | "labels" | "feed" | "loop" | "story"> &
  Partial<Pick<LoopView, "slices">>;

/**
 * 5.2 LX2: a try's folded line (summary level): "Try 5 of 10: version 6, 0.777 on check tasks, rejected: not better".
 * The try number and count, its version (the picked one; else the one it proposed), that version's check score and
 * the fixed outcome word, with the rules' reason for a rejection or a skip. Numbers and fixed words from the view model
 * and the lines' details only, never parsed from a sentence. `lines` are the try's own feed lines (feedFold). `kind`
 * marks the line like a feed line's (a crash and a rejection read apart).
 *
 * LX2 fix round: the view model's tries, chart and count describe the latest run only. A try from an earlier run in the
 * same feed (`latest` false) is told from its own lines alone (earlierTryLine): never another run's record or score.
 */
export function tryLine(
  view: TryView,
  iteration: number,
  lines: readonly FeedLine[],
  latest = true,
): { text: string; kind: "crash" | "turn-down" | "plain" } {
  if (!latest) return earlierTryLine(view, iteration, lines);
  const record = view.tries.find((t) => t.iteration === iteration);
  const proposed = proposedVersions(lines);
  const version = record?.picked ?? (proposed.length === 1 ? (proposed[0] ?? null) : null);
  const point = version === null ? undefined : view.chart.points.find((p) => p.version === version);
  const running = record === undefined && view.status !== "stopped" && iteration === view.story.now.iteration;
  let outcome: string;
  let why: "rejected" | "skipped" | null = null;
  let kind: "crash" | "turn-down" | "plain" = "plain";
  if (running) outcome = TRY_RUNNING;
  else if (point !== undefined && AFTER_TRY.has(point.status)) outcome = TRY_STATUS_WORDS[point.status] ?? "";
  else if (record !== undefined) {
    outcome = TRY_OUTCOME_WORDS[record.outcome];
    if (record.outcome === "turned_down") why = "rejected";
    if (record.outcome === "skipped") why = "skipped";
    if (record.outcome === "crash") kind = "crash";
  } else if (point !== undefined && TRY_STATUS_WORDS[point.status] !== undefined) {
    outcome = TRY_STATUS_WORDS[point.status] ?? "";
    if (point.status === "turned_down") why = "rejected";
    if (point.status === "crashed") kind = "crash";
  } else if (lines.some((l) => feedKind(l) === "crash")) {
    outcome = TRY_OUTCOME_WORDS.crash;
    kind = "crash";
  } else outcome = TRY_UNFINISHED;
  if (why === "rejected") kind = "turn-down";
  // LX3: the try's own rule line says what the rule compared (the view model's chart is this run's); else as before
  const ruled = version === null ? undefined : lines.find((l) => ruleLineOf(l, version));
  let reason =
    why === null || version === null
      ? null
      : ((ruled === undefined ? null : ruleReason(view, ruled, view.chart.points)) ??
        rejectReason(view, version));
  if (why === "skipped" && reason === null) reason = SKIPPED_SAME;
  const parts: string[] = [];
  if (version !== null) parts.push(`version ${String(version)}`);
  else if (proposed.length > 1) parts.push(versionsText(proposed));
  if (point !== undefined && point.check !== null)
    parts.push(`${scoreText(point.check)} on ${view.labels.check}`);
  parts.push(reason === null ? outcome : `${outcome}: ${reason}`);
  return {
    text: `Try ${String(iteration)} of ${String(view.story.now.iterations)}: ${parts.join(", ")}`,
    kind,
  };
}

/** An earlier run's try that went to the user: its card's fate is that run's, not the latest run's to say. */
export const EARLIER_CARD = "sent to you for an OK";

/**
 * A try from an earlier run in the feed, from its own lines' details only: its version (the picked one, else the one it
 * proposed) and the outcome its newest decisive line records (a crash, a skip or a rule's rejection with its reason
 * code, a card). No count, score or later decision: the view model gives those for the latest run only.
 */
function earlierTryLine(
  view: Pick<LoopView, "loop" | "feed">,
  iteration: number,
  lines: readonly FeedLine[],
): { text: string; kind: "crash" | "turn-down" | "plain" } {
  const proposed = proposedVersions(lines);
  const picked = lines.find(
    (l) => typeof l.details["iteration"] === "number" && typeof l.details["version"] === "number",
  )?.details["version"];
  const version = typeof picked === "number" ? picked : proposed.length === 1 ? (proposed[0] ?? null) : null;
  const mine = lines.filter(
    (l) => version === null || l.details["version"] === undefined || l.details["version"] === version,
  );
  const words = (code: unknown) =>
    typeof code === "string" ? reasonWords(code, view.loop.noun, view.loop.noun_plural) : null;
  let outcome = TRY_UNFINISHED;
  let kind: "crash" | "turn-down" | "plain" = "plain";
  let reason: string | null = null;
  for (const l of mine) {
    const gate = l.details["gate"];
    if (feedKind(l) === "crash") {
      outcome = TRY_OUTCOME_WORDS.crash;
      kind = "crash";
    } else if (gate === "repeat" || gate === "repeat_kind") {
      outcome = TRY_OUTCOME_WORDS.skipped;
      reason = gate === "repeat" ? SKIPPED_SAME : (words(l.details["reason"]) ?? SKIPPED_SAME);
    } else if (typeof gate === "string") {
      outcome = TRY_OUTCOME_WORDS.turned_down;
      kind = "turn-down";
      reason = ruleReason(view, l, null); // LX3: from this run's own lines only (no chart)
    } else if (typeof l.details["card"] === "string") {
      outcome = EARLIER_CARD;
    } else continue;
    break; // the newest decisive line says it
  }
  const parts: string[] = [];
  if (version !== null) parts.push(`version ${String(version)}`);
  else if (proposed.length > 1) parts.push(versionsText(proposed));
  parts.push(reason === null ? outcome : `${outcome}: ${reason}`);
  return { text: `Try ${String(iteration)} of an earlier run: ${parts.join(", ")}`, kind };
}

/** The folded line's words alone (tryLine). */
export function tryText(view: TryView, iteration: number, lines: readonly FeedLine[], latest = true): string {
  return tryLine(view, iteration, lines, latest).text;
}

/** 5.2 LX3: a rule's turn-down (or skip) line for `version`: it names the version, the rule and the reason code. */
function ruleLineOf(line: FeedLine, version: number): boolean {
  const { version: v, gate, reason } = line.details;
  return v === version && typeof gate === "string" && typeof reason === "string";
}

/**
 * 5.2 LX3 (user friction 2026-12-01): a rule's rejection that says what the rule compared, so a higher score marked
 * "not better" no longer reads as a contradiction. From the line's reason code and rule, and the version compared with
 * (feedFold's builtOn and activeAt, from served details only):
 * - the check-score rule compares with the version the try built on: "not better than version 2 on the check days";
 * - the noise floor (and the paired check's "within the noise") compare with the active version and the noise decided
 *   it, on the unseen items: "not better than version 2 on the unseen days by more than the noise";
 * - the paired check's "not better on average" compares with the active version, the noise not the rule: "not better
 *   than version 2 on the unseen days".
 * When the version can't be told, the words leave it out ("not better on the unseen days by more than the noise"); every other code reads
 * as reasonWords. `points`: the latest run's chart points, or null for an earlier run's line (its own lines only).
 */
export function ruleReason(
  view: Pick<LoopView, "feed" | "loop"> & Partial<Pick<LoopView, "slices">>,
  line: FeedLine,
  points: RunPoints | null,
): string | null {
  const { gate, reason, slice } = line.details;
  if (typeof reason !== "string") return null;
  if (reason === "slice_worse" && typeof slice === "number" && points !== null)
    return sliceWorse(view, slice);
  const base = reasonWords(reason, view.loop.noun, view.loop.noun_plural);
  const index = view.feed.indexOf(line);
  if (index < 0) return base;
  if (gate === "check_score" && reason === "not_better_on_check") {
    const parent = builtOn(view.feed, index, points);
    return parent === null
      ? base
      : `not better than version ${String(parent)} on the check ${view.loop.noun_plural}`;
  }
  const noise =
    (gate === "noise_floor" && (reason === "not_better" || reason === "within_noise")) ||
    (gate === "paired" && reason === "within_noise");
  if (!noise && !(gate === "paired" && reason === "not_better")) return base;
  const against = activeAt(view.feed, index, points);
  const than = against === null ? "" : ` than version ${String(against)}`;
  // self-review 2: these rules judged the unseen items, so the words say so (the try line shows a check score)
  const on = ` on the unseen ${view.loop.noun_plural}`;
  return noise ? `not better${than}${on} by more than the noise` : `not better${than}${on}`;
}

/** 5.2 LX3: a run still in its setup (the latest run, while the view model says it is setting up). */
export const SETUP_RUNNING = "still setting up";

function runsText(n: number): string {
  return `${String(n)} run${n === 1 ? "" : "s"}`;
}

/**
 * 5.2 LX3: a run's folded setup (summary level): "Run setup: version 1, 0.668 practice, 0.741 check (3 runs), 0.615
 * unseen". The version from the setup lines' details (else the latest run's start point); the scores from the latest
 * run's chart point for it, the check re-runs from `gain.reruns` (said only once the check score is there) and the
 * unseen runs when more than one. A score not served yet is left out, never "undefined" or 0. An earlier run's setup
 * (`latest` false) names only its version: the view model's numbers are the latest run's. `lines`: the setup block's own
 * lines (feedFold), newest first.
 */
export function setupLine(
  view: Pick<LoopView, "status" | "chart"> & Partial<Pick<LoopView, "gain" | "repeats">>,
  lines: readonly FeedLine[],
  latest = true,
): string {
  const named = [...lines].reverse().find((l) => typeof l.details["version"] === "number")?.details[
    "version"
  ];
  let version = typeof named === "number" ? named : null;
  if (version === null && latest)
    version = view.chart.points.find((p) => p.status === "start")?.version ?? null;
  const point = latest && version !== null ? view.chart.points.find((p) => p.version === version) : undefined;
  const parts: string[] = [];
  if (version !== null) parts.push(`version ${String(version)}`);
  if (point !== undefined) {
    if (point.practice !== null) parts.push(`${scoreText(point.practice)} practice`);
    if (point.check !== null) {
      const reruns = view.gain?.reruns;
      parts.push(`${scoreText(point.check)} check${reruns === undefined ? "" : ` (${runsText(reruns)})`}`);
    }
    if (point.unseen !== null) {
      const runs = view.repeats?.runs ?? 1;
      parts.push(`${scoreText(point.unseen)} unseen${runs > 1 ? ` (${runsText(runs)})` : ""}`);
    }
  }
  // self-review 4: a crash during the setup is said (its count), like a try's crash
  const crashes = lines.filter((l) => feedKind(l) === "crash").length;
  if (crashes > 0) parts.push(`${String(crashes)} crash${crashes === 1 ? "" : "es"}`);
  if (latest && view.status === "setting_up") parts.push(SETUP_RUNNING);
  const head = latest ? "Run setup" : "Run setup of an earlier run";
  return parts.length === 0 ? head : `${head}: ${parts.join(", ")}`;
}

/** 5.2 LX3: a setup's folded line is marked a crash when its newest line is one (the setup ended on it). */
export function setupKind(lines: readonly FeedLine[]): "crash" | "plain" {
  const newest = lines[0];
  return newest !== undefined && feedKind(newest) === "crash" ? "crash" : "plain";
}

/* --- 5.2 U1: the version history (the lasting lineage) in plain words --------------------------------------------------
 * Numbers, the collector's fixed state labels and counts only (plan §4, §11): never a path, an edit's text or a hash.
 * Levels (plan §3 UI rule): the heading's count is the glance; the live line is the summary; the tree is the detail.
 */
export const HISTORY_WORDS = {
  heading: "Version history",
  count: (n: number) => `${String(n)} version${n === 1 ? "" : "s"}`,
  liveLine: "The live line, oldest first",
  runUndated: "run time not recorded",
  runNotRecorded: "run not recorded",
  noLive: "No version is live yet.",
  liveMissing: "The live version is older than the versions in this answer.",
  empty: "No versions are recorded yet.",
  loading: "Reading the version history…",
  unreadable: "The version history could not be read.",
  incomplete: "The history is incomplete: some versions were not recorded.",
  tree: (shown: number, total: number) =>
    shown >= total
      ? `All ${String(shown)} version${shown === 1 ? "" : "s"}`
      : `${String(shown)} of ${String(total)} versions`,
  treeLabel: "All versions, by where each came from",
  between: (n: number) => `${String(n)} more`,
  turnedDown: (n: number) => `${String(n)} turned down`,
  unknownLive: (n: number) =>
    `For ${String(n)} older version${n === 1 ? "" : "s"} the record does not say whether ${n === 1 ? "it was" : "they were"} live (not recorded), so ${n === 1 ? "it can't" : "none can"} be a start.`,
  archived: (n: number) =>
    `${String(n)} older version${n === 1 ? " is" : "s are"} archived: kept in the record, not shown here.`,
  truncated: (n: number) =>
    `${String(n)} older version${n === 1 ? " is" : "s are"} not in this answer (too many to send at once).`,
  startFrom: (n: number | null) =>
    n === null ? "Start a new run from the live version" : `Start a new run from version ${String(n)}`,
  startNotLive: (n: number | null) =>
    `A new run can start only from the live version. To start from ${n === null ? "this version" : `version ${String(n)}`}, put it back first (Going live).`,
} as const;

/** One word for what a version is now (the collector's state and decision, plan §6). */
export function lineageStateWord(entry: Pick<LineageEntry, "state" | "decision" | "was_active">): string {
  switch (entry.state) {
    case "active":
      return "live";
    case "approved":
      return "approved, not live";
    case "shadow":
      return "in a shadow test";
    case "candidate":
      return entry.decision === "stopped" ? "unfinished (its run stopped)" : "being tried";
    case "rejected":
      // review 3: who turned it down, so a higher score marked "turned down" reads right
      return entry.decision === "gate"
        ? "turned down by a check"
        : entry.decision === "user"
          ? "turned down by you"
          : entry.decision === "superseded"
            ? "replaced by a newer card"
            : "turned down";
    case "retired":
      // review 2: "earlier version" when the record does not say it was live (a migrated one may not know; the tree's
      // footnote says so), never "not in use" on a live line it ran through
      return entry.was_active === true ? "was live" : "earlier version";
  }
}

/** A version that is or was live: the only ones a run may start from (plan §4, M1: the record is the only source). */
export function wasLive(entry: Pick<LineageEntry, "state" | "was_active">): boolean {
  return entry.state === "active" || entry.was_active === true;
}

/**
 * Each timed run's ordinal as the collector numbers runs (loop_wiring.ab_options): 1 = the run whose first version was
 * proposed first; ties by run id. So "run 2" here is "Run 2" in the A/B pickers. A run with no recorded times gets no
 * number here (U1 fix round): the collector puts it after the timed runs, so its number says nothing about when it ran,
 * and on the history (an ancestry, read oldest first) a migrated run numbered "run 3" read as the newest run coming
 * first. The timed runs keep the collector's numbers, because the untimed runs come after them there.
 */
export function runOrdinals(entries: readonly LineageEntry[]): Map<string, number> {
  // D9 E-M2: the collector's own numbers (over the whole record, so a cut answer or an archived run never shifts them)
  // whenever it serves any; the page's own count only when it serves none (a collector from before SF2, or an answer
  // whose ordinals are all null: from a real collector no run then has a recorded time, so the count numbers none
  // either; the demo's lineage fixture serves nulls, and keeps the page's count)
  const served = new Map<string, number>();
  for (const e of entries)
    for (const a of e.appearances)
      if (typeof a.run_ordinal === "number" && a.run_id !== NOT_RECORDED) served.set(a.run_id, a.run_ordinal);
  if (served.size > 0) return served;
  const starts = new Map<string, number>();
  for (const e of entries)
    for (const a of e.appearances) {
      if (a.run_id === NOT_RECORDED || typeof a.proposed_at !== "number") continue;
      starts.set(a.run_id, Math.min(starts.get(a.run_id) ?? Number.POSITIVE_INFINITY, a.proposed_at));
    }
  const order = [...starts.keys()].sort((x, y) => {
    const dx = starts.get(x) ?? Number.POSITIVE_INFINITY;
    const dy = starts.get(y) ?? Number.POSITIVE_INFINITY;
    if (dx !== dy) return dx < dy ? -1 : 1;
    return x < y ? -1 : x > y ? 1 : 0;
  });
  return new Map(order.map((r, i) => [r, i + 1]));
}

/**
 * The run that made a version (under its shown number): the earliest timed run it appears in, never a later
 * appearance; "run time not recorded" when only runs without recorded times have it, "run not recorded" when the
 * record names no run. Null when it has no appearance under that number.
 */
export function runOf(entry: LineageEntry, ordinals: ReadonlyMap<string, number>): string | null {
  const own = entry.appearances.filter((a) => a.number === entry.number);
  const runs = own
    .map((a) => (a.run_id === NOT_RECORDED ? undefined : ordinals.get(a.run_id)))
    .filter((n): n is number => n !== undefined);
  if (runs.length > 0) return `run ${String(Math.min(...runs))}`;
  if (own.some((a) => a.run_id !== NOT_RECORDED)) return HISTORY_WORDS.runUndated;
  return own.length > 0 ? HISTORY_WORDS.runNotRecorded : null;
}

/** "Version 7"; "Version 2 (run 3)" when another version shares the number (two runs numbered from 1 before D1). */
export function versionName(
  entry: LineageEntry,
  shared: boolean,
  ordinals: ReadonlyMap<string, number>,
): string {
  if (entry.number === null) return "A version with no number";
  const run = shared ? runOf(entry, ordinals) : null;
  return `Version ${String(entry.number)}${run === null ? "" : ` (${run})`}`;
}

/** The best check score over a version's appearances (in the loop's direction), or why there is none. */
export function bestCheckText(entry: LineageEntry, direction: "max" | "min", checkLabel: string): string {
  const scored = entry.appearances
    .map((a) => (a.scores === NOT_RECORDED ? null : a.scores.dev))
    .filter((s): s is number => s !== null);
  if (scored.length > 0)
    return `best ${scoreText(direction === "min" ? Math.min(...scored) : Math.max(...scored))} on ${checkLabel}`;
  const unrecorded =
    entry.appearances.length === 0 || entry.appearances.some((a) => a.scores === NOT_RECORDED);
  return unrecorded ? "check score not recorded" : `not scored on ${checkLabel}`;
}

/** How many runs a version appears in ("in 2 runs") and its other numbers; null for one run and one number. */
export function appearancesText(entry: LineageEntry): string | null {
  const runs = new Set(entry.appearances.map((a) => a.run_id).filter((r) => r !== NOT_RECORDED)).size;
  const more = entry.appearances_total > entry.appearances.length;
  const parts: string[] = [];
  if (runs > 1 || more) parts.push(`in ${String(runs)}${more ? "+" : ""} runs`);
  const others = entry.numbers.filter((n) => n !== entry.number);
  if (others.length > 0)
    parts.push(`also numbered ${others.slice(0, 3).map(String).join(", ")}${others.length > 3 ? ", …" : ""}`);
  return parts.length === 0 ? null : parts.join(", ");
}

/** An edit as counts ("+12 −3 lines in 2 files"); null for none recorded as none (a start version). */
export function editText(edit: LineageEntry["edit"]): string | null {
  if (edit === null) return null;
  if (edit === NOT_RECORDED) return "edit not recorded";
  return `+${String(edit.added)} −${String(edit.removed)} lines in ${String(edit.files)} file${edit.files === 1 ? "" : "s"}`;
}
