import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import type { LoopDetail } from "./api";
import { LoopBody, MIRROR_TEXT } from "./LoopPage";
import { findIn } from "./scan";
import {
  abBody,
  appearance,
  entry,
  FIXTURES,
  fixture,
  must,
  promotionBody,
  realisticFixture,
  VERSION_A,
  VERSION_B,
} from "./testing";
import { abLine, looksName, shadowExplained, slicesLine, splitLabel, tradeoffLine } from "./trust";
import { cardQuestion, gainShort, runOrdinals, runOf } from "./words";

/*
 * 5.2 D9 FX3 (docs/briefs/s5-2-fx-d9-fixes.md): the plain-words review's findings, each replayed in its shape so it
 * cannot come back (CLAUDE.md "friction becomes a test"). Tidy cases for one rule each, then the realistic loop (the
 * demo's two-run calendar loop) for what the screen shows. Shape only.
 */

const LABELS = { check: "check days", unseen: "unseen days" };

describe("P-4: the loop's own noun everywhere", () => {
  it("the looks part's name, the slices line and the A/B line say days, never items, for a days loop", () => {
    expect(looksName("unseen days")).toBe("Looks at the unseen days");
    const slices = slicesLine(
      {
        slices: fixture("slices").slices,
        slices_ignored: 0,
        weakness: [{ version: 4, weak: 2, of: 12, scored: 12, mean: 0.6, rows: [] }],
      },
      LABELS,
    );
    expect(slices?.text).toBe(
      "2 of 12 watched spots weak in version 4, the newest version scored on the check days.",
    );
    const running = {
      ab_id: "0123456789abcdef",
      a: VERSION_A,
      b: VERSION_B,
      split: "holdout" as const,
      items: 12,
      spent_usd: 0.1,
      cost_cap_usd: 1,
      looks: 1,
      step: "a" as const,
    };
    expect(abLine(abBody({ running }), LABELS).text).toBe("A/B running on 12 unseen days, 1 look so far.");
    expect(splitLabel("dev", LABELS)).toBe("check days");
    for (const text of [slices?.text, abLine(abBody({ running }), LABELS).text])
      expect(text).not.toMatch(/items/);
  });

  it("on the realistic loop page, the trust parts never say items where the loop counts days", () => {
    const d = realisticFixture();
    expect(d.labels.unseen).toBe("unseen days");
    renderWithData(<LoopBody detail={d} privacy="off" now={FIXTURES.approved.now} />);
    const trust = must(document.querySelector<HTMLElement>("[data-trust]"));
    expect(trust.querySelector('[data-trust-part="looks"] summary')).toHaveTextContent(
      /^Looks at the unseen days/,
    );
    expect(findIn(trust, /\b(check|unseen) items\b/)).toEqual([]);
  });
});

describe("P-15: 'all' only with two or more versions", () => {
  const point = { version: 1, status: "start" as const, cost_per_run: 0.08, check: 0.6 };
  it("one version has no 'all'; two at the same cost do", () => {
    expect(tradeoffLine({ points: [point], share: 0.2, sigmas: 3 })?.text).toBe("1 version, $0.080 a run.");
    expect(tradeoffLine({ points: [point, { ...point, version: 2 }], share: 0.2, sigmas: 3 })?.text).toBe(
      "2 versions, all $0.080 a run.",
    );
  });
});

describe("P-5: the approval card's glance is one line; the story card's gain is short", () => {
  it("the question has the gain, the cost and Approve, and none of the noise numbers", () => {
    const view = fixture("pending");
    const card = must(view.card);
    const q = cardQuestion(card, view.labels);
    expect(q).toBe("Version 3 beat version 1 on unseen days by +0.070 · cost $1.70 · Approve?");
    expect(q).not.toContain(String(card.unseen_items));
    expect(q.length).toBeLessThanOrEqual(80); // one line at 1280 px in the card's heading size
  });

  it("the short gain says rough once for a first estimate, nothing for a judged bar, and stays out before the bar", () => {
    const gain = must(fixture("crash-streak").gain);
    expect(gainShort(gain)).toBe(`about ${(gain.bar ?? 0).toFixed(3)} (rough)`);
    expect(gainShort({ ...gain, source: "judged" })).toBe(`about ${(gain.bar ?? 0).toFixed(3)}`);
    expect(gainShort({ ...gain, bar: null })).toBeNull();
    expect(gainShort(null)).toBeNull();
  });
});

describe("P-6: the shadow test is explained once, where it first shows", () => {
  function renderGoLive(promotion: LoopDetail["promotion"]) {
    const { detail, now } = FIXTURES.approved;
    renderWithData(<LoopBody detail={{ ...detail, promotion }} privacy="semi" now={now} />);
  }

  it("once in the going-live part when a shadow test is offered", () => {
    renderGoLive(promotionBody());
    expect(screen.getAllByText(shadowExplained("days"))).toHaveLength(1);
    expect(
      must(document.querySelector("[data-golive]")).querySelector("[data-shadow-explained]"),
    ).not.toBeNull();
  });

  it("not at all when no shadow test is offered, running or recorded", () => {
    const c = must(promotionBody().candidates[0]);
    renderGoLive(
      promotionBody({
        candidates: [{ ...c, shadow_possible: false, no_shadow: "no_fresh_items", result: null }],
      }),
    );
    expect(screen.queryByText(/A shadow test scores/)).toBeNull();
  });
});

describe("P-14: no file names or refs on screen", () => {
  it("the mirror notice names the loop's own copy, not a ref", () => {
    expect(MIRROR_TEXT).not.toMatch(/\bref\b|loop\.json/);
    const { detail, now } = FIXTURES.approved;
    renderWithData(<LoopBody detail={{ ...detail, ref_mirror: "differs" }} privacy="off" now={now} />);
    expect(screen.getByText(MIRROR_TEXT)).toBeInTheDocument();
  });

  it("the realistic loop page, every fold open, has no plumbing words in its text", () => {
    renderWithData(<LoopBody detail={realisticFixture()} privacy="off" now={FIXTURES.approved.now} />);
    for (const d of document.querySelectorAll("details")) d.open = true;
    const text = document.body.textContent;
    expect(text).not.toMatch(/loop\.json|\bsalt\b|not served yet|Fold to live line|\bv\d+,/);
  });
});

describe("E-M2: the page numbers runs as the collector does", () => {
  const timed = (run: string, at: number, ordinal?: number | null, number = run === "run-b" ? 2 : 1) =>
    appearance({
      run_id: run,
      number,
      proposed_at: at,
      ...(ordinal === undefined ? {} : { run_ordinal: ordinal }),
    });

  it("uses the served run_ordinal when present, even when the page's own count would differ (a cut answer)", () => {
    // the oldest runs were cut from the answer: the page sees two runs, the collector numbers them 5 and 6
    const entries = [
      entry(1, { run: "a", appearances: [timed("run-a", 100, 5)] }),
      entry(2, { run: "b", appearances: [timed("run-b", 200, 6)] }),
    ];
    const ordinals = runOrdinals(entries);
    expect([...ordinals.entries()]).toEqual([
      ["run-a", 5],
      ["run-b", 6],
    ]);
    expect(runOf(must(entries[1]), ordinals)).toBe("run 6");
  });

  it("falls back to its own count when the collector serves no ordinal (absent, or all null)", () => {
    const absent = [
      entry(1, { run: "a", appearances: [timed("run-a", 100)] }),
      entry(2, { run: "b", appearances: [timed("run-b", 200)] }),
    ];
    expect([...runOrdinals(absent).entries()]).toEqual([
      ["run-a", 1],
      ["run-b", 2],
    ]);
    const nulls = [
      entry(1, { run: "a", appearances: [timed("run-a", 100, null)] }),
      entry(2, { run: "b", appearances: [timed("run-b", 200, null)] }),
    ];
    expect([...runOrdinals(nulls).entries()]).toEqual([
      ["run-a", 1],
      ["run-b", 2],
    ]);
  });

  it("a run the collector leaves unnumbered (no recorded time) gets no number beside served ones", () => {
    const entries = [
      entry(1, { run: "a", appearances: [timed("run-a", 100, 3)] }),
      entry(2, {
        run: "b",
        appearances: [appearance({ run_id: "run-b", proposed_at: null, run_ordinal: null })],
      }),
    ];
    const ordinals = runOrdinals(entries);
    expect(ordinals.get("run-a")).toBe(3);
    expect(ordinals.has("run-b")).toBe(false);
  });
});
