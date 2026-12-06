import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { sha256Hex } from "@/api/agentsSigner";
import {
  PresenceError,
  presenceMessage,
  setPresenceSigner,
  type PresenceSigner,
} from "@/security/presenceSigner";
import { DataProvider } from "@/api/DataProvider";
import { renderWithData } from "@/test/render";
import { noBandText } from "./LoopChart";
import { server } from "@/test/server";
import type { PrivacyLevel } from "@/widgets/privacy";
import type { LoopDetail, LoopPatch } from "./api";
import { LOOP_STALE_TEXT, LoopBody, LoopPage, MIRROR_TEXT } from "./LoopPage";
import { PATCH_WORDS } from "./PromotionCard";
import { BANNED_WORDS, findIn, findOutsideFolds, RAW_ID } from "./scan";
import { FIXTURES, fixture, loopsHandlers, must, preparedCardBody, type FixtureKey } from "./testing";
import { storyLines } from "./words";

/* Plan §8.1 and §8.2: the loop page and the promotion card, at every fixture stage the real runner made. */

function signerWith(sign: PresenceSigner["sign"]): PresenceSigner {
  return {
    demo: true,
    status: () =>
      Promise.resolve({ supported: true, enrolled_here: true, collector_fingerprint: null, matches: true }),
    enroll: () => Promise.reject(new PresenceError("failed")),
    sign,
  };
}

afterEach(() => {
  setPresenceSigner(null);
});

function renderBody(key: FixtureKey, patch: Partial<LoopDetail> = {}) {
  const { detail, now } = FIXTURES[key];
  return renderWithData(<LoopBody detail={{ ...detail, ...patch }} privacy="off" now={now} />);
}

function storyLine(name: string): string {
  const term = screen.getByText(name, { selector: "dt" });
  return term.nextElementSibling?.textContent ?? "";
}

/** D9 P-5: the story card's gain as shown: its short line (null: none) and its explanation, folded (closed) under it. */
function gainShown(): { short: string | null; text: string; folded: boolean | null } {
  const dd = screen.getByText("Smallest visible gain", { selector: "dt" }).nextElementSibling;
  const fold = dd?.querySelector("details") ?? null;
  return {
    short: dd?.querySelector("[data-gain-short]")?.textContent ?? null,
    text: dd?.querySelector("[data-gain-text]")?.textContent ?? dd?.textContent ?? "",
    folded: fold === null ? null : !fold.open,
  };
}

const KEYS = Object.keys(FIXTURES) as FixtureKey[];

describe("every fixture stage", () => {
  it.each(KEYS)(
    "%s: the story card has its lines (RG: the fifth is the smallest gain), and nothing says train, dev or holdout",
    (key) => {
      renderBody(key);
      const story = screen.getByLabelText("The loop's story");
      expect(
        within(story)
          .getAllByRole("term")
          .map((t) => t.textContent),
      ).toEqual([
        "Improving",
        storyLines(fixture(key)).bestTitle,
        "Doing now",
        "Needs you",
        "Smallest visible gain",
      ]);
      expect(storyLine("Improving")).toBe(fixture(key).loop.goal);
      expect(screen.queryByText("Best so far")).toBeNull(); // C9 U-4: one meaning per name
      expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
    },
  );

  it.each(KEYS)("%s: raw ids, hashes and gate codes appear only inside a details fold", (key) => {
    renderBody(key);
    expect(findOutsideFolds(document.body, RAW_ID)).toEqual([]);
    // and the folds do hold them (the feed's commits and step keys, the card's ids)
    if (key !== "setting-up") expect(findIn(document.body, RAW_ID).length).toBeGreaterThan(0);
  });

  it.each(KEYS)(
    "%s: the feed keeps every line, newest first, each with a details fold (LX2: tries folded; LX3: setup folded)",
    (key) => {
      renderBody(key);
      const feed = screen.getByRole("list", { name: "Activity, newest first" });
      // 5.2 LX2: a try is one line that holds its own lines; every runner line is still there exactly once (a decision
      // made while a later try ran sits on its own, between the tries), and inside each try in the feed's order
      const textOf = (li: Element) => li.querySelector(":scope > div > span")?.textContent ?? "";
      const lines = [...feed.querySelectorAll("li:not([data-try]):not([data-setup])")].map(textOf);
      const texts = fixture(key).feed.map((l) => l.text);
      expect([...lines].sort()).toEqual([...texts].sort());
      // LX3: one setup line per run (each fixture is one run), the start line inside it, oldest of its lines
      const setups = feed.querySelectorAll(":scope > li[data-setup]");
      expect(setups).toHaveLength(1);
      const setupLines = [...must(setups[0]).querySelectorAll("li")].map(textOf);
      expect(setupLines.at(-1)).toMatch(/^Started: improving version/);
      for (const tryItem of feed.querySelectorAll("li[data-try], li[data-setup]")) {
        const own = [...tryItem.querySelectorAll("li")].map(textOf);
        // the try's lines appear in the feed in this order (a subsequence: the same words may repeat across tries)
        let at = 0;
        const inOrder = own.every((t) => {
          const i = texts.indexOf(t, at);
          at = i + 1;
          return i >= 0;
        });
        expect(inOrder, own.join(" | ")).toBe(true);
      }
      const top = [...feed.children];
      // the newest line is the first entry's own line, or the newest line inside the first try (review 6: not just
      // somewhere in its folded text)
      const first = must(top[0]);
      const folded = first.hasAttribute("data-try") || first.hasAttribute("data-setup");
      const newest = folded ? first.querySelector(":scope li") : first;
      expect(textOf(must(newest))).toBe(must(fixture(key).feed[0]).text);
      expect(top.at(-1)).toHaveAttribute("data-setup");
      expect(top.at(-1)).toHaveTextContent(/^Run setup: version \d+/);
      expect(top.length).toBeLessThanOrEqual(fixture(key).feed.length);
    },
  );
});

describe("readable gains (RG)", () => {
  const PRIVACY = ["off", "semi", "full"] as const;

  it.each(PRIVACY)(
    "privacy %s: the story card states the gate's own bar with the item counts, and R with its cost",
    (privacy) => {
      const { detail, now } = FIXTURES["repeats"];
      renderWithData(<LoopBody detail={detail} privacy={privacy} now={now} />);
      expect(gainShown()).toEqual({
        short: "about 0.021",
        text: "With 20 check days and 12 unseen days and today's spread, changes smaller than about 0.021 can't be told from noise. The bar is smaller than with one run because each day is averaged over 3 runs.",
        folded: true,
      });
      expect(document.querySelector("[data-repeats]")).toHaveTextContent(
        "3 runs per version on the unseen days: scoring them has cost $0.43 so far, about $0.29 more than one run each would have.",
      );
      expect(document.querySelector("[data-headroom]")).toBeNull(); // 60% sits inside 30% to 70%
      expect(findIn(document.body, BANNED_WORDS)).toEqual([]);
    },
  );

  it("a rejection by the day-by-day check reads in the feed like any rules rejection", () => {
    renderBody("repeats");
    const line = screen.getByText(
      "Version 6 rejected by the rules: only 4 days changed between versions; at least 5 must change to tell it from luck",
    );
    expect(line).toHaveAttribute("data-kind", "turn-down");
  });

  it("one run per version: the bar from the last judgement, no averaging sentence", () => {
    renderBody("pending");
    expect(gainShown()).toEqual({
      short: "about 0.037",
      text: "With 20 check days and 12 unseen days and today's spread, changes smaller than about 0.037 can't be told from noise.",
      folded: true,
    });
    expect(document.querySelector("[data-repeats]")).toHaveTextContent(
      "1 run per version on the unseen days.",
    );
  });

  it("before any judgement: a rough estimate from the K re-runs, said as one (5.2 D4)", () => {
    renderBody("crash-streak");
    // D9 P-3: "rough" once on the short line; the explanation names the re-runs without saying "rough" again
    expect(gainShown()).toEqual({
      short: "about 0.037 (rough)",
      text: "With 20 check days and 12 unseen days and today's spread, changes smaller than about 0.037 can't be told from noise (a first estimate from 3 re-runs: the full bar comes once a try is judged on the unseen days, and is usually wider).",
      folded: true,
    });
  });

  it("setting up: not known yet, until the baseline's re-runs exist", () => {
    renderBody("setting-up");
    expect(gainShown()).toEqual({
      short: null,
      text: "Not known yet: it needs the baseline's 3 re-runs on check days (at least the fixed margin, 0.020).",
      folded: null,
    });
  });

  it("the headroom warning shows only outside the band, naming the share and what to do", () => {
    const h = must(fixture("repeats").headroom);
    const { unmount } = renderBody("repeats", { headroom: { ...h, share: 1, state: "little_room" } });
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "This loop has little room to show a gain: the baseline already scores 1.000 on the check days. Use harder days or a smaller model.",
    );
    unmount();
    const low = renderBody("repeats", { headroom: { ...h, share: 0.12, state: "too_hard" } });
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "This loop may find it hard to show a gain: the baseline scores only 0.120 on the check days. Use easier days or a larger model.",
    );
    low.unmount();
    const later = renderBody("repeats", {
      headroom: { ...h, share: 0.9, state: "little_room", baseline: false, version: 7 },
    });
    expect(document.querySelector("[data-headroom]")).toHaveTextContent(
      "version 7, where this run starts, already scores 0.900 on the check days.",
    );
    later.unmount();
    renderBody("repeats", { headroom: null });
    expect(document.querySelector("[data-headroom]")).toBeNull();
  });
});

describe("the story card", () => {
  it("a pending card: the best line carries the noise words and the needs line asks", () => {
    renderBody("pending");
    expect(storyLine("Waiting for your OK")).toContain("better, beyond the noise");
    expect(storyLine("Needs you")).toBe("Approve version 3?");
  });

  it("the ref-mirror notice shows only when the API says the ref differs", () => {
    renderBody("approved");
    expect(screen.getByRole("status")).toHaveTextContent(MIRROR_TEXT);
  });

  it("no notice when the mirror matches", () => {
    renderBody("pending");
    expect(screen.queryByText(MIRROR_TEXT)).toBeNull();
  });
});

describe("the chart", () => {
  it("draws the practice and unseen lines, the baseline, the noise band and a cost bar per try", () => {
    const { container } = renderBody("approved");
    const marks = (m: string) => container.querySelectorAll(`[data-mark="${m}"]`);
    expect(marks("practice-line")).toHaveLength(1);
    expect(marks("unseen-line")).toHaveLength(1);
    expect(marks("baseline")).toHaveLength(1);
    expect(marks("noise-band")).toHaveLength(1);
    expect(marks("cost-bar")).toHaveLength(4); // setup and 3 tries
    expect(marks("noise-band")[0]?.textContent).toContain("Noise band around version 2");
    expect(marks("baseline")[0]?.textContent).toBe(
      "Baseline: version 1, 0.620 on unseen days (average per day)",
    );
    expect(screen.getByRole("img", { name: "Try 2: $0.55" })).toBeInTheDocument();
  });

  it("each point is focusable and its tooltip says better, worse or within the noise", async () => {
    renderBody("approved");
    const better = screen.getByRole("img", {
      name: /^Version 2, .*better than the version it was judged against/,
    });
    // C9 U-1: version 4 was within the noise but the rules rejected it: neutral, status first
    const rejected4 = screen.getByRole("img", {
      name: /^Version 4, .*; rejected by the rules: only \+0\.005, within the noise$/,
    });
    expect(better).toHaveAttribute("data-tone", "better");
    expect(rejected4).toHaveAttribute("data-tone", "not_passed");
    const user = userEvent.setup();
    await user.tab();
    while (document.activeElement !== null && document.activeElement.getAttribute("role") !== "img")
      await user.tab();
    expect(screen.getByRole("tooltip")).toHaveTextContent(/^Version 1, .*the starting point$/);
    fireEvent.mouseEnter(better);
    expect(screen.getByRole("tooltip")).toHaveTextContent("+0.060; it needed more than 0.037 to count");
    fireEvent.mouseLeave(better);
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("setting up: no band and no lines yet, and the caption says why", () => {
    const { container } = renderBody("setting-up");
    expect(container.querySelectorAll('[data-mark="noise-band"]')).toHaveLength(0);
    expect(container.querySelectorAll('[data-mark="unseen-line"]')).toHaveLength(0);
    expect(screen.getByText("No noise band yet: the noise is measured during setup.")).toBeInTheDocument();
  });

  it("5.2 D4: after setup but before any unseen judgement, a rough band from the K re-runs, labelled", () => {
    const view = fixture("crash-streak");
    expect(view.gain?.source).toBe("first_estimate"); // the setup measured the noise
    expect(view.chart.noise_band).toBeNull();
    const rough = must(view.chart.rough_band);
    expect(rough.label).toBe("rough, from 3 re-runs");
    expect(view.chart.band).toBe("rough");
    const { container } = renderBody("crash-streak");
    const marks = container.querySelectorAll('[data-mark="noise-band"]');
    expect(marks).toHaveLength(1);
    expect(must(marks[0]).getAttribute("data-band")).toBe("rough");
    // D9 P-3: the full caveat once, on the band note; "(rough)" alone on the key
    expect(container.querySelector('[data-key="rough-band"]')).toHaveTextContent(/^Noise band \(rough\)$/);
    const note = screen.getByText(/^The shaded band is a first, rough noise band from 3 re-runs around/);
    expect(note.textContent.match(/rough/g)).toHaveLength(1);
    expect(screen.queryByText(noBandText(view))).toBeNull();
  });

  it("5.2 D4: without a rough centre (an older collector), the caption still says the band comes with a judgement", () => {
    const view = fixture("crash-streak");
    const { container } = renderBody("crash-streak", {
      chart: { ...view.chart, rough_band: null, band: null },
    });
    expect(container.querySelectorAll('[data-mark="noise-band"]')).toHaveLength(0);
    expect(
      screen.getByText(
        `No noise band: it comes from comparing two versions on ${view.labels.unseen}, and none have been compared. The noise the setup measured sets the smallest visible gain.`,
      ),
    ).toBeInTheDocument();
  });

  it("5.2 D4: once a try is judged on unseen items, the full band replaces the rough one", () => {
    const view = fixture("approved");
    expect(view.chart.band).toBe("full");
    expect(view.chart.rough_band).toBeNull();
    const { container } = renderBody("approved");
    expect(must(container.querySelector('[data-mark="noise-band"]')).getAttribute("data-band")).toBe("full");
    expect(container.querySelector('[data-key="rough-band"]')).toBeNull();
  });

  it("C9: a version scored on unseen items also shows its practice score, as a small ring at that height", () => {
    const view = fixture("approved");
    const { container } = renderBody("approved");
    const rings = [...container.querySelectorAll('[data-mark="practice-ring"]')];
    const both = view.chart.points
      .filter((p) => p.unseen !== null && p.practice !== null)
      .map((p) => p.version);
    expect(rings.map((r) => Number(r.getAttribute("data-version")))).toEqual(both);
    expect(both).toContain(1); // the starting version's practice score is drawn, so later practice dots compare with it
    expect(rings.every((r) => r.getAttribute("aria-hidden") === "true" && !r.hasAttribute("tabindex"))).toBe(
      true,
    );
    // a practice-only version keeps its one focusable practice point; the rings add no focus stops
    const practiceOnly = view.chart.points.filter((p) => p.unseen === null).length;
    expect(container.querySelectorAll('[data-mark="practice-point"]')).toHaveLength(practiceOnly);
    // the ring sits at the practice score's height, apart from the unseen mark of the same version
    const v1 = must(view.chart.points.find((p) => p.version === 1));
    const unseen1 = must(
      [...container.querySelectorAll('[data-mark="unseen-point"]')].find((m) =>
        m.getAttribute("aria-label")?.startsWith("Version 1,"),
      ),
    );
    const ring1 = must(rings.find((r) => r.getAttribute("data-version") === "1"));
    expect(v1.practice).not.toBe(v1.unseen_mean ?? v1.unseen); // the fixture keeps the two apart, so the check below bites
    expect(ring1.getAttribute("cy")).not.toBe(unseen1.getAttribute("data-cy"));
    // a higher practice score sits higher (a smaller cy) than a lower one: the ring follows the practice value
    const byPractice = rings
      .map((r) => ({
        cy: Number(r.getAttribute("cy")),
        v:
          must(view.chart.points.find((p) => String(p.version) === r.getAttribute("data-version")))
            .practice ?? 0,
      }))
      .sort((a, b) => a.v - b.v);
    byPractice.slice(1).forEach((hi, i) => {
      const lo = must(byPractice[i]);
      if (hi.v > lo.v) expect(hi.cy).toBeLessThan(lo.cy);
    });
    expect(
      within(screen.getByRole("list", { name: "Chart key" })).getByText(
        `Ring: that version's score on ${view.labels.practice}`,
      ),
    ).toBeInTheDocument();
  });

  it("C9: a judged loop whose active version has no band says so, not that setup is still to come", () => {
    const view = fixture("approved");
    expect(noBandText({ ...view, gain: { ...must(view.gain), source: "judged" } })).toBe(
      "No noise band for the active version.",
    );
  });

  it("a pooled main score: the band, the baseline and the points are drawn on the bar's scale (review H1)", async () => {
    // the main score differs from the average item score (e.g. a pooled match rate): the fixtures can't show this,
    // since the generator's main score is the item mean, so shift the main scores by 0.1
    const view = fixture("approved");
    const shift = (v: number | null) => (v === null ? null : v + 0.1);
    const points = view.chart.points.map((p) => ({ ...p, unseen: shift(p.unseen) }));
    const baseline = { ...view.chart.baseline, unseen: shift(view.chart.baseline.unseen) };
    const { container } = renderBody("approved", { chart: { ...view.chart, points, baseline } });
    const band = must(container.querySelector('[data-mark="noise-band"]'));
    const bandMiddle = Number(band.getAttribute("y")) + Number(band.getAttribute("height")) / 2;
    const active = screen.getByRole("img", { name: /^Version 2, / });
    expect(Number(active.getAttribute("data-cy"))).toBeCloseTo(bandMiddle, 6); // the band sits on the active point
    expect(active).toHaveAccessibleName(/0\.780 on unseen days, average per day 0\.680/);
    const base = must(container.querySelector('[data-mark="baseline"]'));
    expect(base.textContent).toBe("Baseline: version 1, 0.620 on unseen days (average per day)");
    await userEvent.setup().click(screen.getByText("The scores as a table"));
    const head = within(screen.getByRole("table", { name: "Scores per version" })).getAllByRole(
      "columnheader",
    );
    expect(head.map((h) => h.textContent)).toContain("Average per day on unseen days (drawn)");
  });

  it("lines join only the versions the chosen one was built from; side-by-side tries are loose points (review M1)", () => {
    const view = fixture("pending");
    const chosen = must(view.story.pending).version;
    const { container } = renderBody("pending");
    const onChain = [...container.querySelectorAll('[data-chain="yes"]')].map((e) =>
      e.getAttribute("aria-label"),
    );
    const off = [...container.querySelectorAll('[data-chain="no"]')].map((e) => e.getAttribute("aria-label"));
    expect(onChain.some((l) => l?.startsWith(`Version ${String(chosen)},`))).toBe(true);
    expect(onChain.some((l) => l?.startsWith(`Version ${String(view.chart.baseline.version)},`))).toBe(true);
    expect(off.length).toBeGreaterThan(0); // the other versions of the same try
    for (const p of view.chart.points.filter((q) => q.parent !== null && q.version !== chosen))
      if (p.parent === view.chart.points.find((q) => q.version === chosen)?.parent)
        expect(off.some((l) => l?.startsWith(`Version ${String(p.version)},`))).toBe(true);
  });

  it("Escape hides a tooltip; the verdict is a shape too, with a key", async () => {
    const { container } = renderBody("approved");
    const better = screen.getByRole("img", { name: /^Version 2, .*better than/ });
    expect(better.tagName.toLowerCase()).toBe("path"); // a triangle, not only a green dot
    expect(screen.getByRole("list", { name: "Chart key" })).toHaveTextContent("Better, beyond the noise");
    expect(screen.getByRole("list", { name: "Chart key" })).not.toHaveTextContent("Within the noise");
    expect(screen.getByRole("list", { name: "Chart key" })).toHaveTextContent("Did not pass");
    fireEvent.focus(better);
    expect(screen.getByRole("tooltip")).toBeInTheDocument();
    fireEvent.keyDown(better, { key: "Escape" });
    expect(screen.queryByRole("tooltip")).toBeNull();
    await Promise.resolve();
    expect(container.querySelector("[aria-describedby]")?.getAttribute("role")).not.toBe("img");
  });

  it("the cost bars are labelled per try, not lined up with versions (review M2)", () => {
    renderBody("approved");
    expect(screen.getByText(/tries, not versions/)).toBeInTheDocument();
  });

  it("a single point gets its tick under it (review L-a)", () => {
    const view = fixture("approved");
    const one = must(view.chart.points[0]);
    const { container } = renderBody("approved", {
      chart: { ...view.chart, points: [one], noise_band: null, cost_per_iteration: [] },
    });
    const mark = must(container.querySelector('[data-mark="unseen-point"]'));
    const tick = must(container.querySelector(".loop-x-tick line"));
    expect(Number(tick.getAttribute("x1"))).toBeCloseTo(Number(mark.getAttribute("cx")), 6);
    expect(must(container.querySelector(".loop-x-tick")).textContent).toBe(`v${String(one.version)}`);
  });

  it("a zoomed axis says where it starts; ticks are labelled to two decimals (review M-c)", () => {
    const { container } = renderBody("approved");
    const note = must(container.querySelector("[data-axis-note]"));
    expect(note.textContent).toMatch(/^The score axis starts at 0\.[0-9]{2}, not at 0: it is zoomed/);
    const ticks = [...container.querySelectorAll(".visx-axis-left text")].map((t) => t.textContent);
    expect(ticks.length).toBeGreaterThan(2);
    expect(ticks.every((t) => /^[01]\.[0-9]{2}$/.test(t))).toBe(true);
  });

  it("a band past 1 is clipped to the top of a 0..1 score (review L-b)", () => {
    const view = fixture("approved");
    const points = view.chart.points.map((p) =>
      p.unseen_mean === null ? p : { ...p, unseen_mean: 0.98, unseen: 0.98 },
    );
    const { container } = renderBody("approved", {
      chart: { ...view.chart, points, noise_band: { center: 0.98, half_width: 0.05 } },
    });
    const band = must(container.querySelector('[data-mark="noise-band"]'));
    expect(Number(band.getAttribute("y"))).toBeGreaterThanOrEqual(0); // never above the plot
    const ticks = [...container.querySelectorAll(".visx-axis-left text")].map((t) => Number(t.textContent));
    expect(Math.max(...ticks)).toBeLessThanOrEqual(1);
  });

  it("the same facts are in a table", async () => {
    renderBody("approved");
    await userEvent.setup().click(screen.getByText("The scores as a table"));
    const rows = within(screen.getByRole("table", { name: "Scores per version" })).getAllByRole("row");
    expect(rows.map((r) => r.textContent)).toEqual([
      "VersionOn practice daysOn unseen daysAgainst the version it was judged with",
      "10.6000.620the starting version",
      "20.6400.680better (+0.060; it needed more than 0.037 to count)",
      "30.640—rejected by the rules: not better on the check days",
      "40.6600.685rejected by the rules: only +0.005, within the noise",
    ]);
  });

  it("C9 U-1: a version the rules rejected is never drawn or said as better, even when its numbers were", async () => {
    const view = fixture("repeats");
    const v6 = must(view.chart.points.find((p) => p.version === 6));
    expect([v6.status, v6.label]).toEqual(["turned_down", "better"]);
    const { container } = renderBody("repeats");
    const mark = must(container.querySelector('[data-mark="unseen-point"][aria-label^="Version 6,"]'));
    expect(mark).toHaveAttribute("data-tone", "not_passed");
    expect(mark).not.toHaveAttribute("data-label");
    expect(mark.tagName.toLowerCase()).toBe("path");
    expect(mark.getAttribute("d")).toMatch(/H.*V.*H/); // the square, not a triangle
    expect(mark.getAttribute("aria-label")).toMatch(
      /days; rejected by the rules: too few days changed between versions to tell it from luck, though \+0\.\d{3} looked better$/,
    );
    expect(mark.getAttribute("aria-label")).not.toContain("better than the version");
    const v7 = must(container.querySelector('[data-mark="unseen-point"][aria-label^="Version 7,"]'));
    expect(v7).toHaveAttribute("data-tone", "better");
    const key = screen.getByRole("list", { name: "Chart key" });
    expect(key).toHaveTextContent("Did not pass (rejected by the rules, crashed or turned down by you)");
    await userEvent.setup().click(screen.getByText("The scores as a table"));
    expect(must(container.querySelector('[data-judged="6"]')).textContent).toMatch(
      /^rejected by the rules: too few days changed between versions to tell it from luck, though \+0\.\d{3} looked better$/,
    );
  });
});

describe("the activity feed", () => {
  it("crashes and turn-downs are marked apart, and a fold opens with the ids labelled", async () => {
    renderBody("mid-loop");
    const crash = screen.getByText("Version 5 crashed: the grader stopped with an error");
    const turnDown = screen.getByText(
      "Version 4 rejected by the rules: too long: over the size budget (1,612 of 1,500 lines)",
    );
    expect(crash).toHaveAttribute("data-kind", "crash");
    expect(turnDown).toHaveAttribute("data-kind", "turn-down");
    const line = must(turnDown.closest("li"));
    await userEvent.setup().click(within(line).getByText("Details"));
    const fold = within(line).getByRole("group");
    expect(fold).toHaveTextContent("rule");
    expect(fold).toHaveTextContent("budget");
    expect(fold).toHaveTextContent("reason code");
    expect(fold).toHaveTextContent("too_long");
    expect(fold).toHaveTextContent("0000000000000000000000000000000000000001");
  });

  it("each line says how long ago it happened, from the injected clock", () => {
    renderBody("crash-streak");
    const first = must(
      within(screen.getByRole("list", { name: "Activity, newest first" })).getAllByRole("listitem")[0],
    );
    expect(first).toHaveTextContent("Stopped: 3 crashes in a row");
    expect(first).toHaveTextContent("just now");
  });

  it("an empty feed says so", () => {
    renderBody("setting-up", { feed: [] });
    expect(screen.getByText("Nothing has happened yet.")).toBeInTheDocument();
  });
});

describe("best of N and superseded cards", () => {
  it("best of 3 is told in words", () => {
    renderBody("pending");
    expect(screen.getByRole("region", { name: "Best of N" })).toHaveTextContent(
      "Try 1: tried 3 versions at once; picked version 3, the best on check days; the 3 attempts cost $1.70",
    );
  });

  it("a superseded card says which version replaced it, and offers no buttons", () => {
    renderBody("superseded");
    const earlier = screen.getByRole("region", { name: "Earlier cards" });
    expect(
      within(earlier).getByRole("heading", { name: "Version 4: superseded by version 5" }),
    ).toBeInTheDocument();
    expect(within(earlier).queryByRole("button", { name: "Approve" })).toBeNull();
  });
});

describe("the promotion card", () => {
  /** The loop page with its card swapped for `card`, re-rendered in the same data provider (a poll's new answer). */
  function rerenderWithCard(harness: ReturnType<typeof renderBody>, card: LoopDetail["card"]) {
    const { detail, now } = FIXTURES.pending;
    harness.rerender(
      <DataProvider stream={harness.stream} queryClient={harness.queryClient}>
        <LoopBody detail={{ ...detail, card }} privacy="off" now={now} />
      </DataProvider>,
    );
  }

  it("a card replaced while its dialog is open: the dialog goes and nothing is committed (review M-a)", async () => {
    const bodies: string[] = [];
    server.use(...loopsHandlers({ onPost: (route) => bodies.push(route) }));
    const harness = renderBody("pending");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("dialog", { name: "Approve version 3?" })).toBeInTheDocument();
    const old = must(fixture("pending").card);
    rerenderWithCard(harness, {
      ...old,
      id: old.id.replace(/card[0-9]+$/, "card99"),
      version: 5,
      improvement: 0.09,
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(screen.getByRole("region", { name: /^Version 5 beat version 1/ })).toBeInTheDocument();
    expect(bodies).toEqual(["card/prepare"]);
  });

  it("the open dialog keeps the version it was prepared for, whatever the card says now", async () => {
    const harness = renderBody("pending");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Turn down" }));
    expect(await screen.findByRole("dialog", { name: "Turn down version 3?" })).toBeInTheDocument();
    rerenderWithCard(harness, { ...must(fixture("pending").card), version: 9 }); // same card id, a new number
    expect(screen.getByRole("dialog", { name: "Turn down version 3?" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Turn down with Windows Hello" })).toBeInTheDocument();
  });

  it("one short question (the gain, the cost, Approve), the choices, and the noise numbers in the details fold", async () => {
    renderBody("pending");
    const card = screen.getByRole("region", { name: /^Version 3 beat version 1 on unseen days/ });
    // D9 P-5 (the user, 2026-12-02): the glance is one line; the bar it had to clear is not on it
    const heading = within(card).getByRole("heading");
    expect(heading).toHaveTextContent(
      /^Version 3 beat version 1 on unseen days by \+0\.070 · cost \$1\.70 · Approve\?$/,
    );
    expect(heading).not.toHaveTextContent(/0\.037|noise|needed/);
    const fold = card.querySelector<HTMLDetailsElement>('[data-fold="card-details"]');
    expect(fold?.open).toBe(false);
    expect(fold).toHaveTextContent("+0.070 (it needed more than 0.037 to count)");
    expect(fold).toHaveTextContent("on 12 unseen days");
    const decision = within(card).getByRole("group", { name: "Your decision on version 3" });
    expect(
      within(decision)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Approve", "Turn down"]);
    await userEvent.setup().click(within(card).getByText("Details"));
    expect(card).toHaveTextContent("Diff stats are not available yet.");
    expect(card).toHaveTextContent("The unseen days have been looked at 2 times with this grader");
    expect(card).toHaveTextContent("Better by 0.070, more than the noise (0.037)");
    expect(card).toHaveTextContent("noise_floor: passed");
  });

  it("shows the diff stats when the API serves them", async () => {
    const view = fixture("pending");
    renderBody("pending", { card: { ...must(view.card), diff: { files: 2, added: 14, removed: 3 } } });
    await userEvent.setup().click(must(screen.getAllByText("Details")[0]));
    expect(screen.getByText("2 files, 14 lines added, 3 removed")).toBeInTheDocument();
  });

  it("Approve goes through Windows Hello: the signature covers the prepared summary, then the commit", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => bodies.push([route, body]) }));
    const signed: [string, Uint8Array][] = [];
    setPresenceSigner(
      signerWith((purpose, message) => {
        signed.push([purpose, message]);
        return Promise.resolve("c2ln");
      }),
    );
    renderBody("pending");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve version 3?" });
    expect(within(dialog).getByRole("region", { name: "Decision summary" })).toHaveTextContent(
      "make version 3 the active version",
    );
    await user.click(within(dialog).getByRole("button", { name: "Approve with Windows Hello" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(screen.getByRole("status")).toHaveTextContent("You approved version 3.");
    const prepared = preparedCardBody();
    expect(bodies).toEqual([
      [
        "card/prepare",
        {
          run_id: fixture("pending").run_id,
          card_id: must(fixture("pending").card).id,
          decision: "approve",
          privacy: "off",
        },
      ],
      ["card/commit", { prepare_id: prepared.prepare_id, nonce: prepared.nonce, signature: "c2ln" }],
    ]);
    expect(must(signed[0])[0]).toBe("mc-card-v1"); // (5.2 FX2, D9 S-L1: never the launch purpose)
    expect(must(signed[0])[1]).toEqual(
      presenceMessage(prepared.prepare_id, prepared.nonce, await sha256Hex(prepared.summary)),
    );
  });

  it("Turn down goes through Hello too; a Hello no changes nothing and says so", async () => {
    const bodies: string[] = [];
    server.use(...loopsHandlers({ onPost: (route) => bodies.push(route) }));
    setPresenceSigner(signerWith(() => Promise.reject(new PresenceError("cancelled"))));
    renderBody("pending");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Turn down" }));
    const dialog = await screen.findByRole("dialog", { name: "Turn down version 3?" });
    await user.click(within(dialog).getByRole("button", { name: "Turn down with Windows Hello" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Windows Hello did not approve turning down version 3. Nothing was changed.",
    );
    expect(bodies).toEqual(["card/prepare"]);
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("a refused prepare is said in one line and opens no dialog", async () => {
    server.use(
      ...loopsHandlers({
        fail: {
          "card/prepare": { status: 409, message: "the card is no longer pending", error: "card closed" },
        },
      }),
    );
    renderBody("pending");
    await userEvent.setup().click(screen.getByRole("button", { name: "Approve" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("the card is no longer pending");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("the changed rules (S5 item 2)", () => {
  const DIFF = [
    "diff --git a/harness/skills/ops.md b/harness/skills/ops.md",
    "--- a/harness/skills/ops.md",
    "+++ b/harness/skills/ops.md",
    "@@ -1,2 +1,2 @@",
    " rule: add",
    "-rule: mul",
    "+rule: sub",
    "",
  ].join("\n");

  function renderPatch(
    key: "pending" | "superseded",
    patch: Partial<LoopPatch> | null,
    privacy: PrivacyLevel = "off",
  ) {
    const { detail, now } = FIXTURES[key];
    const card = must(detail.card);
    const served =
      patch === null ? null : { text: DIFF, cut: false, against_version: must(card.parent), ...patch };
    return renderWithData(
      <LoopBody detail={{ ...detail, card: { ...card, patch: served } }} privacy={privacy} now={now} />,
    );
  }

  function changedRules(): string {
    return storyLine("Changed rules");
  }

  it("is collapsed by default; the toggle shows a read-only block with its + and − lines", async () => {
    renderPatch("pending", {});
    const user = userEvent.setup();
    await user.click(must(screen.getAllByText("Details")[0]));
    expect(screen.queryByLabelText("Changed rules of version 3")).toBeNull();
    const toggle = screen.getByRole("button", { name: PATCH_WORDS.show });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).not.toHaveAttribute("aria-controls"); // nothing to point at while folded
    await user.click(toggle);
    const block = screen.getByRole("region", { name: "Changed rules of version 3" });
    expect(screen.getByRole("button", { name: PATCH_WORDS.hide })).toHaveAttribute("aria-controls", block.id);
    expect(block.tagName).toBe("PRE");
    expect(block.textContent).toBe(DIFF);
    const kinds = [...block.querySelectorAll("[data-kind]")].map((s) => [
      s.getAttribute("data-kind"),
      s.textContent,
    ]);
    expect(kinds).toEqual([
      ["meta", "diff --git a/harness/skills/ops.md b/harness/skills/ops.md\n"],
      ["meta", "--- a/harness/skills/ops.md\n"],
      ["meta", "+++ b/harness/skills/ops.md\n"],
      ["hunk", "@@ -1,2 +1,2 @@\n"],
      ["ctx", " rule: add\n"],
      ["del", "-rule: mul\n"],
      ["add", "+rule: sub\n"],
    ]);
    expect(block.querySelector("textarea, input, [contenteditable]")).toBeNull();
    expect(screen.getByRole("button", { name: PATCH_WORDS.hide })).toHaveAttribute("aria-expanded", "true");
    // the parent is the active version: no "against" note, and nothing was cut
    expect(changedRules()).not.toContain("Changes against the active version");
    expect(changedRules()).not.toContain(PATCH_WORDS.cut);
    await user.click(screen.getByRole("button", { name: PATCH_WORDS.hide }));
    expect(screen.queryByLabelText("Changed rules of version 3")).toBeNull();
  });

  it("inside a hunk, a removed line starting -- and an added one starting ++ are a removal and an addition", async () => {
    const text = [
      "diff --git a/harness/a.md b/harness/a.md",
      "index 1111111..2222222 100644",
      "--- a/harness/a.md",
      "+++ b/harness/a.md",
      "@@ -1,2 +1,2 @@",
      "--- an old divider",
      "+++ a new divider",
      "diff --git a/harness/b.md b/harness/b.md",
      "new file mode 100644",
      "--- /dev/null",
      "+++ b/harness/b.md",
      "@@ -0,0 +1 @@",
      "++ doubled",
      "",
    ].join("\n");
    renderPatch("pending", { text });
    await userEvent.setup().click(screen.getByRole("button", { name: PATCH_WORDS.show }));
    const block = screen.getByRole("region", { name: "Changed rules of version 3" });
    expect([...block.querySelectorAll("[data-kind]")].map((s) => s.getAttribute("data-kind"))).toEqual([
      "meta",
      "meta",
      "meta",
      "meta",
      "hunk",
      "del",
      "add",
      "meta",
      "meta",
      "meta",
      "meta",
      "hunk",
      "add",
    ]);
  });

  it("says when the diff was cut", async () => {
    renderPatch("pending", { cut: true });
    const user = userEvent.setup();
    await user.click(must(screen.getAllByText("Details")[0]));
    await user.click(screen.getByRole("button", { name: PATCH_WORDS.show }));
    expect(changedRules()).toContain(PATCH_WORDS.cut);
  });

  it.each(["semi", "full"] as const)("is hidden while privacy is %s, even if a diff came", (privacy) => {
    renderPatch("pending", {}, privacy);
    expect(changedRules()).toBe("Hidden while privacy is on.");
    expect(screen.queryByRole("button", { name: PATCH_WORDS.show })).toBeNull();
    expect(document.body.textContent).not.toContain("rule: sub");
  });

  it("names the active version when it is not the card's parent", async () => {
    renderPatch("superseded", { against_version: 3 }); // version 5 builds on 4; the active version is 3
    expect(changedRules()).toContain("Changes against the active version 3");
    await userEvent.setup().click(screen.getByRole("button", { name: PATCH_WORDS.show }));
    expect(screen.getByRole("region", { name: "Changed rules of version 5" }).textContent).toBe(DIFF);
  });

  it("says plainly when there is no diff to show, or no change in harness/", () => {
    renderPatch("pending", null);
    expect(changedRules()).toBe(PATCH_WORDS.missing);
  });

  it("an empty diff is no change, with no toggle", () => {
    renderPatch("pending", { text: "" });
    expect(changedRules()).toBe(PATCH_WORDS.empty);
    expect(screen.queryByRole("button", { name: PATCH_WORDS.show })).toBeNull();
  });

  it("a superseded card has no changed-rules row", () => {
    renderPatch("superseded", {});
    const earlier = screen.getByRole("region", { name: "Earlier cards" });
    expect(within(earlier).queryByText("Changed rules")).toBeNull();
    expect(screen.getAllByText("Changed rules")).toHaveLength(1); // the waiting card's own
  });
});

describe("Stop", () => {
  it("asks in one line, then sends a signed stop (no Hello)", async () => {
    const bodies: [string, Record<string, unknown>][] = [];
    server.use(...loopsHandlers({ onPost: (route, body) => bodies.push([route, body]) }));
    renderBody("mid-loop");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Stop…" }));
    expect(
      screen.getByText("Stop this loop? The running step ends; what it found so far is kept."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Keep it running" }));
    expect(bodies).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Stop…" }));
    await user.click(screen.getByRole("button", { name: "Stop the loop" }));
    expect(
      await screen.findByText("Stopping: the running step ends and nothing more starts."),
    ).toBeInTheDocument();
    expect(bodies).toEqual([["stop", { run_id: fixture("mid-loop").run_id }]]);
  });

  it("a failed stop says so; a stopped loop has no Stop button", async () => {
    server.use(...loopsHandlers({ fail: { stop: { status: 503, message: "x", error: "collector down" } } }));
    const { unmount } = renderBody("mid-loop");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Stop…" }));
    await user.click(screen.getByRole("button", { name: "Stop the loop" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The collector is not running. Start it and try again.",
    );
    unmount();
    renderBody("approved");
    expect(screen.queryByRole("button", { name: "Stop…" })).toBeNull();
  });
});

describe("the page wrapper", () => {
  it("loads the loop by id, focuses its title, and goes back", async () => {
    const { detail, now } = FIXTURES.pending;
    server.use(...loopsHandlers({ details: [detail] }));
    let back = 0;
    renderWithData(
      <LoopPage runId={detail.run_id} privacy="off" now={() => now} onBack={() => (back += 1)} />,
    );
    expect(screen.getByText("Loading the loop…")).toBeInTheDocument();
    // C9 U-15: titled by the goal
    const title = await screen.findByRole("heading", {
      name: "Schedules your day to match your calendar",
    });
    await waitFor(() => {
      expect(title).toHaveFocus();
    });
    await userEvent.setup().click(screen.getByRole("button", { name: "← All loops" }));
    expect(back).toBe(1);
  });

  it("C9 E-6: a failed refresh keeps the loop as last read, with a small notice", async () => {
    const { detail, now } = FIXTURES.pending;
    server.use(...loopsHandlers({ details: [detail] }));
    const { queryClient } = renderWithData(
      <LoopPage runId={detail.run_id} privacy="off" now={() => now} onBack={() => undefined} />,
    );
    await screen.findByRole("heading", { name: "Schedules your day to match your calendar" });
    expect(screen.queryByText(LOOP_STALE_TEXT)).toBeNull();
    server.use(...loopsHandlers({ details: [] })); // the next read fails
    await queryClient.refetchQueries();
    expect(await screen.findByText(LOOP_STALE_TEXT)).toHaveAttribute("role", "status");
    expect(storyLine("Needs you")).toBe("Approve version 3?"); // the last answer stays
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("C9 U-15: without a served goal the page is titled by the loop's name", async () => {
    const { detail, now } = FIXTURES.pending;
    server.use(...loopsHandlers({ details: [{ ...detail, loop: { ...detail.loop, goal: null } }] }));
    renderWithData(
      <LoopPage runId={detail.run_id} privacy="semi" now={() => now} onBack={() => undefined} />,
    );
    expect(await screen.findByRole("heading", { name: "Loop: calendar" })).toBeInTheDocument();
    expect(storyLine("Improving")).toBe("calendar");
  });

  it("an unknown loop says it could not be loaded", async () => {
    renderWithData(<LoopPage runId="no-such-loop" privacy="off" onBack={() => undefined} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("no such loop");
  });
});
