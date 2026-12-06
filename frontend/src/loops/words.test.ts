import { describe, expect, it } from "vitest";
import { areRates, bandEdges, chartSummary, scoreDomain, tickDecimals } from "./LoopChart";
import { feedKind } from "./LoopPage";
import { clampTo, wallNote } from "./SetupDialog";
import { FIXTURE_ROWS, FIXTURES, fixture, must, rowOf } from "./testing";
import {
  agoText,
  bestOfLines,
  cardQuestion,
  costOutline,
  gainText,
  headroomWarning,
  judgedText,
  loopTitle,
  needText,
  notPassedText,
  pairedName,
  pairedWarning,
  passed,
  reasonWords,
  rejectReason,
  repeatsText,
  shownLabel,
  singularOf,
  STATUS_WORDS,
  setupCostText,
  doingText,
  pointText,
  rowState,
  signedText,
  stopText,
  storyLines,
  streakText,
  supersededBy,
} from "./words";

/* The loop in plain words (plan §8): every sentence from the fixtures the real runner made. */

describe("readable gains (RG)", () => {
  const labels = fixture("repeats").labels;

  it("C9 U-6: the noise bar in the score form, never ± or points", () => {
    expect(needText(0.037)).toBe("it needed more than 0.037 to count");
    expect(needText(0.037)).not.toMatch(/±|point|%/);
  });

  it("the gain line: unknown collector, before the re-runs, first estimate, judged, and the R sentence", () => {
    const base = must(fixture("repeats").gain);
    expect(gainText(null, labels, "day")).toBe("Not known yet: this loop's collector does not report it.");
    expect(gainText({ ...base, bar: null, baseline: false }, labels, "day")).toBe(
      "Not known yet: it needs the starting version's 3 re-runs on check days (at least the fixed margin, 0.020).",
    );
    // C9 U-6: one number form for every loop, 0-1 shares or not
    expect(gainText({ ...base, bar: 3, points: false }, labels, "day")).toContain("about 3.000 can't");
    const one = { ...base, repeats: 1, bar: 0.037, source: "judged" as const };
    expect(gainText(one, labels, "day")).toBe(
      "With 20 check days and 12 unseen days and today's spread, changes smaller than about 0.037 can't be told from noise.",
    );
    expect(gainText({ ...one, points: true }, labels, "day")).not.toMatch(/point|%/);
    expect(gainText({ ...one, source: "first_estimate" as const }, labels, "day")).toContain(
      "noise (a first estimate from the re-runs; once a version is judged the bar can be higher).",
    );
    expect(gainText({ ...one, repeats: 2 }, labels, "day")).toMatch(
      / The bar is smaller than with one run because each day is averaged over 2 runs\.$/,
    );
  });

  it("the headroom warning: none inside or unknown, both sides with what to do, and min loops say lower is better", () => {
    expect(headroomWarning("inside", 0.5, "the baseline", "check days", "days")).toBeNull();
    expect(headroomWarning(null, null, "the baseline", "check days", "days")).toBeNull();
    expect(headroomWarning("little_room", 0.82, "the baseline", "check days", "days")).toBe(
      "This loop has little room to show a gain: the baseline already scores 0.820 on the check days. Use harder days or a smaller model.",
    );
    expect(headroomWarning("too_hard", 0.2, "the baseline", "check days", "days")).toBe(
      "This loop may find it hard to show a gain: the baseline scores only 0.200 on the check days. Use easier days or a larger model.",
    );
    expect(headroomWarning("little_room", 0.1, "the baseline", "check runs", "runs", "min")).toContain(
      "already scores 0.100 on the check runs (lower is better).",
    );
  });

  it("repeats and their cost; the setup estimate counts the unseen part R times", () => {
    expect(repeatsText({ runs: 1, unseen_cost_usd: 0, extra_usd: 0 }, labels)).toBe(
      "1 run per version on the unseen days.",
    );
    expect(repeatsText({ runs: 2, unseen_cost_usd: 0.4, extra_usd: 0.2 }, labels)).toBe(
      "2 runs per version on the unseen days: scoring them has cost $0.40 so far, about $0.20 more than one run each would have.",
    );
    const e = { propose: 0.3, practice: 0.2, check: 0.1, unseen: 0.05 };
    const c = costOutline(e, 2, 3, 3);
    expect(c.setup).toBeCloseTo(0.2 + 3 * 0.1 + 3 * 0.05, 10);
    expect(c.perTry).toBeCloseTo(2 * (0.3 + 0.2 + 0.1) + 3 * 0.05, 10);
    expect(c.unseen).toBeCloseTo(0.15, 10);
    expect(costOutline(e, 2, 1, 3).perTry).toBeCloseTo(1.25, 10);
    expect(setupCostText(e, 2, 3, "unseen days", 3)).toBe(
      "Estimate (list prices): setup about $0.65 (noise re-runs $0.30); each try at most about $1.35, of which $0.15 is the unseen days (3 × $0.05).",
    );
  });

  it("K comes from the pin: the setup estimate counts K check re-runs, not a fixed 3", () => {
    const e = { propose: 0.3, practice: 0.2, check: 0.1, unseen: 0.05 };
    expect(costOutline(e, 2, 1, 5).setup).toBeCloseTo(0.2 + 5 * 0.1 + 0.05, 10);
    expect(costOutline(e, 2, 1, 5).perTry).toBeCloseTo(costOutline(e, 2, 1, 3).perTry, 10);
    expect(setupCostText(e, 2, 1, "unseen days", 5)).toBe(
      "Estimate (list prices): setup about $0.75 (noise re-runs $0.50); each try at most about $1.25, of which $0.05 is the unseen days (1 × $0.05).",
    );
  });

  it("the setting-up line names K from the view's gain, and no number when the gain is unknown", () => {
    const labels = { practice: "practice days", check: "check days", unseen: "unseen days" };
    expect(doingText("setting_up", null, 0, 10, labels, 4)).toBe(
      "Setting up: scoring the starting version and measuring the noise (4 re-runs on check days)",
    );
    expect(doingText("setting_up", null, 0, 10, labels)).toBe(
      "Setting up: scoring the starting version and measuring the noise (re-runs on check days)",
    );
    const v = fixture("setting-up");
    expect(v.gain).not.toBeNull();
    const k5 = { ...v, gain: v.gain === null ? null : { ...v.gain, reruns: 5 } };
    expect(storyLines(k5).now).toContain("(5 re-runs on check days)");
  });

  it("the paired warning: only with R > 1 and fewer than 5 unseen items, the check named in the loop's unit", () => {
    expect(pairedWarning(4, 2, "unseen days", "day")).toBe(
      "Only 4 unseen days: with more than one run per version, the day-by-day check needs at least 5, so no version could pass. Use 1 run per version or add unseen days.",
    );
    expect(pairedWarning(4, 2, "unseen tasks", "task")).toContain("the task-by-task check");
    expect(pairedWarning(5, 3, "unseen days", "day")).toBeNull();
    expect(pairedWarning(2, 1, "unseen days", "day")).toBeNull();
  });

  it("C9 U-13: the paired check's name, and the singular where only the plural is served", () => {
    expect(pairedName("day")).toBe("the day-by-day check");
    expect(singularOf("days")).toBe("day");
    expect(singularOf("tasks")).toBe("task");
    expect(singularOf("entries")).toBe("entry");
    expect(singularOf("glass")).toBe("item");
    for (const odd of ["boxes", "statuses", "batches", "dishes", "quizzes"])
      expect(singularOf(odd)).toBe("item");
    expect(singularOf("data")).toBe("item");
    expect(singularOf("s")).toBe("item");
  });
});

describe("C9 U-1 and U-9: a version that did not pass never reads as a win", () => {
  const view = fixture("approved");
  const point = (over: Partial<(typeof view.chart.points)[number]>) => ({
    ...must(view.chart.points[1]),
    label: "better" as const,
    improvement: 0.1,
    bar: 0.05,
    ...over,
  });

  it("the rules' rejections and your own turn-down are worded apart", () => {
    expect(STATUS_WORDS.turned_down).toBe("rejected by the rules");
    expect(STATUS_WORDS.rejected).toBe("turned down by you");
  });

  it("turned down, crashed and rejected did not pass; every other status did", () => {
    expect(passed({ status: "turned_down" })).toBe(false);
    expect(passed({ status: "crashed" })).toBe(false);
    expect(passed({ status: "rejected" })).toBe(false);
    for (const s of [
      "start",
      "candidate",
      "not_picked",
      "carded",
      "superseded",
      "approved",
      "dropped",
    ] as const)
      expect(passed({ status: s })).toBe(true);
    expect(shownLabel({ status: "turned_down", label: "better" })).toBeNull();
    expect(shownLabel({ status: "approved", label: "better" })).toBe("better");
  });

  it("status first, then the reason, then the numbers as a 'though'", () => {
    const p = point({ status: "turned_down" });
    expect(notPassedText(p, "too few days changed between versions to tell it from luck")).toBe(
      "rejected by the rules: too few days changed between versions to tell it from luck, though +0.100 looked better",
    );
    expect(notPassedText(point({ status: "rejected" }), null)).toBe(
      "turned down by you, though +0.100 looked better",
    );
    expect(notPassedText(point({ status: "crashed", label: "worse", improvement: -0.02 }), null)).toBe(
      "crashed; it was also worse (-0.020)",
    );
    expect(
      notPassedText(point({ status: "turned_down", label: "within_noise", improvement: 0.01 }), null),
    ).toBe("rejected by the rules; +0.010 was within the noise");
    // the reason already says "within the noise": the number once, the words once
    expect(
      notPassedText(
        point({ status: "turned_down", label: "within_noise", improvement: 0.01 }),
        "the gain was within the noise",
      ),
    ).toBe("rejected by the rules: only +0.010, within the noise");
    expect(
      notPassedText(point({ status: "turned_down", label: null, improvement: null }), "a line was too long"),
    ).toBe("rejected by the rules: a line was too long");
  });

  it("the table cell and the tooltip lead with the status, never 'better'", () => {
    const p = point({ status: "turned_down" });
    expect(judgedText(p, null)).toBe("rejected by the rules, though +0.100 looked better");
    expect(judgedText(point({ status: "approved" }), null)).toBe(
      "better (+0.100; it needed more than 0.050 to count)",
    );
    expect(judgedText(point({ status: "approved", label: null }), null)).toBe("approved by you");
    const tip = pointText(
      p,
      view.labels,
      view.chart.baseline.version,
      "day",
      "too few days changed between versions to tell it from luck",
    );
    expect(tip).toMatch(
      /; rejected by the rules: too few days changed between versions to tell it from luck, though \+0\.100 looked better$/,
    );
    expect(tip).not.toContain("better than the version");
  });

  it("the reason comes from the version's turn-down feed line (its code, never its sentence)", () => {
    const v = {
      loop: { ...view.loop, noun: "day", noun_plural: "days" },
      feed: [
        { at: 2, text: "Proposed version 9", details: { version: 9 } },
        {
          at: 1,
          text: "Version 9 rejected",
          details: { version: 9, gate: "paired", reason: "too_few_changed" },
        },
      ],
    };
    expect(rejectReason(v, 9)).toBe("too few days changed between versions to tell it from luck");
    expect(rejectReason(v, 8)).toBeNull(); // gone from the newest 200 lines
    expect(
      rejectReason(
        { ...v, feed: [{ at: 1, text: "x", details: { version: 9, gate: "scope", reason: "scope" } }] },
        9,
      ),
    ).toBeNull();
    expect(reasonWords("all_ties", "task", "tasks")).toBe("every task tied");
    expect(reasonWords("not_on_enough_items", "task", "tasks")).toBe("not better on enough tasks");
    expect(reasonWords("toString", "day", "days")).toBeNull();
  });

  it("C9 U-15/U-2: a loop is named by its goal, else its name", () => {
    expect(loopTitle({ name: "calendar", goal: "Schedules your day" })).toBe("Schedules your day");
    expect(loopTitle({ name: "calendar", goal: null })).toBe("calendar");
  });
});

describe("the story card's four lines", () => {
  it("setting up: no score yet, the setup step and its spend, needs nothing", () => {
    const s = storyLines(fixture("setting-up"));
    expect(s.improving).toBe("Schedules your day to match your calendar");
    expect(s.bestTitle).toBe("Starting version");
    expect(s.best).toBe("Measuring version 1 first: no score on unseen days yet");
    expect(s.now).toBe(
      "Setting up: scoring the starting version and measuring the noise (3 re-runs on check days); $0.16 spent of $8.00",
    );
    expect(s.needs).toBe("Nothing");
  });

  it("mid-loop: the start is still the best, and the version being tried with the try count", () => {
    const s = storyLines(fixture("mid-loop"));
    expect(s.bestTitle).toBe("Starting version");
    expect(s.best).toBe("Version 3, 0.560 on unseen tasks; no better version yet");
    expect(s.now).toBe("Trying version 8 on practice tasks (try 5 of 10); $2.03 spent of $25.00");
    expect(s.needs).toBe("Nothing");
  });

  it("a pending card: the best is the candidate against the baseline with the noise words, building on it", () => {
    const s = storyLines(fixture("pending"));
    expect(s.bestTitle).toBe("Waiting for your OK");
    expect(s.best).toBe(
      "Version 3, 0.710 on unseen days; the baseline, version 1, scores 0.640: better, beyond the noise",
    );
    expect(s.now).toBe(
      "Writing a new version (try 2 of 10), building on version 3 while it waits for your OK; $2.15 spent of $15.00",
    );
    expect(s.needs).toBe("Approve version 3?");
  });

  it("stopped: the stop in words, crashes worded apart from turn-downs", () => {
    expect(storyLines(fixture("crash-streak")).now).toBe("Stopped: 3 crashes in a row; $0.60 spent of $8.00");
    expect(storyLines(fixture("approved")).now).toBe("Stopped: all 3 tries done; $2.19 spent of $8.00");
    // C9 U-4: the approved version in the Loops list's words
    expect(storyLines(fixture("approved")).bestTitle).toBe("Approved version");
    expect(storyLines(fixture("approved")).best).toBe(
      "Version 2, 0.680 on unseen days; the baseline, version 1, scores 0.620: better, beyond the noise",
    );
  });

  it("C9 U-4: a moved active version that is neither the start nor approved is the version in use", () => {
    const view = fixture("approved");
    const points = view.chart.points.map((p) =>
      p.version === view.story.active.version ? { ...p, status: "superseded" as const } : p,
    );
    expect(storyLines({ ...view, chart: { ...view.chart, points } }).bestTitle).toBe("Version in use");
  });

  it("C9 U-2: without a served goal the story says the loop's name", () => {
    const view = fixture("approved");
    expect(storyLines({ ...view, loop: { ...view.loop, goal: null } }).improving).toBe(view.loop.name);
  });

  it("a pooled main score: the noise word says which numbers it compares (review H1)", () => {
    const view = fixture("approved");
    const points = view.chart.points.map((p) => ({
      ...p,
      unseen: p.unseen === null ? null : p.unseen + 0.1,
    }));
    const s = storyLines({
      ...view,
      story: {
        ...view.story,
        active: { ...view.story.active, unseen: 0.78 },
        baseline: { ...view.story.baseline, unseen: 0.72 },
      },
      chart: { ...view.chart, points },
    });
    expect(s.best).toBe(
      "Version 2, 0.780 on unseen days; the baseline, version 1, scores 0.720: better, beyond the noise (on the average per day: 0.680 against 0.620)",
    );
  });

  it("a baseline without item scores has no noise words, and says so", () => {
    const view = fixture("pending");
    const s = storyLines({
      ...view,
      story: { ...view.story, best_vs_baseline: null, baseline: { ...view.story.baseline, unseen: null } },
    });
    expect(s.best).toContain(
      "the baseline (version 1) has no score on unseen days, so the two are not compared (no noise measure for it)",
    );
    expect(s.best).not.toMatch(/better|worse|within/);
  });
});

describe("the Loops list's state line", () => {
  it.each([
    ["setting-up", "Setting up: measuring the starting version"],
    ["mid-loop", "Running: trying version 8, 5 of 10"],
    ["crash-streak", "Stopped: 3 crashes in a row"],
    ["pending", "Waiting for your OK on version 3 (still running: try 2 of 10)"],
    ["superseded", "Waiting for your OK on version 5 (still running: try 3 of 10)"],
    ["approved", "Stopped: all 3 tries done"],
  ] as const)("%s", (key, text) => {
    expect(rowState(rowOf(key))).toBe(text);
  });

  it("a plateau, a slot wait and a stopped loop with a card left", () => {
    const row = rowOf("mid-loop");
    expect(rowState({ ...row, status: "stopped", stop_reason: "plateau", turndowns: 4 })).toBe(
      "Stopped: 4 versions in a row were rejected by the rules",
    );
    expect(rowState({ ...row, trying_version: null, step: "waiting_for_slot" })).toBe(
      "Running: waiting for its turn to run, 5 of 10",
    );
    expect(rowState({ ...row, status: "stopped", stop_reason: "user", pending_version: 7 })).toBe(
      "Stopped by you; version 7 waits for your OK",
    );
    expect(rowState({ ...row, status: "stopped", stop_reason: null })).toBe("Stopped");
  });

  it("every fixture row has a state line without a code name", () => {
    for (const row of FIXTURE_ROWS) expect(rowState(row)).not.toMatch(/\b(train|dev|holdout)\b|_/i);
  });
});

describe("stops, steps and streaks", () => {
  it.each([
    ["iterations", "Stopped: all 10 tries done"],
    ["plateau", "Stopped: 4 versions in a row were rejected by the rules"],
    ["cost_cap", "Stopped: the next step would have passed the cost cap"],
    ["wall", "Stopped: the loop's time limit was reached"],
    ["user", "Stopped by you"],
    ["crashes", "Stopped: 3 crashes in a row"],
    [
      "unseen_used_up",
      "Stopped: the unseen items have been scored as often as they safely can be. A fresh set of unseen items is needed to go on.",
    ],
  ] as const)("%s", (reason, text) => {
    expect(stopText(reason, { iterations: 10, plateau: 4, crashLimit: 3 })).toBe(text);
  });

  it("the used-up unseen set is named in the loop's own noun, never always days", () => {
    const view = { iterations: 10, unseen: "unseen tasks" };
    expect(stopText("unseen_used_up", view)).toBe(
      "Stopped: the unseen tasks have been scored as often as they safely can be. A fresh set of unseen tasks is needed to go on.",
    );
    expect(stopText("unseen_used_up", { iterations: 10 })).not.toMatch(/days/);
  });

  it("each step in words", () => {
    const labels = fixture("mid-loop").labels;
    expect(doingText("checking_rules", 9, 3, 10, labels)).toBe(
      "Checking version 9 against the rules (try 3 of 10)",
    );
    expect(doingText("checking_rules", null, 3, 10, labels)).toBe(
      "Checking a new version against the rules (try 3 of 10)",
    );
    expect(doingText("scoring_check", 9, 3, 10, labels)).toBe(
      "Trying version 9 on check tasks (try 3 of 10)",
    );
    expect(doingText("scoring_unseen", 9, 3, 10, labels)).toBe(
      "Trying version 9 on unseen tasks (try 3 of 10)",
    );
    expect(doingText("waiting_for_slot", null, 3, 10, labels)).toBe(
      "Waiting for its turn to run (try 3 of 10)",
    );
    expect(doingText("between_tries", null, 3, 10, labels)).toBe("Between tries (3 of 10 done)");
    expect(doingText("stopped", null, 3, 10, labels)).toBe("Stopped");
  });

  it("rejections and crashes in a row are counted apart (a crash neither adds to nor breaks the rejection row)", () => {
    expect(streakText(fixture("mid-loop"))).toBe(
      "3 versions in a row rejected by the rules (the loop stops at 4) · no crashes in a row (it stops at 3)",
    );
    const one = fixture("mid-loop");
    expect(streakText({ ...one, streaks: { ...one.streaks, turndowns: 1, crashes: 1 } })).toBe(
      "1 version in a row rejected by the rules (the loop stops at 4) · 1 crash in a row (it stops at 3)",
    );
  });
});

describe("the promotion card's question and the superseded line", () => {
  it("a first card (plan §8.2)", () => {
    const view = fixture("pending");
    expect(cardQuestion(must(view.card), view.labels)).toBe(
      "Version 3 beat version 1 on unseen days by +0.070 · cost $1.70 · Approve?",
    );
  });

  it("a card that replaced another (plan §6.4)", () => {
    const view = fixture("superseded");
    expect(cardQuestion(must(view.card), view.labels)).toBe(
      "Version 5 beat active version 3 on unseen tasks by +0.160 · cost $0.44 · Approve 5?",
    );
    expect(supersededBy(must(view.superseded[0]), view)).toBe(5);
    expect(supersededBy(must(view.card), view)).toBeNull();
  });
});

describe("chart words", () => {
  it("each point's tooltip says better, worse or within the noise, with the numbers", () => {
    const view = fixture("approved");
    const [start, approved, checkOnly, within] = view.chart.points;
    expect(pointText(must(start), view.labels, 1)).toBe(
      "Version 1, 0.600 on practice days, 0.620 on unseen days: the starting point",
    );
    expect(pointText(must(approved), view.labels, 1)).toBe(
      "Version 2, 0.640 on practice days, 0.680 on unseen days: better than the version it was judged against, beyond the noise (+0.060; it needed more than 0.037 to count)",
    );
    expect(pointText(must(checkOnly), view.labels, 1)).toBe(
      "Version 3, 0.640 on practice days; rejected by the rules",
    );
    expect(pointText({ ...must(checkOnly), status: "dropped" }, view.labels, 1)).toBe(
      "Version 3, 0.640 on practice days: not judged on unseen days (dropped)",
    );
    // C9 U-1: version 4 was within the noise and rejected by the rules: the status leads
    expect(pointText(must(within), view.labels, 1)).toMatch(
      /days; rejected by the rules; \+0\.005 was within the noise$/,
    );
    expect(pointText({ ...must(within), status: "carded" }, view.labels, 1)).toContain(
      "within the noise of the version it was judged against (+0.005",
    );
    expect(
      pointText({ ...must(within), status: "carded", label: "worse", improvement: -0.05 }, view.labels, 1),
    ).toContain("worse than the version it was judged against, beyond the noise (-0.050");
  });

  it("the y axis is zoomed to the data and the band, kept inside 0..1 for rates (review M-c, L-b)", () => {
    const [lo, hi] = scoreDomain([0.6, 0.7]);
    expect(lo).toBeCloseTo(0.58, 6); // padded by at least 0.02
    expect(hi).toBeCloseTo(0.72, 6);
    expect(scoreDomain([])).toEqual([0, 1]);
    expect(scoreDomain([0.01, 0.99])).toEqual([0, 1]); // padded, then held inside 0..1
    expect(scoreDomain([2, 4])).toEqual([1.7, 4.3]);
    expect(scoreDomain([-1, 1])[0]).toBeLessThan(-1);
    expect(scoreDomain([5, 5])).toEqual([4.5, 5.5]);
    expect(areRates([0, 0.5, 1])).toBe(true);
    expect(areRates([0.5, 1.2])).toBe(false);
    // a band past 1 (a 0.98 average with a 0.05 bar) is clipped for rates, kept for other scores
    const [bandLo, bandHi] = bandEdges({ center: 0.98, half_width: 0.05 }, true);
    expect(bandLo).toBeCloseTo(0.93, 6);
    expect(bandHi).toBe(1);
    expect(bandEdges({ center: 0.02, half_width: 0.05 }, true)[0]).toBe(0);
    expect(bandEdges({ center: 0.98, half_width: 0.05 }, false)[1]).toBeCloseTo(1.03, 6);
    expect(tickDecimals([0.6, 0.72])).toBe(2);
    expect(tickDecimals([0, 1])).toBe(1);
    expect(tickDecimals([0, 40])).toBe(0);
    expect(chartSummary(fixture("mid-loop"))).toBe("Scores of 4 versions, 1 judged on unseen tasks");
  });
});

describe("best of N, times and the feed's kinds", () => {
  it("best of 3 in words (plan §8.1)", () => {
    expect(bestOfLines(fixture("pending"))).toEqual([
      "Try 1: tried 3 versions at once; picked version 3, the best on check days; the 3 attempts cost $1.70",
    ]);
    const view = fixture("pending");
    expect(bestOfLines({ ...view, tries: [{ ...must(view.tries[0]), picked: null }] })[0]).toContain(
      "none could be picked",
    );
    expect(bestOfLines(fixture("mid-loop"))).toEqual([]);
  });

  it("ago in words", () => {
    expect(agoText(10)).toBe("just now");
    expect(agoText(240)).toBe("4 min ago");
    expect(agoText(7200)).toBe("2 h ago");
    expect(agoText(3 * 86_400)).toBe("3 d ago");
    expect(signedText(-0.0042)).toBe("-0.004");
  });

  it("crashes and turn-downs are told apart; a skip is neither", () => {
    const kinds = fixture("mid-loop").feed.map((l) => [l.text, feedKind(l)] as const);
    expect(kinds.find(([t]) => t.startsWith("Version 5 crashed"))?.[1]).toBe("crash");
    expect(kinds.find(([t]) => t.startsWith("Version 4 rejected by the rules"))?.[1]).toBe("turn-down");
    expect(kinds.find(([t]) => t.startsWith("Proposed version 4"))?.[1]).toBe("plain");
    expect(
      feedKind({ at: 0, text: "A proposal was the same as version 4: skipped", details: { gate: "repeat" } }),
    ).toBe("plain");
    expect(feedKind(must(fixture("crash-streak").feed[1]))).toBe("crash");
  });

  it("C9 U-9: every rules rejection in the fixtures (any gate) is a turn-down; the new score and stop lines are plain", () => {
    const lines = Object.values(FIXTURES).flatMap((f) => f.detail.feed);
    const rejected = lines.filter((l) => / rejected by the rules: /.test(l.text));
    expect(rejected.length).toBeGreaterThan(5);
    for (const l of rejected) expect([l.text, feedKind(l)]).toEqual([l.text, "turn-down"]);
    // the gates the fixtures cover: the size budget, a broken rule, the check days, the noise, the day-by-day check
    const gates = new Set(rejected.map((l) => l.details["gate"]));
    for (const gate of ["budget", "hard_checks", "check_score", "noise_floor", "paired"])
      expect(gates).toContain(gate);
    const kindOf = (start: string) => feedKind(must(lines.find((l) => l.text.startsWith(start))));
    expect(kindOf("Version 6 rejected by the rules: it broke the rule 'no network calls'")).toBe("turn-down");
    expect(kindOf("Version 6 rejected by the rules: only 4 days changed between versions")).toBe("turn-down");
    expect(kindOf("A proposal crashed: the writer stopped with an error")).toBe("crash");
    expect(kindOf("Version 5 crashed: the grader stopped with an error")).toBe("crash");
    expect(kindOf("Stopped: 3 versions in a row were rejected by the rules")).toBe("plain");
    expect(kindOf("Version 4 scored 0.685 on unseen days: within the noise of version 2")).toBe("plain");
    expect(kindOf("Version 5 is better than the active version 3 beyond the noise")).toBe("plain");
  });
});

describe("setup helpers", () => {
  it("number fields stay in bounds and snap to their step", () => {
    expect(clampTo(70, [1, 50], 10)).toBe(50);
    expect(clampTo(0, [1, 50], 10)).toBe(1);
    expect(clampTo(Number.NaN, [1, 50], 10)).toBe(10);
    expect(clampTo(7.3, [0.5, 200], 8, 0.5)).toBe(7.5);
  });

  it("best of N warns about the time limit; best of 1 does not", () => {
    expect(wallNote({ iterations: 10, best_of: 1 }, 14_400)).toBeNull();
    expect(wallNote({ iterations: 10, best_of: 3 }, 14_400)).toBe(
      "Best of 3 tries 3 versions each time, so a loop takes about 3 times as long: with the 4 h time limit, about 3 tries fit; more may be cut short by the limit.",
    );
    // review M3: the suggestion comes from the time limit, not from the tries typed, and goes once they fit
    expect(wallNote({ iterations: 3, best_of: 3 }, 14_400)).toBeNull();
    expect(wallNote({ iterations: 4, best_of: 3 }, 14_400)).toContain("about 3 tries fit");
    expect(wallNote({ iterations: 50, best_of: 2 }, 14_400)).toContain("about 5 tries fit");
  });
});
