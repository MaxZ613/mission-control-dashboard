import { within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import { hygieneSchema, loopDetailSchema, type Hygiene, type LoopDetail, type Segment } from "./api";
import { HygieneFold } from "./Hygiene";
import { LoopBody } from "./LoopPage";
import { segmentMarks } from "./LoopChart";
import { fixture, FIXTURES, must, promotionBody } from "./testing";
import { looksLine } from "./trust";
import { DATASET_REASON_WORDS, segmentText } from "./words";

/*
 * 5.2 D6 (plan §9): the look warning (summary level), the dataset's segments on the chart and in the details fold with
 * the carried looks (detail level), and the worn advice. The "hygiene" fixture is the real collector's view (tools/
 * gen_loop_fixtures.py): 12 of 12 looks on the current data version, after a re-export that moved 2 unseen days.
 */

function withHygiene(detail: LoopDetail, hygiene: Partial<Hygiene> | null): LoopDetail {
  return { ...detail, hygiene: hygiene === null ? null : { ...must(detail.hygiene, "hygiene"), ...hygiene } };
}

describe("the look warning line", () => {
  it("says the fresh-set line on the hygiene fixture, and the worn advice is in the advice list", () => {
    const detail = fixture("hygiene");
    renderWithData(<LoopBody detail={detail} privacy="semi" now={FIXTURES.hygiene.now} />);
    // 5.2 UV: the line is the looks fold's summary (always shown), and the glance says it on "Needs you"
    const line = document.querySelector('[data-trust-part="looks"] [data-trust-line]');
    expect(line?.textContent).toBe(
      "The 12 unseen days have been scored 12 times: results are starting to fit them. A fresh set of unseen days is needed.",
    );
    // (the fixture also waits for an OK: the card's question keeps first)
    expect(document.querySelector('[data-story="needs"]')?.textContent).toBe(
      "Approve version 2? Also: a fresh unseen set.",
    );
    const advice = document.querySelector('[data-advice="unseen_worn"]');
    expect(advice?.textContent).toContain("A fresh set of unseen items is needed");
    expect(advice?.textContent).toContain("Suggested next: more data, relabel data or stop.");
  });

  it("shows the warn line and nothing at ok or when the collector sent none", () => {
    const base = fixture("hygiene");
    const warn = must(
      withHygiene(base, {
        state: "warn",
        looks: 6,
        line: "6 looks at 12 unseen days: results are starting to fit these days",
      }).hygiene,
    );
    expect(looksLine(warn, "unseen days").text).toBe(
      "6 looks at 12 unseen days: results are starting to fit these days",
    );
    // at ok the summary says the count against the warning point (never "0 warnings" or nothing at all)
    const ok = must(withHygiene(base, { state: "ok", looks: 2, line: null }).hygiene);
    expect(looksLine(ok, "unseen days")).toEqual({
      text: "2 looks at the 12 unseen days; a warning comes at 6.",
      needsUser: false,
    });
    expect(looksLine({ ...ok, looks: 1 }, "unseen days").text).toBe(
      "1 look at the 12 unseen days; a warning comes at 6.",
    );
    renderWithData(<LoopBody detail={withHygiene(base, null)} privacy="semi" now={FIXTURES.hygiene.now} />);
    expect(document.querySelector('[data-trust-part="looks"]')).toBeNull();
  });

  it("a loop at ok shows no line, and an older collector without hygiene parses to null", () => {
    expect(fixture("pending").hygiene?.state).toBe("ok");
    renderWithData(<LoopBody detail={fixture("pending")} privacy="semi" now={FIXTURES.pending.now} />);
    expect(document.querySelector('[data-trust-part="looks"] [data-trust-line]')?.textContent).toMatch(
      /^\d+ looks? at the \d+ unseen \w+; a warning comes at \d+\.$/,
    );
    expect(document.querySelector('[data-story="needs"]')?.textContent).not.toMatch(/fresh/);
    const older: Record<string, unknown> = { ...fixture("pending") };
    delete older["hygiene"];
    expect(loopDetailSchema.parse(older).hygiene).toBeNull();
    expect(loopDetailSchema.parse({ ...older, hygiene: { state: "worn" } }).hygiene).toBeNull(); // a bad one: null
  });
});

describe("the dataset's segments", () => {
  it("the details fold lists each data version with its looks and the carried looks", () => {
    const detail = fixture("hygiene");
    renderWithData(<HygieneFold detail={detail} />);
    const fold = must(document.querySelector<HTMLElement>('[data-fold="hygiene-segments"]'), "the fold");
    expect(within(fold).getByText("Looks per data version")).toBeInTheDocument();
    expect(fold.textContent).toContain(
      "Warns at 6 looks and asks for a fresh set at 12 (sized to the 12 unseen days).",
    );
    const items = fold.querySelectorAll("li[data-segment]");
    expect(items).toHaveLength(2);
    expect(items[0]?.textContent).toBe("Data version 1: 3 looks at the unseen days.");
    expect(items[1]?.textContent).toBe(
      "Data version 2 from version 2 (the split moved): 12 looks at the unseen days. Moved: 2 days moved from the unseen days to the check days; looks carried with them: 3 looks. New: 2 days; to a waiting shadow: 0 days.",
    );
  });

  it("says not reported for counts the grader did not send, never a number", () => {
    const detail = fixture("hygiene");
    const seg: Segment = {
      ...must(detail.hygiene?.segments[1], "segment 2"),
      reason: "unknown",
      moved_from_unseen: "not_reported",
      looks_carried: "not_reported",
      new_items: "not_reported",
      to_shadow: "not_reported",
      version: null,
      looks: 1,
    };
    expect(segmentText(seg, "day", "days", detail.labels)).toBe(
      "Data version 2 (the reason was not reported): 1 look at the unseen days. Moved: not reported; looks carried with them: not reported. New: not reported; to a waiting shadow: not reported.",
    );
    expect(Object.keys(DATASET_REASON_WORDS).sort()).toEqual([
      "items_added",
      "re_export",
      "split_moved",
      "unknown",
    ]);
  });

  it("no segments: no fold", () => {
    renderWithData(<HygieneFold detail={fixture("pending")} />);
    expect(document.querySelector('[data-fold="hygiene-segments"]')).toBeNull();
  });

  it("the chart marks where a changed data version starts, with its reason; a change with no version is not drawn", () => {
    const detail = fixture("hygiene");
    const segments = must(detail.hygiene, "hygiene").segments;
    const marks = segmentMarks(detail.chart.points, segments);
    expect(marks.map((m) => [m.segment.segment, detail.chart.points[m.index]?.version])).toEqual([[2, 2]]);
    const noVersion = segments.map((s) => ({ ...s, version: null }));
    expect(segmentMarks(detail.chart.points, noVersion)).toEqual([]);
    renderWithData(<LoopBody detail={detail} privacy="semi" now={FIXTURES.hygiene.now} />);
    const line = must(document.querySelector('[data-mark="segment"]'), "the segment line");
    expect(line.getAttribute("data-segment")).toBe("2");
    expect(line.querySelector("title")?.textContent).toBe(
      "Data version 2 starts at version 2: the split moved",
    );
  });

  it("the hygiene schema refuses a raw version string where a count belongs", () => {
    const good = must(fixture("hygiene").hygiene, "hygiene");
    expect(hygieneSchema.safeParse(good).success).toBe(true);
    const bad = { ...good, segments: [{ ...good.segments[1], looks_carried: "canary_dentist" }] };
    expect(hygieneSchema.safeParse(bad).success).toBe(false);
  });
});

describe("the going-live card", () => {
  it("says the unseen items are worn while a version waits, and its buttons stay", () => {
    const { detail, now } = FIXTURES.approved;
    const worn = promotionBody({ worn: "Unseen items worn: ask for a fresh set" });
    renderWithData(<LoopBody detail={{ ...detail, promotion: worn }} privacy="semi" now={now} />);
    const line = must(document.querySelector("[data-golive-worn]"), "the worn line");
    expect(line.textContent).toBe("Unseen items worn: ask for a fresh set");
    const panel = must(document.querySelector<HTMLElement>("[data-golive]"), "the panel");
    expect(within(panel).getAllByRole("button").length).toBeGreaterThan(0); // never a block
  });

  it("says nothing when not worn, and an older collector's promotion without the field parses to null", () => {
    const { detail, now } = FIXTURES.approved;
    renderWithData(<LoopBody detail={{ ...detail, promotion: promotionBody() }} privacy="semi" now={now} />);
    expect(document.querySelector("[data-golive-worn]")).toBeNull();
    const older: Record<string, unknown> = { ...promotionBody() };
    delete older["worn"];
    expect(loopDetailSchema.parse({ ...fixture("approved"), promotion: older }).promotion?.worn).toBeNull();
  });
});
