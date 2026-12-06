import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import type { ChartPoint, FeedLine, LoopDetail } from "./api";
import { foldFeed, isRunLine, proposedVersions, type FeedBlock } from "./feedFold";
import { LoopBody } from "./LoopPage";
import { fixture, must } from "./testing";
import { TRY_RUNNING, TRY_UNFINISHED, tryLine, tryText } from "./words";

/*
 * 5.2 LX2 (user friction 2026-11-30): the activity list folds each try into one line. Synthetic loops in the runner's
 * shape (its fixed sentences and detail keys, made-up numbers); never real content.
 */

const C = "0".repeat(39);
let clock = 1000;
function line(text: string, details: FeedLine["details"] = {}): FeedLine {
  clock += 10;
  return { at: clock, text, details };
}

function point(version: number, status: ChartPoint["status"], check: number | null): ChartPoint {
  return {
    version,
    parent: version === 1 ? null : 1,
    status,
    practice: check,
    check,
    unseen: null,
    unseen_mean: null,
    label: null,
    improvement: null,
    bar: null,
  };
}

/** Three tries and two run-level lines, oldest first (the feed serves them newest first). */
function threeTries(): FeedLine[] {
  clock = 1000;
  return [
    line("Started: improving version 1 for up to 3 tries; cost cap $8.00", { run_id: "r" }),
    line("Try 1 of 3: building on version 1", { iteration: 1 }),
    line("Proposed version 2", { version: 2, parent: 1, commit: `${C}2` }),
    line("Version 2 scored 0.640 on practice tasks", { version: 2, split: "practice" }),
    line("Version 2 scored 0.700 on check tasks", { version: 2, split: "check" }),
    line("Version 2 rejected by the rules: not better than version 1 on check tasks", {
      version: 2,
      gate: "check_score",
      reason: "not_better_on_check",
    }),
    line("Try 2 of 3: building on version 1", { iteration: 2 }),
    line("Proposed version 3", { version: 3, parent: 1, commit: `${C}3` }),
    line("Version 3 crashed: the grader stopped with an error", { version: 3, key: "w1.i2.c1.dev" }),
    line("Try 3 of 3: building on version 1", { iteration: 3 }),
    line("Proposed version 4", { version: 4, parent: 1, commit: `${C}4` }),
    line("Version 4 scored 0.800 on check tasks", { version: 4, split: "check" }),
    line("Version 4 beat version 1 on 8 unseen tasks by more than the noise: waiting for your OK", {
      version: 4,
      card: "c:card1",
    }),
    line("Stopped: all 3 tries done", { reason: "iterations" }),
  ];
}

function loopWith(oldestFirst: FeedLine[], patch: Partial<LoopDetail> = {}): LoopDetail {
  const base = fixture("mid-loop");
  return {
    ...base,
    status: "stopped",
    feed: [...oldestFirst].reverse(),
    tries: [
      { iteration: 1, outcome: "turned_down", tried: 1, picked: null, parent: 1, cost_usd: 0.3 },
      { iteration: 2, outcome: "crash", tried: 1, picked: 3, parent: 1, cost_usd: 0.3 },
      { iteration: 3, outcome: "card", tried: 1, picked: 4, parent: 1, cost_usd: 0.3 },
    ],
    chart: {
      ...base.chart,
      points: [
        point(1, "start", 0.6),
        point(2, "turned_down", 0.7),
        point(3, "crashed", null),
        point(4, "carded", 0.8),
      ],
    },
    story: { ...base.story, now: { ...base.story.now, iteration: 3, iterations: 3 } },
    card: null,
    superseded: [],
    promotion: null,
    ab: null,
    ...patch,
  };
}

function render(detail: LoopDetail) {
  renderWithData(<LoopBody detail={detail} privacy="off" now={clock + 5} />);
  return screen.getByRole("list", { name: "Activity, newest first" });
}

/** The feed's top-level lines: a try's or a setup's summary words, or a loose line's own words. */
function topTexts(feed: HTMLElement): string[] {
  return [...feed.children].map((li) =>
    li.hasAttribute("data-try")
      ? (li.querySelector("[data-try-text]")?.textContent ?? "")
      : li.hasAttribute("data-setup")
        ? (li.querySelector("[data-setup-text]")?.textContent ?? "")
        : (li.querySelector(":scope > div > span")?.textContent ?? ""),
  );
}

/** A block in a word: "try N", "setup" (LX3) or a loose line's own words. */
function label(b: FeedBlock): string {
  return b.kind === "try" ? `try ${String(b.iteration)}` : b.kind === "setup" ? "setup" : b.line.text;
}

describe("foldFeed", () => {
  it("three tries and two run-level lines fold into three try lines plus the setup and the stop, newest first", () => {
    const blocks = foldFeed(loopWith(threeTries()).feed);
    expect(blocks.map(label)).toEqual(["Stopped: all 3 tries done", "try 3", "try 2", "try 1", "setup"]);
    const setup = must(blocks[4]);
    expect(setup.kind === "setup" && setup.lines.map((l) => l.text)).toEqual([
      "Started: improving version 1 for up to 3 tries; cost cap $8.00",
    ]);
    const try1 = must(blocks[3]);
    expect(try1.kind === "try" && try1.lines.map((l) => l.text)).toEqual([
      "Version 2 rejected by the rules: not better than version 1 on check tasks",
      "Version 2 scored 0.700 on check tasks",
      "Version 2 scored 0.640 on practice tasks",
      "Proposed version 2",
      "Try 1 of 3: building on version 1",
    ]);
  });

  it("lines with no try marker and no kept start each stay on their own: nothing is lost", () => {
    clock = 1000;
    const oldestFirst = [
      // LX3: the run's Started line fell off the 200-line cap, so its setup has no head and stays loose
      line("Scored version 1 on practice tasks: 0.600", { version: 1 }),
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Version 2 scored 0.640 on practice tasks", { version: 2, split: "practice" }),
      line("Waiting for its turn to run", { key: "w1.i1.c1.train" }),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(blocks.every((b) => b.kind === "line")).toBe(true);
    expect(blocks.map((b) => (b.kind === "line" ? b.line.text : ""))).toEqual(
      [...oldestFirst].reverse().map((l) => l.text),
    );
  });

  it("a decision on an older version made while a later try runs stays on its own line, between the tries", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 1 of 3: building on version 1", { iteration: 1 }),
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Version 2 beat version 1 …: waiting for your OK", { version: 2, card: "c:card1" }),
      line("Try 2 of 3: building on version 2, waiting for your OK", { iteration: 2 }),
      line("You approved version 2: the loop builds on it now", { version: 2, card: "c:card1" }),
      line("Proposed version 3", { version: 3, parent: 2 }),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(blocks.map(label)).toEqual([
      "You approved version 2: the loop builds on it now",
      "try 2",
      "try 1",
    ]);
    const try2 = must(blocks[1]);
    expect(try2.kind === "try" && try2.lines.map((l) => l.text)).toEqual([
      "Proposed version 3",
      "Try 2 of 3: building on version 2, waiting for your OK",
    ]);
  });

  it("a run-level line ends the try: a line after a stop with no try marker stays on its own", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 1 of 3: building on version 1", { iteration: 1 }),
      line("Stopped by you", { reason: "user" }),
      line("Waiting for its turn to run", { key: "k" }),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(blocks.map((b) => b.kind)).toEqual(["line", "line", "try"]);
  });

  it("run-level lines: the start (run id) and a stop (a reason without a rule); a turn-down is not one", () => {
    expect(isRunLine({ at: 0, text: "Started", details: { run_id: "r" } })).toBe(true);
    expect(isRunLine({ at: 0, text: "Stopped", details: { reason: "cost_cap", estimate: 0.3 } })).toBe(true);
    expect(isRunLine({ at: 0, text: "x", details: { reason: "too_long", gate: "budget", version: 2 } })).toBe(
      false,
    );
    expect(isRunLine({ at: 0, text: "x", details: { reason: "r", version: 2 } })).toBe(false);
    expect(isRunLine({ at: 0, text: "x", details: { reason: "r", iteration: 2 } })).toBe(false);
    expect(isRunLine({ at: 0, text: "Try 1", details: { iteration: 1 } })).toBe(false);
  });

  it("proposedVersions keeps each proposed version once, newest first, and ignores other version lines", () => {
    const lines: FeedLine[] = [
      { at: 3, text: "Proposed version 5", details: { version: 5, parent: 1 } },
      { at: 2, text: "Version 4 scored", details: { version: 4 } },
      { at: 1, text: "Proposed version 4", details: { version: 4, parent: 1 } },
      { at: 0, text: "Proposed version 4", details: { version: 4, parent: 1 } },
    ];
    expect(proposedVersions(lines)).toEqual([5, 4]);
  });

  it("a slot wait and a restart's re-run inside a try stay in it; a turn-down of the try's parent stays loose", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 2 of 3: building on version 2, waiting for your OK", { iteration: 2 }),
      line("Waiting for its turn to run", { key: "w1.i2.c1.propose" }),
      line("Running the writer again: it was lost in a restart", { key: "w1.i2.c1.propose" }),
      line("Version 2 turned down by you; going on from version 1", { version: 2, card: "c:card1" }),
      line("Proposed version 3", { version: 3, parent: 2 }),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(blocks.map((b) => (b.kind === "line" ? b.line.text : b.lines.map((l) => l.text)))).toEqual([
      "Version 2 turned down by you; going on from version 1",
      [
        "Proposed version 3",
        "Running the writer again: it was lost in a restart",
        "Waiting for its turn to run",
        "Try 2 of 3: building on version 2, waiting for your OK",
      ],
    ]);
  });

  it("planner review: two runs whose try numbers overlap fold into five tries, each holding only its own run's lines", () => {
    clock = 1000;
    const runOf = (first: number, tries: number, rid: string) => [
      line(`Started: improving version 1 for up to ${String(tries)} tries`, { run_id: rid }),
      ...Array.from({ length: tries }, (_, k) => [
        line(`Try ${String(k + 1)} of ${String(tries)}: building on version 1`, { iteration: k + 1 }),
        line(`Proposed version ${String(first + k)}`, { version: first + k, parent: 1 }),
        line(`Version ${String(first + k)} scored 0.600 on practice tasks`, {
          version: first + k,
          split: "practice",
        }),
      ]).flat(),
    ];
    const oldestFirst = [
      ...runOf(2, 3, "a"),
      line("Stopped: all 3 tries done", { reason: "iterations" }),
      ...runOf(2, 2, "b"),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(
      blocks.map((b) =>
        b.kind === "try"
          ? `run ${String(b.run)} try ${String(b.iteration)}`
          : b.kind === "setup"
            ? `run ${String(b.run)} setup: ${b.lines.map((l) => l.text).join(" | ")}`
            : `run ${String(b.run)}: ${b.line.text}`,
      ),
    ).toEqual([
      "run 2 try 2",
      "run 2 try 1",
      "run 2 setup: Started: improving version 1 for up to 2 tries",
      "run 1: Stopped: all 3 tries done",
      "run 1 try 3",
      "run 1 try 2",
      "run 1 try 1",
      "run 1 setup: Started: improving version 1 for up to 3 tries",
    ]);
    const lines = (n: number) => {
      const b = must(blocks[n]);
      return b.kind === "try" ? b.lines.map((l) => l.text) : [];
    };
    // run 2's try 1 holds run 2's lines only (version 2 again), newest first; run 1's try 1 keeps its own three
    expect(lines(1)).toEqual([
      "Version 2 scored 0.600 on practice tasks",
      "Proposed version 2",
      "Try 1 of 2: building on version 1",
    ]);
    expect(lines(6)).toEqual([
      "Version 2 scored 0.600 on practice tasks",
      "Proposed version 2",
      "Try 1 of 3: building on version 1",
    ]);
  });

  it("a stop also ends the run's tries: a later line naming try 1 opens a new try, never the old one", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 1 of 3: building on version 1", { iteration: 1 }),
      line("Stopped by you", { reason: "user" }),
      line("A proposal crashed: the writer stopped with an error", { iteration: 1, key: "k" }),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(blocks.map((b) => (b.kind === "try" ? b.lines.length : "line"))).toEqual([1, "line", 1]);
  });

  it("review 3: a feed cut at 200 lines that lost a try's opening line loses no line (its rest stays loose)", () => {
    clock = 1000;
    const oldestFirst = [
      // try 1's "Try 1 of 3" line fell off the cap
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Version 2 scored 0.600 on practice tasks", { version: 2, split: "practice" }),
      line("Try 2 of 3: building on version 1", { iteration: 2 }),
      line("Proposed version 3", { version: 3, parent: 1 }),
    ];
    const blocks = foldFeed([...oldestFirst].reverse());
    expect(blocks.map(label)).toEqual([
      "try 2",
      "Version 2 scored 0.600 on practice tasks",
      "Proposed version 2",
    ]);
  });
});

describe("tryText", () => {
  const blocksOf = (detail: LoopDetail) =>
    foldFeed(detail.feed).flatMap((b) => (b.kind === "try" ? [[b.iteration, b.lines] as const] : []));
  const texts = (detail: LoopDetail) => blocksOf(detail).map(([n, lines]) => tryText(detail, n, lines));

  it("names the try and count, the version, its check score and the fixed outcome word with the rules' reason", () => {
    expect(texts(loopWith(threeTries()))).toEqual([
      "Try 3 of 3: version 4, 0.800 on check tasks, waiting for your OK",
      "Try 2 of 3: version 3, crashed",
      "Try 1 of 3: version 2, 0.700 on check tasks, rejected: not better than version 1 on the check tasks",
    ]);
  });

  it("a try still running says so", () => {
    const detail = loopWith(threeTries().slice(0, -2), {
      status: "running",
      tries: loopWith([]).tries.slice(0, 2),
      chart: { ...loopWith([]).chart, points: [point(1, "start", 0.6), point(4, "candidate", 0.8)] },
    });
    expect(must(texts(detail)[0])).toBe(`Try 3 of 3: version 4, 0.800 on check tasks, ${TRY_RUNNING}`);
  });

  it("the outcome follows a later decision: a card the user approved reads approved; one turned down says by you", () => {
    const approved = loopWith(threeTries(), {
      chart: { ...loopWith([]).chart, points: [point(4, "approved", 0.8)] },
    });
    expect(must(texts(approved)[0])).toBe("Try 3 of 3: version 4, 0.800 on check tasks, approved");
    const turned = loopWith(threeTries(), {
      chart: { ...loopWith([]).chart, points: [point(4, "rejected", 0.8)] },
    });
    expect(must(texts(turned)[0])).toBe("Try 3 of 3: version 4, 0.800 on check tasks, turned down by you");
  });

  it("with no version status: the try's record says it; else a crash line; else it ended before a result", () => {
    const noPoints = (patch: Partial<LoopDetail>) =>
      loopWith(threeTries(), { chart: { ...loopWith([]).chart, points: [] }, ...patch });
    expect(texts(noPoints({}))).toEqual([
      "Try 3 of 3: version 4, waiting for your OK",
      "Try 2 of 3: version 3, crashed",
      "Try 1 of 3: version 2, rejected: not better than version 1 on the check tasks",
    ]);
    expect(texts(noPoints({ tries: [] }))).toEqual([
      `Try 3 of 3: version 4, ${TRY_UNFINISHED}`,
      "Try 2 of 3: version 3, crashed",
      `Try 1 of 3: version 2, ${TRY_UNFINISHED}`,
    ]);
  });

  it("a proposal that crashed before it had a number, and best of N with nothing picked", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 1 of 2: building on version 1", { iteration: 1 }),
      line("A proposal crashed: the writer stopped with an error", { iteration: 1, key: "w1.i1.c1.propose" }),
      line("Try 2 of 2: building on version 1", { iteration: 2 }),
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Proposed version 3", { version: 3, parent: 1 }),
      line("Proposed version 4", { version: 4, parent: 1 }),
    ];
    const detail = loopWith(oldestFirst, {
      tries: [
        { iteration: 1, outcome: "crash", tried: 1, picked: null, parent: 1, cost_usd: 0.1 },
        { iteration: 2, outcome: "dropped", tried: 3, picked: null, parent: 1, cost_usd: 0.1 },
      ],
      chart: { ...loopWith([]).chart, points: [] },
      story: { ...loopWith([]).story, now: { ...loopWith([]).story.now, iteration: 2, iterations: 2 } },
    });
    expect(texts(detail)).toEqual(["Try 2 of 2: versions 2, 3 and 4, dropped", "Try 1 of 2: crashed"]);
  });

  it("review 1: a try skipped as too like earlier ones reads skipped with its reason, never rejected", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 1 of 2: building on version 1", { iteration: 1 }),
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Version 2 scored 0.600 on practice tasks", { version: 2, split: "practice" }),
      line("Version 2 skipped: too like 2 earlier tries that made no clear difference on the check tasks", {
        version: 2,
        gate: "repeat_kind",
        reason: "repeat_kind",
      }),
      line("Try 2 of 2: building on version 1", { iteration: 2 }),
      line("A proposal was the same as version 2: skipped", { iteration: 2, gate: "repeat" }),
    ];
    const detail = loopWith(oldestFirst, {
      tries: [
        { iteration: 1, outcome: "skipped", tried: 1, picked: 2, parent: 1, cost_usd: 0.1 },
        { iteration: 2, outcome: "skipped", tried: 1, picked: null, parent: 1, cost_usd: 0.1 },
      ],
      // the runner marks a kind-repeat's version turned down; its try's record says skipped
      chart: { ...loopWith([]).chart, points: [point(2, "turned_down", null)] },
      story: { ...loopWith([]).story, now: { ...loopWith([]).story.now, iteration: 2, iterations: 2 } },
    });
    const blocks = blocksOf(detail);
    expect(blocks.map(([n, lines]) => tryLine(detail, n, lines))).toEqual([
      { text: "Try 2 of 2: skipped: the same as an earlier version", kind: "plain" },
      {
        text: "Try 1 of 2: version 2, skipped: too like earlier tries that made no clear difference",
        kind: "plain",
      },
    ]);
  });

  it("a crashed try is marked as a crash and a rejected one as a turn-down, like their lines", () => {
    const detail = loopWith(threeTries());
    expect(blocksOf(detail).map(([n, lines]) => tryLine(detail, n, lines).kind)).toEqual([
      "plain",
      "crash",
      "turn-down",
    ]);
  });

  it("best of N with a pick names the picked version and its score", () => {
    clock = 1000;
    const oldestFirst = [
      line("Try 1 of 1: building on version 1", { iteration: 1 }),
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Proposed version 3", { version: 3, parent: 1 }),
      line("Tried 2 versions at once; picked version 3, the best on practice tasks", {
        iteration: 1,
        version: 3,
      }),
      line("Version 3 rejected by the rules: not better than version 1 on check tasks", {
        version: 3,
        gate: "check_score",
        reason: "not_better_on_check",
      }),
    ];
    const detail = loopWith(oldestFirst, {
      tries: [{ iteration: 1, outcome: "turned_down", tried: 2, picked: 3, parent: 1, cost_usd: 0.1 }],
      chart: {
        ...loopWith([]).chart,
        points: [point(2, "not_picked", 0.5), point(3, "turned_down", 0.66)],
      },
      story: { ...loopWith([]).story, now: { ...loopWith([]).story.now, iteration: 1, iterations: 1 } },
    });
    expect(texts(detail)).toEqual([
      "Try 1 of 1: version 3, 0.660 on check tasks, rejected: not better than version 1 on the check tasks",
    ]);
  });
});

describe("the folded feed on the loop page", () => {
  it("shows one line per try and the run lines on their own; opening a try shows its lines in order", async () => {
    const detail = loopWith(threeTries());
    const feed = render(detail);
    expect(topTexts(feed)).toEqual([
      "Stopped: all 3 tries done",
      "Try 3 of 3: version 4, 0.800 on check tasks, waiting for your OK",
      "Try 2 of 3: version 3, crashed",
      "Try 1 of 3: version 2, 0.700 on check tasks, rejected: not better than version 1 on the check tasks",
      "Run setup: version 1, 0.600 practice, 0.600 check (3 runs)",
    ]);
    const try2 = must(feed.querySelector<HTMLElement>('li[data-try="2"]'));
    expect(try2.querySelector("[data-try-text]")).toHaveAttribute("data-kind", "crash"); // marked like its crash line
    const fold = must(try2.querySelector("details"));
    expect(fold).not.toHaveAttribute("open");
    await userEvent.setup().click(must(try2.querySelector("summary")));
    expect(fold).toHaveAttribute("open");
    const steps = within(try2).getByRole("list", { name: "Try 2, newest first" });
    expect(
      [...steps.querySelectorAll(":scope > li")].map(
        (li) => li.querySelector(":scope > div > span")?.textContent,
      ),
    ).toEqual([
      "Version 3 crashed: the grader stopped with an error",
      "Proposed version 3",
      "Try 2 of 3: building on version 1",
    ]);
    // the crash keeps its mark and its ids stay in their own fold (the third level)
    expect(within(steps).getByText("Version 3 crashed: the grader stopped with an error")).toHaveAttribute(
      "data-kind",
      "crash",
    );
  });

  it("an earlier run's tries are told from their own lines, never the latest run's records or scores", () => {
    clock = 1000;
    const earlier = [
      line("Started: improving version 1 for up to 2 tries", { run_id: "a" }),
      line("Try 1 of 2: building on version 1", { iteration: 1 }),
      line("Proposed version 2", { version: 2, parent: 1 }),
      line("Version 2 rejected by the rules: too long", { version: 2, gate: "budget", reason: "too_long" }),
      line("Try 2 of 2: building on version 1", { iteration: 2 }),
      line("A proposal crashed: the writer stopped with an error", { iteration: 2, key: "k" }),
      line("Stopped: all 2 tries done", { reason: "iterations" }),
    ];
    const detail = loopWith([...earlier, ...threeTries()]);
    const feed = render(detail);
    expect(topTexts(feed)).toEqual([
      "Stopped: all 3 tries done",
      "Try 3 of 3: version 4, 0.800 on check tasks, waiting for your OK",
      "Try 2 of 3: version 3, crashed",
      "Try 1 of 3: version 2, 0.700 on check tasks, rejected: not better than version 1 on the check tasks",
      "Run setup: version 1, 0.600 practice, 0.600 check (3 runs)",
      "Stopped: all 2 tries done",
      "Try 2 of an earlier run: crashed",
      "Try 1 of an earlier run: version 2, rejected: it was over the size budget",
      "Run setup of an earlier run",
    ]);
    expect(feed.querySelectorAll("li[data-try]")).toHaveLength(5);
    expect(
      new Set([...feed.querySelectorAll("li[data-try]")].map((li) => li.getAttribute("data-run"))),
    ).toEqual(new Set(["1", "2"]));
  });

  it("a try's line says how long ago its newest line happened", () => {
    const feed = render(loopWith(threeTries()));
    const try3 = must(feed.querySelector<HTMLElement>('li[data-try="3"]'));
    // its newest line is 20 s before the stop line, and the clock is 5 s after the stop: "just now"
    expect(must(try3.querySelector("summary"))).toHaveTextContent(/just now$/);
  });
});
