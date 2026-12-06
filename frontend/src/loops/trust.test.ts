import { describe, expect, it } from "vitest";
import type { ABView, Hygiene, Tradeoff } from "./api";
import { liveCaption, markText, tradeoffMarks } from "./TradeoffChart";
import {
  abLine,
  doingWithGlance,
  goLiveLine,
  liveSpot,
  looksLine,
  needsWithGlance,
  runCostText,
  slicesLine,
  tradeoffLine,
  trustGlance,
  TRUST_WORDS,
  weakSliceText,
} from "./trust";
import { abBody, appearance, entry, lineageBody, must, promotionBody, VERSION_B } from "./testing";

/*
 * 5.2 UV, tidy cases (one rule each): every trust part's summary line in each state, the glance words, where the live
 * version is, and the trade-off chart's marks. The realistic loop is in TrustParts.test.tsx.
 */

const candidate = must(promotionBody().candidates[0]);
const shadow = {
  target: VERSION_B,
  number: 7,
  batch: 1,
  items: 40,
  needed: 12,
  margin: 0.03,
  cost_cap_usd: 0.6,
  spent_usd: 0.14,
  step: "active" as const,
};
const result = {
  items: 40,
  needed: 12,
  margin: 0.03,
  spent_usd: 0.32,
  verdict: "no_worse" as const,
  mean_diff: 0.01,
  lower: -0.008,
};

describe("going live: the summary line", () => {
  it("an approved version waiting: it can go live, and the fold opens (a question for the user)", () => {
    expect(goLiveLine(promotionBody())).toEqual({
      text: "Version 7 is approved and can go live.",
      needsUser: true,
    });
  });

  it("while the loop runs it still says so, but asks nothing yet: stop the loop first", () => {
    expect(goLiveLine(promotionBody({ blocked: "run_live" }))).toEqual({
      text: "Version 7 is approved and can go live; stop the loop first.",
      needsUser: false,
    });
  });

  it("a shadow test running says which version (its items, step and spend are in the panel below), and asks nothing", () => {
    expect(goLiveLine(promotionBody({ shadow, blocked: "shadow_running", candidates: [] }))).toEqual({
      text: "Shadow test of version 7 running.",
      needsUser: false,
    });
  });

  it("a shadow test recorded as running with nothing scoring it: end it (a question)", () => {
    expect(goLiveLine(promotionBody({ blocked: "shadow_running", shadow: null }))).toEqual({
      text: TRUST_WORDS.leftoverShadow,
      needsUser: true,
    });
  });

  it("after a shadow test: its verdict in fixed words, and keeping the live version when that is recommended", () => {
    expect(
      goLiveLine(promotionBody({ candidates: [{ ...candidate, result, recommend: "go_live" }] })).text,
    ).toBe("Version 7 passed its shadow test (no worse than the live version): it can go live.");
    const worse = {
      ...candidate,
      result: { ...result, verdict: "worse" as const },
      recommend: "keep_active" as const,
    };
    expect(goLiveLine(promotionBody({ candidates: [worse] }))).toEqual({
      text: "Version 7 was worse than the live version in its shadow test: keeping the live version is recommended.",
      needsUser: false, // a recommendation to keep what is live asks nothing: the fold stays folded (as the glance)
    });
  });

  it("two approved versions are counted, with what is live now", () => {
    const two = [candidate, { ...candidate, id: "x", number: 8 }];
    expect(goLiveLine(promotionBody({ candidates: two })).text).toBe(
      "2 approved versions can go live. Live now: version 5.",
    );
  });

  it("nothing waiting: what is live, and how many earlier live versions can be put back", () => {
    expect(goLiveLine(promotionBody({ candidates: [] }))).toEqual({
      text: "Live now: version 5. 1 earlier live version can be put back.",
      needsUser: false,
    });
    expect(goLiveLine(promotionBody({ candidates: [], reverts: [] })).text).toBe(
      "Live now: version 5. Nothing is waiting to go live.",
    );
    expect(goLiveLine(promotionBody({ candidates: [], reverts: [], active: null })).text).toBe(
      "No version is live yet. Nothing is waiting to go live.",
    );
  });

  it("an unreadable history says nothing can move, whatever else was sent", () => {
    expect(goLiveLine(promotionBody({ readable: false })).text).toBe(TRUST_WORDS.unreadable);
    expect(goLiveLine(promotionBody({ blocked: "history_unreadable", shadow })).text).toBe(
      TRUST_WORDS.unreadable,
    );
  });
});

const hygiene: Hygiene = {
  state: "ok",
  looks: 3,
  unseen: 12,
  warn_at: 6,
  fresh_at: 12,
  overridden: false,
  line: null,
  readable: true,
  segment: null,
  segments: [],
};

describe("looks at the unseen items: the summary line", () => {
  it("at ok: the count against the warning point", () => {
    expect(looksLine(hygiene, "unseen days").text).toBe(
      "3 looks at the 12 unseen days; a warning comes at 6.",
    );
  });

  it("at warn and at fresh set needed: the collector's own line, never a question that opens the fold", () => {
    const warn = {
      ...hygiene,
      state: "warn" as const,
      looks: 7,
      line: "7 looks at 12 unseen days: results are starting to fit these days",
    };
    expect(looksLine(warn, "unseen days")).toEqual({ text: warn.line, needsUser: false });
    const worn = {
      ...hygiene,
      state: "fresh_set_needed" as const,
      looks: 12,
      line: "12 looks at 12 unseen days: they are worn. Ask for a fresh set",
    };
    // a fresh set needed asks the user (the glance says it too): its fold opens
    expect(looksLine(worn, "unseen days")).toEqual({ text: worn.line, needsUser: true });
  });

  it("looks that could not be read say so (no count that may be wrong)", () => {
    expect(looksLine({ ...hygiene, readable: false }, "unseen days").text).toBe(
      "The looks could not be read.",
    );
  });
});

describe("weak spots: the summary line", () => {
  const slices = { names: ["a", "b", "c"], count: 3, margin: 0.05, min_items: 5 };
  const weak = { version: 4, weak: 2, of: 3, scored: 3, mean: 0.7, rows: [] };

  it("the newest scored version's weak count", () => {
    expect(
      slicesLine({ slices, slices_ignored: 0, weakness: [{ ...weak, version: 2, weak: 0 }, weak] })?.text,
    ).toBe("2 of 3 watched spots weak in version 4, the newest version scored on the check items.");
  });

  it("declared but not scored yet; only undeclared ones dropped; none at all: no part", () => {
    expect(slicesLine({ slices, slices_ignored: 0, weakness: [] })?.text).toBe(
      "3 spots watched; none scored yet.",
    );
    expect(slicesLine({ slices: null, slices_ignored: 1, weakness: [] })?.text).toBe(
      "No spots watched; 1 undeclared spot ignored.",
    );
    expect(slicesLine({ slices: null, slices_ignored: 0, weakness: [] })).toBeNull();
  });

  it("a weak slice is named at privacy off and placed otherwise (the collector sends no names)", () => {
    expect(weakSliceText(2, 12, 0.6, ["x", "mondays"])).toBe("mondays: 0.600");
    expect(weakSliceText(2, 12, 0.6, null)).toBe("spot 2 of 12: 0.600");
  });
});

describe("A/B: the summary line", () => {
  const running = {
    ab_id: "0123456789abcdef",
    a: VERSION_B,
    b: VERSION_B,
    split: "holdout" as const,
    items: 12,
    cost_cap_usd: 2,
    spent_usd: 0.1,
    looks: 1,
    step: "a" as const,
  };

  it("running: on which items, how many, the looks so far", () => {
    expect(abLine(abBody({ running })).text).toBe("A/B running on 12 unseen items, 1 look so far.");
  });

  it("left over: end it (a question)", () => {
    expect(abLine(abBody({ recorded_running: "0123456789abcdef" }))).toEqual({
      text: TRUST_WORDS.leftoverAB,
      needsUser: true,
    });
  });

  it("finished: the newest answer in the collector's words, with how many earlier ones the details hold", () => {
    const one = abBody();
    expect(abLine(one).text).toBe(
      "Last answer: Version 7 is within the noise of version 5 (+0.010; the bar was 0.040).",
    );
    const r = must(one.results[0]);
    const two: ABView = { ...one, results: [r, { ...r, ab_id: "fedcba9876543211" }] };
    expect(abLine(two).text).toMatch(/\(1 earlier answer in the details\)\.$/);
  });

  it("none yet, or too few versions to compare", () => {
    expect(abLine(abBody({ results: [] })).text).toBe(TRUST_WORDS.noAB);
    expect(abLine(abBody({ results: [], options: [must(abBody().options[0])] })).text).toBe(
      TRUST_WORDS.tooFew,
    );
  });
});

const tradeoff: Tradeoff = {
  points: [
    { version: 1, status: "start", cost_per_run: 0.08, check: 0.6 },
    { version: 2, status: "approved", cost_per_run: 0.09, check: 0.65 },
    { version: 3, status: "turned_down", cost_per_run: 0.08, check: 0.6 },
    { version: 4, status: "crashed", cost_per_run: 0.12, check: null },
    { version: 5, status: "turned_down", cost_per_run: 0.08, check: 0.6 },
  ],
  share: 0.2,
  sigmas: 3,
};

describe("cost against score", () => {
  it("the summary: how many versions and their cost per run, lowest to highest", () => {
    expect(tradeoffLine(tradeoff)?.text).toBe("5 versions, $0.080 to $0.120 a run.");
    expect(tradeoffLine({ ...tradeoff, points: [must(tradeoff.points[0])] })?.text).toBe(
      "1 version, $0.080 a run.", // D9 P-15: "all" only with two or more
    );
    expect(tradeoffLine(null)).toBeNull();
    expect(tradeoffLine({ ...tradeoff, points: [] })).toBeNull();
    expect(runCostText(0.25)).toBe("$0.25");
  });

  it("the chart's marks: a version with no check score is left out; same cost and score share a mark only when both passed or both did not", () => {
    const marks = tradeoffMarks(tradeoff, { kind: "unknown" });
    expect(marks.map((m) => [m.versions, m.passed])).toEqual([
      [[1], true],
      [[2], true],
      [[3, 5], false],
    ]);
    expect(marks.flatMap((m) => m.versions)).not.toContain(4);
  });

  it("the live version is marked only when it is in this run", () => {
    const here = tradeoffMarks(tradeoff, { kind: "here", number: 2 });
    expect(here.filter((m) => m.live).map((m) => m.versions)).toEqual([[2]]);
    expect(tradeoffMarks(tradeoff, { kind: "elsewhere", number: 2 }).some((m) => m.live)).toBe(false);
    expect(markText(must(here[1]), "check days")).toBe("v2: $0.090 a run, 0.650 on check days (live)");
  });

  it("the caption says where the live version is, and nothing when the record does not say", () => {
    expect(liveCaption({ kind: "here", number: 2 }, true)).toBe(
      "The ringed mark is the live version (version 2).",
    );
    expect(liveCaption({ kind: "here", number: 4 }, false)).toBe(
      "The live version (version 4) has no check score in this run, so it has no mark.",
    );
    expect(liveCaption({ kind: "elsewhere", number: 9 }, false)).toBe(
      "The live version (version 9) comes from another run, so it is not on this chart.",
    );
    expect(liveCaption({ kind: "unknown" }, false)).toBeNull();
  });
});

describe("where the live version is (the dashboard's own record)", () => {
  const live = entry(2, { state: "active", appearances: [appearance({ number: 2, run_id: "run-b" })] });
  it("in this run: its number here; from another run: elsewhere; unread, unreadable or none live: unknown", () => {
    expect(liveSpot(lineageBody([live]), "run-b")).toEqual({ kind: "here", number: 2 });
    expect(liveSpot(lineageBody([live]), "run-c")).toEqual({ kind: "elsewhere", number: 2 });
    expect(liveSpot(undefined, "run-b")).toEqual({ kind: "unknown" });
    expect(liveSpot(lineageBody([live], { readable: false }), "run-b")).toEqual({ kind: "unknown" });
    expect(liveSpot(lineageBody([{ ...live, state: "retired" }]), "run-b")).toEqual({ kind: "unknown" });
  });

  it("a version that appears in two runs is found by this run's own number", () => {
    const twice = entry(1, {
      state: "active",
      appearances: [appearance({ number: 1, run_id: "run-a" }), appearance({ number: 3, run_id: "run-b" })],
    });
    expect(liveSpot(lineageBody([twice]), "run-b")).toEqual({ kind: "here", number: 3 });
  });
});

describe("the glance words", () => {
  it("nothing busy and nothing waiting: no words", () => {
    expect(trustGlance({ promotion: promotionBody({ candidates: [] }), ab: abBody(), hygiene })).toEqual({
      needs: [],
      doing: [],
    });
    expect(trustGlance({ promotion: null, ab: null, hygiene: null })).toEqual({ needs: [], doing: [] });
  });

  it("what needs the user: a version that can go live, a leftover shadow or A/B, a fresh unseen set", () => {
    const g = trustGlance({
      promotion: promotionBody(),
      ab: abBody({ recorded_running: "0123456789abcdef" }),
      hygiene: { ...hygiene, state: "fresh_set_needed" },
    });
    expect(g.needs).toEqual(["version 7 can go live", "end the leftover A/B", "a fresh unseen set"]);
    expect(
      trustGlance({ promotion: promotionBody({ blocked: "shadow_running" }), ab: null, hygiene: null }).needs,
    ).toEqual(["end the leftover shadow test"]);
  });

  it("no go-live word while the loop runs, or when keeping the live version is recommended", () => {
    expect(
      trustGlance({ promotion: promotionBody({ blocked: "run_live" }), ab: null, hygiene: null }).needs,
    ).toEqual([]);
    const keep = {
      ...candidate,
      recommend: "keep_active" as const,
      result: { ...result, verdict: "worse" as const },
    };
    expect(
      trustGlance({ promotion: promotionBody({ candidates: [keep] }), ab: null, hygiene: null }).needs,
    ).toEqual([]);
  });

  it("what is spending: a shadow test, an A/B", () => {
    const running = {
      ...must(abBody().results[0]),
      a: VERSION_B,
      b: VERSION_B,
      cost_cap_usd: 2,
      step: "a" as const,
    };
    const g = trustGlance({
      promotion: promotionBody({ shadow, blocked: "shadow_running" }),
      ab: abBody({ running }),
      hygiene,
    });
    expect(g).toEqual({ needs: [], doing: ["shadow test running", "A/B running"] });
  });

  it("on the story's lines: 'Nothing' gives way to them; a card's question keeps first", () => {
    expect(needsWithGlance("Nothing", [])).toBe("Nothing");
    expect(needsWithGlance("Nothing", ["version 7 can go live", "a fresh unseen set"])).toBe(
      "Version 7 can go live; a fresh unseen set",
    );
    expect(needsWithGlance("Approve version 5?", ["a fresh unseen set"])).toBe(
      "Approve version 5? Also: a fresh unseen set.",
    );
    expect(doingWithGlance("Stopped; $1.00 spent of $8.00", ["shadow test running"])).toBe(
      "Stopped; $1.00 spent of $8.00 · shadow test running",
    );
    expect(doingWithGlance("Stopped", [])).toBe("Stopped");
  });
});
