import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import type { PrivacyLevel } from "@/widgets/privacy";
import raw from "./__fixtures__/lineage.json";
import { lineageSchema, type ABView, type Hygiene, type LoopDetail, type Promotion } from "./api";
import { LoopBody } from "./LoopPage";
import { BANNED_WORDS, findIn } from "./scan";
import { TRUST_WORDS } from "./trust";
import { abBody, FIXTURES, loopsHandlers, must, promotionBody, realisticFixture, REPO_CAL } from "./testing";

/*
 * 5.2 UV: the trust section on the loop page. Tidy cases first (each part present only with its field; the fold that
 * asks opens by itself and is never closed under the user's hands), then the realistic loop: the demo's two-run
 * calendar loop with the demo's lineage after a go-live (version 2 live, version 1 put-back-able), a shadow test still
 * running, twelve declared slices with two weak in the newest scored version, two finished A/B answers, the looks past
 * the warning point and versions that cost differently per run (one with no check score). Shape only.
 */

function parts(): string[] {
  return [...document.querySelectorAll<HTMLElement>("[data-trust-part]")].map(
    (p) => p.dataset["trustPart"] ?? "",
  );
}

function part(id: string): HTMLElement {
  return must(document.querySelector<HTMLElement>(`[data-trust-part="${id}"]`), `the ${id} part`);
}

function fold(id: string): HTMLDetailsElement {
  return must(part(id).querySelector<HTMLDetailsElement>(":scope > details"), `the ${id} fold`);
}

function line(id: string): string {
  return part(id).querySelector("[data-trust-line]")?.textContent ?? "";
}

describe("the trust section: tidy", () => {
  it("each part is there only with its served field, in a fixed order; with none, no section", () => {
    const { detail, now } = FIXTURES.approved;
    const bare: LoopDetail = {
      ...detail,
      promotion: null,
      ab: null,
      hygiene: null,
      tradeoff: null,
      slices: null,
      slices_ignored: 0,
    };
    const { unmount } = renderWithData(<LoopBody detail={bare} privacy="off" now={now} />);
    expect(document.querySelector("[data-trust]")).toBeNull();
    unmount();
    renderWithData(
      <LoopBody detail={{ ...bare, promotion: promotionBody(), ab: abBody() }} privacy="off" now={now} />,
    );
    expect(screen.getByRole("heading", { name: TRUST_WORDS.heading })).toBeInTheDocument();
    expect(parts()).toEqual(["golive", "ab"]);
  });

  it("an A/B view without the going-live view has no repo to run on: no A/B part (as before)", () => {
    const { detail, now } = FIXTURES.approved;
    renderWithData(
      <LoopBody detail={{ ...detail, promotion: null, ab: abBody() }} privacy="off" now={now} />,
    );
    expect(parts()).not.toContain("ab");
  });

  it("each fold's summary names the part and says its line; a part asking the user opens by itself, the rest stay folded", () => {
    const { detail, now } = FIXTURES.approved;
    renderWithData(
      <LoopBody detail={{ ...detail, promotion: promotionBody(), ab: abBody() }} privacy="off" now={now} />,
    );
    const summary = must(fold("golive").querySelector("summary"));
    expect(summary).toHaveTextContent(`${TRUST_WORDS.names.golive}Version 7 is approved and can go live.`);
    expect(fold("golive").open).toBe(true);
    expect(fold("ab").open).toBe(false);
    expect(fold("tradeoff").open).toBe(false);
    // the panels inside are named by their fold, with no second heading
    expect(screen.getByRole("region", { name: TRUST_WORDS.names.golive })).toBe(
      part("golive").querySelector("[data-golive]"),
    );
    expect(screen.getByRole("region", { name: TRUST_WORDS.names.ab })).toBe(
      part("ab").querySelector("[data-ab]"),
    );
  });

  it("a question going away never closes the fold; a new question opens a closed one", async () => {
    const { detail, now } = FIXTURES.approved;
    let set: (p: Promotion) => void = () => undefined;
    function Polled() {
      const [promotion, setPromotion] = useState(promotionBody());
      set = setPromotion;
      return <LoopBody detail={{ ...detail, promotion }} privacy="off" now={now} />;
    }
    renderWithData(<Polled />);
    expect(fold("golive").open).toBe(true);
    act(() => {
      set(promotionBody({ candidates: [] })); // went live elsewhere: nothing waiting
    });
    expect(fold("golive").open).toBe(true);
    await userEvent.click(must(fold("golive").querySelector("summary")));
    expect(fold("golive").open).toBe(false);
    act(() => {
      set(promotionBody({ blocked: "shadow_running" })); // a leftover shadow to end: a question again
    });
    await waitFor(() => {
      expect(fold("golive").open).toBe(true);
    });
  });

  it("the user opens and closes a fold by its summary", async () => {
    const { detail, now } = FIXTURES.approved;
    renderWithData(<LoopBody detail={detail} privacy="off" now={now} />);
    const summary = must(fold("tradeoff").querySelector("summary"));
    await userEvent.click(summary);
    expect(fold("tradeoff").open).toBe(true);
    await userEvent.click(summary);
    expect(fold("tradeoff").open).toBe(false);
  });
});

/* --- the realistic loop ------------------------------------------------------------------------------------------- */

const LINEAGE = lineageSchema.parse(raw.lineage);
const byNumberInRun = (n: number) =>
  must(
    LINEAGE.entries.find((e) =>
      e.appearances.some((a) => a.run_id === FIXTURES.approved.detail.run_id && a.number === n),
    ),
  );
const V1 = byNumberInRun(1);
const V2 = byNumberInRun(2);
const NAMES = [
  "mondays",
  "tuesdays",
  "wednesdays",
  "thursdays",
  "fridays",
  "weekends",
  "early_starts",
  "late_ends",
  "long_meetings",
  "short_meetings",
  "recurring",
  "one_offs",
];

function weakRows(mean: number, weak: number[]) {
  return NAMES.map((_, i) => {
    const slice = i + 1;
    const gap = weak.includes(slice) ? 0.09 + 0.01 * slice : -0.02 + 0.004 * ((slice * 7) % 11);
    return { slice, score: Math.round((mean - gap) * 1000) / 1000, gap };
  }).sort((a, b) => b.gap - a.gap || a.slice - b.slice);
}

function realistic(): LoopDetail {
  const base = realisticFixture();
  const promotion = promotionBody({
    repo: REPO_CAL,
    active: { id: V2.id, number: 2, commit: V2.id.split(":")[0] ?? "" },
    blocked: "shadow_running",
    // the next run's approved version in its shadow test against the live version 2 (not on this run's chart)
    shadow: {
      target: V1.id,
      number: 5,
      batch: 2,
      items: 40,
      needed: 12,
      margin: 0.03,
      cost_cap_usd: 0.6,
      spent_usd: 0.14,
      step: "active",
    },
    candidates: [],
    reverts: [{ id: V1.id, number: 1, commit: V1.id.split(":")[0] ?? "" }],
  });
  const results = must(abBody().results[0]);
  const ab: ABView = abBody({
    results: [
      {
        ...results,
        ab_id: "a1b2c3d4e5f60718",
        a_number: 2,
        b_number: 4,
        words: "Version 4 is within the noise of version 2 (+0.010; the bar was 0.040)",
      },
      {
        ...results,
        ab_id: "0f1e2d3c4b5a6978",
        a_number: 1,
        b_number: 2,
        split: "holdout",
        items: 12,
        verdict: "better",
        words: "Version 2 is better than version 1 (+0.060; the bar was 0.040)",
      },
    ],
  });
  const hygiene: Hygiene = {
    state: "warn",
    looks: 7,
    unseen: 12,
    warn_at: 6,
    fresh_at: 12,
    overridden: false,
    line: "7 looks at 12 unseen days: results are starting to fit these days",
    readable: true,
    segment: null,
    segments: [],
  };
  return {
    ...base,
    promotion,
    ab,
    hygiene,
    slices: { names: NAMES, count: 12, margin: 0.05, min_items: 5 },
    slices_ignored: 2,
    weakness: [
      { version: 1, weak: 0, of: 12, scored: 12, mean: 0.6, rows: weakRows(0.6, []) },
      { version: 2, weak: 1, of: 12, scored: 12, mean: 0.65, rows: weakRows(0.65, [7]) },
      { version: 4, weak: 2, of: 12, scored: 12, mean: 0.7, rows: weakRows(0.7, [7, 9]) },
    ],
    tradeoff: {
      points: [
        { version: 1, status: "start", cost_per_run: 0.08, check: 0.6 },
        { version: 2, status: "approved", cost_per_run: 0.086, check: 0.65 },
        { version: 3, status: "turned_down", cost_per_run: 0.112, check: null },
        { version: 4, status: "turned_down", cost_per_run: 0.124, check: 0.7 },
      ],
      share: 0.2,
      sigmas: 3,
    },
  };
}

function renderRealistic(privacy: PrivacyLevel = "off", over: Partial<LoopDetail> = {}) {
  server.use(...loopsHandlers({ lineage: LINEAGE }));
  const d = { ...realistic(), ...over };
  return renderWithData(<LoopBody detail={d} privacy={privacy} now={FIXTURES.approved.now} />);
}

describe("the trust section: the realistic loop", () => {
  it("every part, in order, each with its one line", () => {
    renderRealistic();
    expect(parts()).toEqual(["golive", "looks", "slices", "ab", "tradeoff"]);
    expect(line("golive")).toBe("Shadow test of version 5 running.");
    expect(line("looks")).toBe("7 looks at 12 unseen days: results are starting to fit these days");
    expect(line("slices")).toBe(
      "2 of 12 watched spots weak in version 4, the newest version scored on the check days.",
    );
    expect(line("ab")).toBe(
      "Last answer: Version 4 is within the noise of version 2 (+0.010; the bar was 0.040) (1 earlier answer in the details).",
    );
    expect(line("tradeoff")).toBe("4 versions, $0.080 to $0.124 a run.");
  });

  it("nothing asks the user, so every fold starts closed; the glance says the shadow test on 'Doing now'", () => {
    renderRealistic();
    for (const id of parts()) expect(fold(id).open).toBe(false);
    expect(document.querySelector('[data-story="now"]')?.textContent).toMatch(/ · shadow test running$/);
    expect(document.querySelector('[data-story="needs"]')?.textContent).toBe("Nothing");
  });

  it("going live: the shadow test with its End early, the put-back offered but blocked while it runs", () => {
    renderRealistic();
    const panel = within(part("golive"));
    expect(panel.getByRole("button", { name: "End the shadow test early", hidden: true })).toBeEnabled();
    expect(panel.getByRole("button", { name: "Put back version 1", hidden: true })).toBeDisabled();
    expect(part("golive")).toHaveTextContent("Live now: version 2");
  });

  it("weak spots: the two weak slices by name with their scores at privacy off; by place at semi", () => {
    const { unmount } = renderRealistic();
    const weak = within(part("slices")).getByRole("list", { name: "Weak spots of version 4", hidden: true });
    expect(
      within(weak)
        .getAllByRole("listitem", { hidden: true })
        .map((li) => li.textContent),
    ).toEqual(["long_meetings: 0.520", "early_starts: 0.540"]);
    expect(part("slices")).toHaveTextContent(
      "worse than the version's own average (0.700) by more than 0.050",
    );
    expect(part("slices")).toHaveTextContent("2 undeclared spots ignored");
    unmount();
    renderRealistic("semi", { slices: { names: null, count: 12, margin: 0.05, min_items: 5 } });
    expect(part("slices").textContent).not.toMatch(new RegExp(`\\b(${NAMES.join("|")})\\b`));
    expect(part("slices")).toHaveTextContent("spot 9 of 12: 0.520");
  });

  it("A/B: both answers in the details, newest first", () => {
    renderRealistic();
    const answers = within(part("ab")).getByRole("list", { name: "A/B answers", hidden: true });
    expect(
      within(answers)
        .getAllByRole("listitem", { hidden: true })
        .map((li) => li.dataset["abResult"]),
    ).toEqual(["within_noise", "better"]);
  });

  it("cost against score: a mark per scored version, the live version 2 ringed once the record is read, the table kept", async () => {
    renderRealistic();
    const chart = must(part("tradeoff").querySelector("[data-tradeoff-chart]"));
    const marks = () => [...chart.querySelectorAll<SVGGElement>('[data-mark="tradeoff"]')];
    expect(marks().map((m) => m.dataset["versions"])).toEqual(["1", "2", "4"]);
    expect(marks().map((m) => m.dataset["passed"])).toEqual(["yes", "yes", "no"]);
    await waitFor(() => {
      expect(
        marks()
          .filter((m) => m.dataset["live"] === "yes")
          .map((m) => m.dataset["versions"]),
      ).toEqual(["2"]);
    });
    expect(chart.querySelector("[data-live-caption]")).toHaveTextContent(
      "The ringed mark is the live version (version 2).",
    );
    expect(chart.querySelector("svg")).toHaveAccessibleName(
      /v2: \$0\.086 a run, 0\.650 on check days \(live\)/,
    );
    const table = must(part("tradeoff").querySelector('[data-fold="tradeoff"]'));
    expect([...table.querySelectorAll("[data-tradeoff]")].map((r) => r.textContent)).toEqual([
      "1$0.0800.600",
      "2$0.0860.650",
      "3$0.112—",
      "4$0.1240.700",
    ]);
  });

  it("the live version from another run is said so, never ringed on this chart", async () => {
    const other = lineageSchema.parse({
      ...raw.lineage,
      entries: raw.lineage.entries.map((e) =>
        e.id === LINEAGE.active
          ? {
              ...e,
              appearances: e.appearances.map((a) => ({
                ...a,
                run_id: "0d1e2f30-4a5b-4c6d-8e7f-0000000000ff",
              })),
            }
          : e,
      ),
    });
    server.use(...loopsHandlers({ lineage: other }));
    renderWithData(<LoopBody detail={realistic()} privacy="off" now={FIXTURES.approved.now} />);
    const chart = must(part("tradeoff").querySelector("[data-tradeoff-chart]"));
    await waitFor(() => {
      expect(chart.querySelector("[data-live-caption]")).toHaveTextContent("comes from another run");
    });
    expect(chart.querySelector('[data-live="yes"]')).toBeNull();
  });

  it("no split code names anywhere in the section, folded or open", () => {
    renderRealistic();
    expect(findIn(must(document.querySelector("[data-trust]")), BANNED_WORDS)).toEqual([]);
  });
});
