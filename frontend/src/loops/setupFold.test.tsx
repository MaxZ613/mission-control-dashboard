import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { renderWithData } from "@/test/render";
import type { ChartPoint, FeedLine, LoopDetail } from "./api";
import { activeAt, builtOn, foldFeed, type FeedBlock } from "./feedFold";
import { LoopBody } from "./LoopPage";
import { fixture, must, realisticFixture } from "./testing";
import { ruleReason, SETUP_RUNNING, setupKind, setupLine, tryText } from "./words";

/*
 * 5.2 LX3 (user friction 2026-12-01): a run's setup folds into one line, and a rule's "not better" says what it compared.
 * Small tidy loops (one rule each) in the runner's shape: its fixed sentences and detail keys, made-up numbers; plus the
 * realistic loop the demo serves (two runs, setups, decisions between tries, a restart, the cost cap reached).
 */

let clock = 1000;
function line(text: string, details: FeedLine["details"] = {}): FeedLine {
  clock += 10;
  return { at: clock, text, details };
}

function point(
  version: number,
  status: ChartPoint["status"],
  scores: { practice?: number; check?: number; unseen?: number } = {},
  parent: number | null = version === 1 ? null : 1,
): ChartPoint {
  return {
    version,
    parent,
    status,
    practice: scores.practice ?? null,
    check: scores.check ?? null,
    unseen: scores.unseen ?? null,
    unseen_mean: scores.unseen ?? null,
    label: null,
    improvement: null,
    bar: null,
  };
}

const START = (rid = "r") =>
  line("Started: improving version 1 for up to 3 tries; cost cap $8.00", { run_id: rid });
const PRACTICE = () => line("Scored version 1 on practice tasks: 0.668", { version: 1 });
const NOISE = () =>
  line("Measured the noise: version 1 scored 3 times on check tasks (average 0.741)", { version: 1 });
const UNSEEN = () => line("Scored version 1 on unseen tasks: 0.615", { version: 1 });
const TRY1 = () => line("Try 1 of 3: building on version 1", { iteration: 1 });

/** A loop (the mid-loop fixture's shape) with this feed, given oldest first, and these chart points. */
function loopWith(
  oldestFirst: FeedLine[],
  points: ChartPoint[],
  patch: Partial<LoopDetail> = {},
): LoopDetail {
  const base = fixture("mid-loop");
  return {
    ...base,
    status: "running",
    feed: [...oldestFirst].reverse(),
    tries: [],
    chart: { ...base.chart, points },
    gain: base.gain === null ? null : { ...base.gain, reruns: 3 },
    repeats: { ...base.repeats, runs: 1 },
    card: null,
    superseded: [],
    promotion: null,
    ab: null,
    ...patch,
  };
}

const startPoint = point(1, "start", { practice: 0.668, check: 0.741, unseen: 0.615 });
const setups = (blocks: FeedBlock[]) =>
  blocks.filter((b): b is Extract<FeedBlock, { kind: "setup" }> => b.kind === "setup");
const linesOf = (b: FeedBlock) => (b.kind === "line" ? [b.line] : b.lines);

describe("LX3: the setup fold (tidy loops)", () => {
  it("a run with all four setup lines folds into one line, the start its head, in the brief's words", () => {
    clock = 1000;
    const detail = loopWith([START(), PRACTICE(), NOISE(), UNSEEN(), TRY1()], [startPoint]);
    const blocks = foldFeed(detail.feed);
    expect(blocks.map((b) => b.kind)).toEqual(["try", "setup"]);
    const setup = must(setups(blocks)[0]);
    expect(setup.lines.map((l) => l.text)).toEqual([
      "Scored version 1 on unseen tasks: 0.615",
      "Measured the noise: version 1 scored 3 times on check tasks (average 0.741)",
      "Scored version 1 on practice tasks: 0.668",
      "Started: improving version 1 for up to 3 tries; cost cap $8.00",
    ]);
    expect(setupLine(detail, setup.lines)).toBe(
      "Run setup: version 1, 0.668 practice, 0.741 check (3 runs), 0.615 unseen",
    );
  });

  it("a run missing its unseen score folds without it (never undefined or 0)", () => {
    clock = 1000;
    const scored = point(1, "start", { practice: 0.668, check: 0.741 });
    const detail = loopWith([START(), PRACTICE(), NOISE(), TRY1()], [scored]);
    const setup = must(setups(foldFeed(detail.feed))[0]);
    const text = setupLine(detail, setup.lines);
    expect(text).toBe("Run setup: version 1, 0.668 practice, 0.741 check (3 runs)");
    expect(text).not.toMatch(/undefined|null|NaN|0\.000/);
  });

  it("no gain served: the check score without its runs; R above 1: the unseen runs said", () => {
    clock = 1000;
    const oldest = [START(), PRACTICE(), NOISE(), UNSEEN(), TRY1()];
    const noGain = loopWith(oldest, [startPoint], { gain: null });
    const three = loopWith(oldest, [startPoint]);
    three.repeats = { ...three.repeats, runs: 3 };
    const lines = must(setups(foldFeed(noGain.feed))[0]).lines;
    expect(setupLine(noGain, lines)).toBe("Run setup: version 1, 0.668 practice, 0.741 check, 0.615 unseen");
    expect(setupLine(three, lines)).toBe(
      "Run setup: version 1, 0.668 practice, 0.741 check (3 runs), 0.615 unseen (3 runs)",
    );
  });

  it("two runs fold separately: each its own setup with its own lines; the earlier one names only its version", () => {
    clock = 1000;
    const detail = loopWith(
      [
        START("a"),
        PRACTICE(),
        NOISE(),
        TRY1(),
        line("Stopped: all 3 tries done", { reason: "iterations" }),
        START("b"),
        PRACTICE(),
        TRY1(),
      ],
      [point(1, "start", { practice: 0.668 })],
    );
    const blocks = foldFeed(detail.feed);
    expect(blocks.map((b) => `${b.kind} ${String(b.run)}`)).toEqual([
      "try 2",
      "setup 2",
      "line 1",
      "try 1",
      "setup 1",
    ]);
    const [latest, earlier] = setups(blocks);
    expect(must(latest).lines).toHaveLength(2);
    expect(must(earlier).lines).toHaveLength(3);
    expect(setupLine(detail, must(latest).lines, true)).toBe("Run setup: version 1, 0.668 practice");
    expect(setupLine(detail, must(earlier).lines, false)).toBe("Run setup of an earlier run: version 1");
  });

  it("a run still in setup reads as such", () => {
    clock = 1000;
    const detail = loopWith([START(), PRACTICE()], [point(1, "start", { practice: 0.668 })], {
      status: "setting_up",
    });
    const blocks = foldFeed(detail.feed);
    expect(blocks.map((b) => b.kind)).toEqual(["setup"]);
    expect(setupLine(detail, must(setups(blocks)[0]).lines)).toBe(
      `Run setup: version 1, 0.668 practice, ${SETUP_RUNNING}`,
    );
    // nothing scored yet: the start version from the chart's start point, still setting up
    clock = 1000;
    const bare = loopWith([START()], [point(1, "start")], { status: "setting_up" });
    expect(setupLine(bare, must(setups(foldFeed(bare.feed))[0]).lines)).toBe(
      `Run setup: version 1, ${SETUP_RUNNING}`,
    );
  });

  it("lines with no kept start stay on their own; every line is in exactly one block (nothing lost)", () => {
    clock = 1000;
    const oldest = [
      // the start of this run fell off the 200-line cap
      PRACTICE(),
      NOISE(),
      START("b"),
      UNSEEN(),
      TRY1(),
    ];
    const blocks = foldFeed([...oldest].reverse());
    expect(blocks.map((b) => b.kind)).toEqual(["try", "setup", "line", "line"]);
    expect(blocks.flatMap(linesOf)).toHaveLength(oldest.length);
    expect(new Set(blocks.flatMap(linesOf))).toEqual(new Set(oldest));
  });

  it("a free check, a setup crash and its re-run join the setup; a stop ends it and stays on its own", () => {
    clock = 1000;
    const oldest = [
      START(),
      line("Free check 1 of 1 scored 0.550 on check tasks (no AI, no cost)", { check: 1 }),
      line("Setting up crashed: the grader stopped with an error", { key: "w2.setup.dev", split: "check" }),
      line("Running a check again: it was lost in a restart", { key: "w3.setup.dev" }),
      line("Waiting for its turn to run", { key: "w3.setup.dev" }),
      line("Stopped by you", { reason: "user" }),
      line("Waiting for its turn to run", { key: "w4.setup.dev" }),
    ];
    const blocks = foldFeed([...oldest].reverse());
    expect(blocks.map((b) => b.kind)).toEqual(["line", "line", "setup"]);
    expect(must(setups(blocks)[0]).lines).toHaveLength(5);
    expect(blocks.flatMap(linesOf)).toHaveLength(oldest.length);
  });

  it("self-review 10: a start with no try marker after it folds every later line into its setup", () => {
    clock = 1000;
    const oldest = [
      START(),
      PRACTICE(),
      line("Waiting for its turn to run", { key: "w2.setup.dev" }),
      NOISE(),
    ];
    const blocks = foldFeed([...oldest].reverse());
    expect(blocks.map((b) => b.kind)).toEqual(["setup"]);
    expect(must(setups(blocks)[0]).lines).toEqual([...oldest].reverse());
  });

  it("self-review 4: a setup crash is counted in the words; the line is marked a crash only while it ends on one", () => {
    clock = 1000;
    const crash = () =>
      line("Setting up crashed: the grader stopped with an error", { key: "w2.setup.dev", split: "check" });
    const recovered = loopWith([START(), crash(), PRACTICE(), crash(), NOISE()], [point(1, "start")]);
    const lines = must(setups(foldFeed(recovered.feed))[0]).lines;
    expect(setupLine(recovered, lines)).toBe("Run setup: version 1, 2 crashes");
    expect(setupKind(lines)).toBe("plain");
    clock = 1000;
    const ended = loopWith([START(), PRACTICE(), crash()], [point(1, "start")], { status: "stopped" });
    const endedLines = must(setups(foldFeed(ended.feed))[0]).lines;
    expect(setupLine(ended, endedLines)).toBe("Run setup: version 1, 1 crash");
    expect(setupKind(endedLines)).toBe("crash");
  });
});

/** A run whose try 1 proposes version 2 on version 1 and whose try 2 builds on version 2 while its card waits. */
function cardRun(decision: "none" | "before" | "after", status: ChartPoint["status"]) {
  clock = 1000;
  const card = { version: 2, card: "r:card1" };
  const decided = line("You approved version 2: the loop builds on it now", card);
  const oldest = [
    START(),
    PRACTICE(),
    TRY1(),
    line("Proposed version 2", { version: 2, parent: 1 }),
    line("Version 2 beat version 1 on 8 unseen tasks by more than the noise: waiting for your OK", card),
    line("Try 2 of 3: building on version 2, waiting for your OK", { iteration: 2 }),
    ...(decision === "before" ? [decided] : []),
    line("Proposed version 3", { version: 3, parent: 2 }),
    line("Version 3 rejected by the rules: not better: within noise (0.037)", {
      version: 3,
      gate: "noise_floor",
      reason: "not_better",
    }),
    ...(decision === "after" ? [decided] : []),
  ];
  const turnDown = must(oldest.find((l) => l.details["gate"] === "noise_floor"));
  const detail = loopWith(oldest, [point(1, "start"), point(2, status), point(3, "turned_down", {}, 2)]);
  return { detail, turnDown, index: detail.feed.indexOf(turnDown) };
}

describe("LX3: what the rule compared (ruleReason)", () => {
  const rule = (gate: string, reason: string, version = 2): FeedLine =>
    line(`Version ${String(version)} rejected by the rules`, { version, gate, reason });

  it("the check-score rule names the version the try built on (its proposal's parent)", () => {
    clock = 1000;
    const turnDown = rule("check_score", "not_better_on_check", 3);
    const detail = loopWith(
      [START(), PRACTICE(), TRY1(), line("Proposed version 3", { version: 3, parent: 2 }), turnDown],
      [point(1, "start")],
    );
    expect(ruleReason(detail, turnDown, detail.chart.points)).toBe(
      "not better than version 2 on the check tasks",
    );
    expect(builtOn(detail.feed, detail.feed.indexOf(turnDown), null)).toBe(2);
  });

  it("no proposal line: the latest run's chart point gives the parent; an earlier run says it without a version", () => {
    clock = 1000;
    const turnDown = rule("check_score", "not_better_on_check", 3);
    const detail = loopWith([START(), TRY1(), turnDown], [point(3, "turned_down", {}, 2)]);
    expect(ruleReason(detail, turnDown, detail.chart.points)).toBe(
      "not better than version 2 on the check tasks",
    );
    expect(ruleReason(detail, turnDown, null)).toBe("not better on the check tasks");
  });

  it("the noise floor names the active version and that the noise decided it, for both its codes", () => {
    for (const reason of ["not_better", "within_noise"]) {
      clock = 1000;
      const turnDown = rule("noise_floor", reason);
      const detail = loopWith([START(), PRACTICE(), TRY1(), turnDown], [point(1, "start")]);
      expect(ruleReason(detail, turnDown, detail.chart.points)).toBe(
        "not better than version 1 on the unseen tasks by more than the noise",
      );
      // an earlier run's line (no chart): its own setup still names its start version
      expect(ruleReason(detail, turnDown, null)).toBe(
        "not better than version 1 on the unseen tasks by more than the noise",
      );
    }
  });

  it("the paired check: within the noise reads like the noise floor; not better on average names no noise", () => {
    clock = 1000;
    const within = rule("paired", "within_noise");
    const notBetter = rule("paired", "not_better", 3);
    const detail = loopWith([START(), PRACTICE(), TRY1(), within, notBetter], [point(1, "start")]);
    expect(ruleReason(detail, within, detail.chart.points)).toBe(
      "not better than version 1 on the unseen tasks by more than the noise",
    );
    expect(ruleReason(detail, notBetter, detail.chart.points)).toBe(
      "not better than version 1 on the unseen tasks",
    );
  });

  it("while a card waits the try builds on it, but the rule compared with the active version", () => {
    const { detail, turnDown, index } = cardRun("none", "carded");
    expect(ruleReason(detail, turnDown, detail.chart.points)).toBe(
      "not better than version 1 on the unseen tasks by more than the noise",
    );
    expect(activeAt(detail.feed, index, detail.chart.points)).toBe(1);
  });

  it("an approval before the rule's line makes the approved version the one compared; after it, it does not", () => {
    const before = cardRun("before", "approved");
    expect(ruleReason(before.detail, before.turnDown, before.detail.chart.points)).toBe(
      "not better than version 2 on the unseen tasks by more than the noise",
    );
    const after = cardRun("after", "approved");
    expect(ruleReason(after.detail, after.turnDown, after.detail.chart.points)).toBe(
      "not better than version 1 on the unseen tasks by more than the noise",
    );
  });

  it("a card turned down by you before the rule's line leaves the active version as it was", () => {
    const { detail, turnDown } = cardRun("before", "rejected");
    expect(ruleReason(detail, turnDown, detail.chart.points)).toBe(
      "not better than version 1 on the unseen tasks by more than the noise",
    );
  });

  it("an earlier run can't tell an approval from a turn-down: a decided card leaves the version out", () => {
    const { detail, turnDown, index } = cardRun("before", "approved");
    expect(activeAt(detail.feed, index, null)).toBeNull();
    expect(ruleReason(detail, turnDown, null)).toBe("not better on the unseen tasks by more than the noise");
    // a card only offered by then: the run's start version, from its own setup
    const offered = cardRun("none", "carded");
    expect(ruleReason(offered.detail, offered.turnDown, null)).toBe(
      "not better than version 1 on the unseen tasks by more than the noise",
    );
  });

  it("a feed cut before the run's start: known only when the latest run approved nothing", () => {
    clock = 1000;
    const turnDown = rule("noise_floor", "not_better", 3);
    const nothingApproved = loopWith([TRY1(), turnDown], [point(1, "start"), point(3, "turned_down")]);
    expect(ruleReason(nothingApproved, turnDown, nothingApproved.chart.points)).toBe(
      "not better than version 1 on the unseen tasks by more than the noise",
    );
    const approvedEarlier = loopWith([TRY1(), turnDown], [point(1, "start"), point(2, "approved")]);
    expect(ruleReason(approvedEarlier, turnDown, approvedEarlier.chart.points)).toBe(
      "not better on the unseen tasks by more than the noise",
    );
  });

  it("other reasons read as before", () => {
    clock = 1000;
    const tooLong = rule("budget", "too_long");
    const crash = line("Version 2 crashed: the grader stopped with an error", { version: 2, key: "k" });
    const detail = loopWith([START(), TRY1(), tooLong, crash], [point(1, "start")]);
    expect(ruleReason(detail, tooLong, detail.chart.points)).toBe("it was over the size budget");
    expect(ruleReason(detail, crash, detail.chart.points)).toBeNull();
  });

  it("the approved fixture's try lines: a higher check score marked rejected says what it was compared with", () => {
    const detail = fixture("approved");
    const tries = foldFeed(detail.feed).flatMap((b) => (b.kind === "try" ? [b] : []));
    expect(tries.map((b) => tryText(detail, b.iteration, b.lines))).toEqual([
      "Try 3 of 3: version 4, 0.700 on check days, rejected: not better than version 2 on the unseen days by more than the noise",
      "Try 2 of 3: version 3, 0.600 on check days, rejected: not better than version 2 on the check days",
      "Try 1 of 3: version 2, 0.650 on check days, approved",
    ]);
  });
});

describe("LX3: the realistic loop (two runs, setups, decisions between tries, a restart, the cost cap)", () => {
  const detail = realisticFixture();
  const blocks = foldFeed(detail.feed);
  const latestRun = must(blocks[0]).run;

  it("is shaped like real use: two runs, 30+ lines, overlapping version numbers, a restart and the cap reached", () => {
    expect(detail.feed.length).toBeGreaterThanOrEqual(30);
    expect(detail.feed.filter((l) => typeof l.details["run_id"] === "string")).toHaveLength(2);
    expect(detail.feed.some((l) => l.details["reason"] === "cost_cap")).toBe(true);
    expect(detail.feed.some((l) => l.text.includes("lost in a restart"))).toBe(true);
    const proposals = detail.feed.filter((l) => l.text.startsWith("Proposed version 2"));
    expect(proposals).toHaveLength(2); // version 2 of each run
    // newest first throughout
    const times = detail.feed.map((l) => l.at);
    expect([...times].sort((a, b) => b - a)).toEqual(times);
  });

  it("folds to one setup line per run, the tries as LX2, and loses no line", () => {
    expect(setups(blocks).map((b) => b.run)).toEqual([2, 1]);
    for (const s of setups(blocks)) expect(s.lines.at(-1)?.details["run_id"]).toEqual(expect.any(String));
    expect(
      blocks.flatMap((b) => (b.kind === "try" ? [`${String(b.run)}.${String(b.iteration)}`] : [])),
    ).toEqual(["2.3", "2.2", "2.1", "1.3", "1.2", "1.1"]);
    const all = blocks.flatMap(linesOf);
    expect(all).toHaveLength(detail.feed.length);
    expect(new Set(all)).toEqual(new Set(detail.feed));
    // what stays loose: the two stops and the approval made while the next try ran
    expect(blocks.filter((b) => b.kind === "line").map((b) => linesOf(b)[0]?.text.split(":")[0])).toEqual([
      "Stopped",
      "You approved version 2",
      "Stopped",
    ]);
  });

  it("each folded line in words: the setups, the tries with what each rule compared", () => {
    const words = blocks.map((b) =>
      b.kind === "setup"
        ? setupLine(detail, b.lines, b.run === latestRun)
        : b.kind === "try"
          ? tryText(detail, b.iteration, b.lines, b.run === latestRun)
          : (linesOf(b)[0]?.text ?? ""),
    );
    expect(words).toEqual([
      "Stopped: 3 tries done",
      "Try 3 of 3: version 4, 0.700 on check days, rejected: not better than version 2 on the unseen days by more than the noise",
      // a try sits where its first line happened: the approval came while try 2 ran, after it began
      "You approved version 2: the loop builds on it now (making it live is a separate step)",
      "Try 2 of 3: version 3, 0.600 on check days, rejected: not better than version 2 on the check days",
      "Try 1 of 3: version 2, 0.650 on check days, approved",
      "Run setup: version 1, 0.600 practice, 0.600 check (3 runs), 0.620 unseen",
      "Stopped: the next step would pass the cost cap ($2.70 spent of $3.00)",
      "Try 3 of an earlier run: version 4, rejected: not better than version 1 on the unseen days by more than the noise",
      "Try 2 of an earlier run: version 3, crashed",
      "Try 1 of an earlier run: version 2, sent to you for an OK",
      "Run setup of an earlier run: version 1, 1 crash",
    ]);
  });

  it("on the page: each setup is one line that opens to its lines, newest first, the start at the bottom", async () => {
    renderWithData(<LoopBody detail={detail} privacy="off" now={must(detail.feed[0]).at + 5} />);
    const feed = screen.getByRole("list", { name: "Activity, newest first" });
    const items = [...feed.querySelectorAll<HTMLElement>(":scope > li[data-setup]")];
    expect(items.map((li) => li.getAttribute("data-run"))).toEqual(["2", "1"]);
    const earlier = must(items[1]);
    const fold = must(earlier.querySelector("details"));
    expect(fold).not.toHaveAttribute("open");
    await userEvent.setup().click(must(earlier.querySelector("summary")));
    expect(fold).toHaveAttribute("open");
    const steps = within(earlier).getByRole("list", { name: "Run setup (earlier run), newest first" });
    expect(
      [...steps.querySelectorAll(":scope > li")].map(
        (li) => li.querySelector(":scope > div > span")?.textContent,
      ),
    ).toEqual([
      "Scored version 1 on unseen days: 0.610",
      "Measured the noise: version 1 scored 3 times on check days (average 0.600)",
      "Running a check again: it was lost in a restart",
      "Setting up crashed: the grader stopped with an error",
      "Scored version 1 on practice days: 0.600",
      "Free check 1 of 1 scored 0.550 on check days (no AI, no cost)",
      "Started: improving version 1 for up to 5 tries; cost cap $3.00",
    ]);
    // the crash inside keeps its mark
    expect(within(steps).getByText("Setting up crashed: the grader stopped with an error")).toHaveAttribute(
      "data-kind",
      "crash",
    );
  });
});
