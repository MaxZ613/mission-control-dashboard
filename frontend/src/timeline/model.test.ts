import { describe, expect, it } from "vitest";
import {
  budgetOf,
  buildTimeline,
  cents,
  eventText,
  glanceText,
  hiddenText,
  loopEvents,
  loopLine,
  loopName,
  MONTHLY_BUDGET_USD,
  moneyText,
  perApprovedText,
  waitText,
  type TimelineEvent,
} from "./model";
import {
  answer,
  loop,
  noon,
  REALISTIC,
  REALISTIC_HEAVY,
  REALISTIC_NOW_MS,
  REPO_A,
  REPO_B,
  must,
  version,
  vid,
} from "./testing";
import { timelineSchema } from "./api";

// U3 review 2: the realistic answer's "now" is fixed in UTC and months are the viewer's own, so its month figures are
// pinned to one zone (Vitest runs each file in its own process; the tidy cases use local times and hold in any zone).
process.env.TZ = "America/New_York";

/*
 * Stage 5.2 U3 (plan §10, §11, §12 Q5): the timeline and the cost meter, worked out from the served answer. Tidy cases
 * first (one rule each), then the realistic answer (tools/demo_timeline.py at a fixed "now").
 */

const NOW = new Date(2026, 11, 18, 9, 0).getTime(); // 18 Dec, local
const kinds = (events: readonly TimelineEvent[]) => events.map((e) => e.kind);

/** One loop with each event kind, on 10 and 12 Dec. */
function everyKind() {
  return answer(
    [
      loop({
        active: vid(1),
        versions: [version(1, noon(2026, 12, 10, 9), 0.4), version(2, noon(2026, 12, 10, 11), 0.6)],
        approvals: [{ id: vid(2), number: 2, run_id: "run-1", at: noon(2026, 12, 10, 12) }],
        active_line: [
          { id: vid(1), number: 1, at: noon(2026, 12, 10, 8) },
          { id: vid(2), number: 2, at: noon(2026, 12, 12, 9) },
          { id: vid(1), number: 1, at: noon(2026, 12, 12, 15) },
        ],
        stops: [{ at: noon(2026, 12, 12, 16), run_id: "run-1", reason: "cost_cap" }],
      }),
    ],
    [{ repo: REPO_A, run_id: "run-1", usd: 1.45, at: noon(2026, 12, 10, 7) }],
  );
}

describe("a loop's events", () => {
  it("has each kind, oldest first: the run's other spend, go-live, versions, approval, go-live, revert, stop", () => {
    const data = everyKind();
    const events = loopEvents(must(data.loops[0]), data.run_spend);
    expect(kinds(events)).toEqual([
      "spend",
      "go_live",
      "version",
      "version",
      "approval",
      "go_live",
      "revert",
      "stop",
    ]);
    expect(events.map(eventText)).toEqual([
      "setup and other tries · $0.45",
      "version 1 went live",
      "version 1 proposed · $0.40",
      "version 2 proposed · $0.60",
      "version 2 approved",
      "version 2 went live",
      "put back to version 1",
      "stopped: cost cap reached",
    ]);
  });

  it("a line for the version already live is no move (the collector repeats it on each record change)", () => {
    const l = loop({
      active_line: [
        { id: vid(1), number: 1, at: 100 },
        { id: vid(1), number: 1, at: 110 },
        { id: vid(1), number: 1, at: 120 },
        { id: vid(2), number: 2, at: 200 },
        { id: vid(2), number: 2, at: 210 },
        { id: vid(1), number: 1, at: 300 },
        { id: vid(1), number: 1, at: 310 },
      ],
    });
    const events = loopEvents(l, []);
    expect(kinds(events)).toEqual(["go_live", "go_live", "revert"]);
    expect(events.map((e) => e.at)).toEqual([100, 200, 300]);
  });

  it("a version live before is a revert whatever order the active line comes in", () => {
    const l = loop({
      active_line: [
        { id: vid(1), number: 1, at: 300 },
        { id: vid(1), number: 1, at: 100 },
        { id: vid(2), number: 2, at: 200 },
      ],
    });
    expect(kinds(loopEvents(l, []))).toEqual(["go_live", "go_live", "revert"]);
  });

  it("charges a run only what its versions don't carry, never a negative amount", () => {
    const l = loop({ versions: [version(1, 100, 2.0, "run-1"), version(2, 110, 1.0, "run-2")] });
    const events = loopEvents(l, [
      { repo: REPO_A, run_id: "run-1", usd: 1.5, at: 90 }, // less than its version: nothing more
      { repo: REPO_A, run_id: "run-2", usd: 1.25, at: 95 },
      { repo: REPO_B, run_id: "run-3", usd: 9, at: 95 }, // another loop's run
      { repo: REPO_A, run_id: "run-4", usd: null, at: 95 }, // no spend served: no event
    ]);
    expect(events.filter((e) => e.kind === "spend").map((e) => e.usd)).toEqual([0.25]);
    // float residue (0.30000000000000004 - 0.3) is no spend
    const residue = loopEvents(
      loop({ versions: [version(1, 100, 0.1, "run-9"), version(2, 101, 0.2, "run-9")] }),
      [{ repo: REPO_A, run_id: "run-9", usd: 0.30000000000000004 + 1e-12, at: 90 }],
    );
    expect(residue.filter((e) => e.kind === "spend")).toEqual([]);
  });

  it("each stop reason in fixed words; a version without a number", () => {
    const words = (
      ["iterations", "plateau", "cost_cap", "wall", "user", "crashes", "unseen_used_up"] as const
    ).map((reason) => eventText({ kind: "stop", repo: REPO_A, at: 1, number: null, usd: null, reason }));
    expect(words).toEqual([
      "stopped: all tries done",
      "stopped: versions kept being turned down",
      "stopped: cost cap reached",
      "stopped: time limit reached",
      "stopped by you",
      "stopped: too many crashes",
      "stopped: the unseen set has been scored as often as it safely can be; a fresh set is needed",
    ]);
    expect(eventText({ kind: "go_live", repo: REPO_A, at: 1, number: null, usd: null, reason: null })).toBe(
      "a version went live",
    );
    expect(eventText({ kind: "revert", repo: REPO_A, at: 1, number: null, usd: null, reason: null })).toBe(
      "put back to a version",
    );
  });
});

describe("money", () => {
  it("rounds half up at the served decimal value, two decimals, thousands separators", () => {
    expect(moneyText(2.675)).toBe("$2.68");
    expect(moneyText(1.005)).toBe("$1.01");
    expect(moneyText(0.004)).toBe("$0.00");
    expect(moneyText(0.1 + 0.2)).toBe("$0.30");
    expect(moneyText(4.1)).toBe("$4.10");
    expect(moneyText(1234.5)).toBe("$1,234.50");
    expect(cents(24.599999)).toBe(24.6);
  });

  it("a missing cost field is left out, never shown as $0.00", () => {
    const data = answer([loop({ versions: [version(1, noon(2026, 12, 10), null)] })]);
    const view = buildTimeline(data, "off", NOW);
    expect(eventText(must(must(view.days[0]).events[0]))).toBe("version 1 proposed");
    expect(must(view.days[0]).spendUsd).toBeNull();
    expect(must(view.loops[0]).spendUsd).toBeNull();
    expect(loopLine(must(view.loops[0]))).toBe("no version live · none approved");
    expect(view.month.spendUsd).toBeNull();
    expect(glanceText(view.month, budgetOf(view.month.spendUsd))).toBe(
      "This month: 0 approved, nothing spent yet",
    );
    expect(hiddenText(must(view.days[0]).events)).toBe("1 new version");
  });

  it("a real $0.00 cost is shown (it was served)", () => {
    const view = buildTimeline(answer([loop({ versions: [version(1, noon(2026, 12, 10), 0)] })]), "off", NOW);
    expect(eventText(must(must(view.days[0]).events[0]))).toBe("version 1 proposed · $0.00");
    expect(must(view.days[0]).spendUsd).toBe(0);
  });
});

describe("cost per approved improvement this month", () => {
  const withApprovals = (n: number, spend = 12.3) =>
    buildTimeline(
      answer([
        loop({
          versions: [version(1, noon(2026, 12, 5), spend)],
          approvals: Array.from({ length: n }, (_, i) => ({
            id: vid(i + 1),
            number: i + 1,
            run_id: "run-1",
            at: noon(2026, 12, 6 + i),
          })),
        }),
      ]),
      "off",
      NOW,
    ).month;

  it("at 0 approved says so (no division by zero, no Infinity)", () => {
    const month = withApprovals(0);
    expect(month.perApprovedUsd).toBeNull();
    expect(perApprovedText(month)).toBe("No approved improvement yet this month");
  });

  it("at 1 approved is the month's spend", () => {
    expect(perApprovedText(withApprovals(1))).toBe("1 approved · $12.30 per approved improvement this month");
  });

  it("at many approved divides the month's spend", () => {
    expect(perApprovedText(withApprovals(3))).toBe("3 approved · $4.10 per approved improvement this month");
    expect(withApprovals(7).approved).toBe(7);
  });

  it("an approval last month or with no time is not this month's", () => {
    const view = buildTimeline(
      answer([
        loop({
          versions: [version(1, noon(2026, 12, 5), 3)],
          approvals: [
            { id: vid(1), number: 1, run_id: "run-1", at: noon(2026, 11, 30) },
            { id: vid(2), number: 2, run_id: "run-1", at: null },
          ],
        }),
      ]),
      "off",
      NOW,
    );
    expect(view.month.approved).toBe(0);
    expect(must(view.loops[0]).approved).toBe(2);
    expect(view.undated.map((e) => e.kind)).toEqual(["approval"]);
  });

  it("approvals with no cost recorded this month give no figure, not $0.00", () => {
    const view = buildTimeline(
      answer([loop({ approvals: [{ id: vid(1), number: 1, run_id: "run-1", at: noon(2026, 12, 5) }] })]),
      "off",
      NOW,
    );
    expect(perApprovedText(view.month)).toBe("1 approved · no cost recorded this month");
  });
});

describe("the bar against the monthly budget", () => {
  it("is $500 a month (plan §12 Q5)", () => {
    expect(MONTHLY_BUDGET_USD).toBe(500);
  });

  it("at 0 %", () => {
    expect(budgetOf(0)).toEqual({
      level: "ok",
      fill: 0,
      percent: 0,
      text: "$0.00 of the $500.00 monthly budget (0%)",
    });
    expect(budgetOf(null)).toEqual({
      level: "ok",
      fill: 0,
      percent: 0,
      text: "Nothing spent this month (budget $500.00)",
    });
  });

  it("at 79 % (and just under 80 %) is plain, and never reads 80 %", () => {
    expect(budgetOf(395)).toMatchObject({
      level: "ok",
      percent: 79,
      text: "$395.00 of the $500.00 monthly budget (79%)",
    });
    expect(budgetOf(399.99)).toMatchObject({ level: "ok", percent: 79 });
  });

  it("at 80 % warns", () => {
    expect(budgetOf(400)).toEqual({
      level: "warn",
      fill: 0.8,
      percent: 80,
      text: "$400.00 of the $500.00 monthly budget (80%): getting close to it",
    });
    expect(budgetOf(399.996).level).toBe("warn"); // rounds to $400.00: the words and the state agree
  });

  it("at 100 % says it is used up", () => {
    expect(budgetOf(500)).toEqual({
      level: "over",
      fill: 1,
      percent: 100,
      text: "The $500.00 monthly budget is used up ($500.00 spent)",
    });
  });

  it("at 130 % says by how much, with the bar full", () => {
    expect(budgetOf(650)).toEqual({
      level: "over",
      fill: 1,
      percent: 130,
      text: "Over the $500.00 monthly budget by $150.00 ($650.00 spent)",
    });
  });

  it("the glance line names the share once past 80 %", () => {
    const month = { key: "2026-12", spendUsd: 412, approved: 6, perApprovedUsd: 412 / 6 };
    expect(glanceText(month, budgetOf(412))).toBe("This month: 6 approved, $412.00 spent (82% of budget)");
    expect(glanceText({ ...month, spendUsd: 24.6 }, budgetOf(24.6))).toBe(
      "This month: 6 approved, $24.60 spent",
    );
  });
});

describe("the wait median", () => {
  it("says not measured yet without a median", () => {
    expect(waitText(null)).toBe("How long agents waited for you: not measured yet");
  });

  it("in minutes, under a minute, or hours", () => {
    expect(waitText(210)).toBe("Agents waited a median 4 min for you this week");
    expect(waitText(180)).toBe("Agents waited a median 3 min for you this week");
    expect(waitText(20)).toBe("Agents waited a median under a minute for you this week");
    expect(waitText(2 * 3600)).toBe("Agents waited a median 2.0 h for you this week");
  });
});

describe("the loop's name at each privacy level (plan §11)", () => {
  const full = {
    repo: "h:0a1b2c3d4e5f6071",
    name: "calendar",
    goal: "Schedules your day",
    repo_name: "mc-loop-cal",
  };

  it("off: the goal (free text); semi and full: the declared name (a label)", () => {
    expect(loopName(full, "off")).toBe("Schedules your day");
    expect(loopName(full, "semi")).toBe("calendar");
    expect(loopName(full, "full")).toBe("calendar");
  });

  it("never shows a goal at semi or full, even one the collector sent", () => {
    const sent = { ...full, name: null };
    expect(loopName(sent, "semi")).toBe("mc-loop-cal");
    expect(loopName(sent, "full")).toBe("An unnamed loop (0a1b2c3d)");
  });

  it("with no name: the repo's name at off and semi, its hash at full", () => {
    const bare = { ...full, name: null, goal: null };
    expect(loopName(bare, "off")).toBe("mc-loop-cal");
    expect(loopName(bare, "semi")).toBe("mc-loop-cal");
    expect(loopName({ ...bare, repo_name: null }, "off")).toBe("An unnamed loop (0a1b2c3d)");
  });

  it("the view uses it", () => {
    const data = answer([loop()]);
    expect(must(buildTimeline(data, "off", NOW).loops[0]).name).toBe("Schedules your day");
    expect(must(buildTimeline(data, "full", NOW).loops[0]).name).toBe("calendar");
  });
});

describe("days and the month", () => {
  it("groups by the viewer's day, newest day and newest event first, each day's spend summed", () => {
    const view = buildTimeline(everyKind(), "off", NOW);
    expect(view.days.map((d) => d.key)).toEqual(["2026-12-12", "2026-12-10"]);
    expect(kinds(must(view.days[0]).events)).toEqual(["stop", "revert", "go_live"]);
    expect(must(view.days[1]).spendUsd).toBeCloseTo(1.45);
    expect(must(view.days[0]).spendUsd).toBeNull();
  });

  it("keeps events with no time apart (counted, never dropped)", () => {
    const view = buildTimeline(answer([loop({ versions: [version(1, null, 0.5)] })]), "off", NOW);
    expect(view.days).toEqual([]);
    expect(view.undated).toHaveLength(1);
    expect(view.totalUsd).toBe(0.5);
    expect(view.month.spendUsd).toBeNull(); // not dated: not this month's
  });

  it("this month ends at the local month boundary", () => {
    const data = answer([
      loop({
        versions: [version(1, noon(2026, 11, 30, 23, 30), 1), version(2, noon(2026, 12, 1, 0, 30), 2)],
      }),
    ]);
    expect(buildTimeline(data, "off", NOW).month).toMatchObject({ key: "2026-12", spendUsd: 2 });
    expect(buildTimeline(data, "off", new Date(2026, 10, 30, 23, 59).getTime()).month).toMatchObject({
      key: "2026-11",
      spendUsd: 1,
    });
  });
});

describe("the realistic answer (three loops over five weeks, 1 Dec in the middle)", () => {
  const view = buildTimeline(REALISTIC, "off", REALISTIC_NOW_MS);

  it("totals add up: days + undated = loops = the served costs", () => {
    const sum = (xs: (number | null)[]) => xs.reduce<number>((a, b) => a + (b ?? 0), 0);
    const days = sum(view.days.map((d) => d.spendUsd)) + sum(view.undated.map((e) => e.usd));
    const loops = sum(view.loops.map((l) => l.spendUsd));
    // independently: every kept run's whole spend, plus the versions of runs no longer kept
    const kept = new Set(REALISTIC.run_spend.map((r) => r.run_id));
    const served =
      sum(REALISTIC.run_spend.map((r) => r.usd)) +
      sum(
        REALISTIC.loops.flatMap((l) =>
          l.versions.filter((v) => v.run_id === null || !kept.has(v.run_id)).map((v) => v.cost_usd),
        ),
      );
    expect(cents(days)).toBe(17.54);
    expect(cents(loops)).toBe(17.54);
    expect(cents(view.totalUsd ?? 0)).toBe(cents(served));
  });

  it("nothing lost: every version, approval, active-line step, stop and run spend is an event", () => {
    const listed = view.days.reduce((n, d) => n + d.events.length, 0) + view.undated.length;
    expect(listed).toBe(view.loops.reduce((n, l) => n + l.events, 0));
    const versions = REALISTIC.loops.reduce((n, l) => n + l.versions.length, 0);
    const all = [...view.days.flatMap((d) => d.events), ...view.undated];
    expect(all.filter((e) => e.kind === "version")).toHaveLength(versions);
    expect(all.filter((e) => e.kind === "revert")).toHaveLength(1);
    expect(all.filter((e) => e.kind === "stop").map((e) => e.reason)).toEqual(
      expect.arrayContaining(["plateau", "cost_cap", "user", "iterations"]),
    );
  });

  it("this month (December): 2 approved, $8.00 spent, $4.00 per approved improvement, under budget", () => {
    expect(view.month).toEqual({
      key: "2026-12",
      spendUsd: expect.closeTo(8, 6) as number,
      approved: 2,
      perApprovedUsd: expect.closeTo(4, 6) as number,
    });
    expect(glanceText(view.month, budgetOf(view.month.spendUsd))).toBe("This month: 2 approved, $8.00 spent");
    expect(budgetOf(view.month.spendUsd).level).toBe("ok");
  });

  it("the loop stopped at its cost cap never had an approval; the history-only repo is named by its hash", () => {
    const byName = new Map(view.loops.map((l) => [l.name, l]));
    expect(loopLine(must(byName.get("Keeps the test pipeline fast")))).toBe(
      "no version live · none approved · $8.00 spent",
    );
    expect(loopLine(must(byName.get("Schedules your day to match your calendar")))).toBe(
      "version 9 live · 3 approved · $7.09 spent",
    );
    const orphan = must(byName.get("An unnamed loop (0a1b2c3d)"));
    expect(orphan.historyIncomplete).toBe(true);
    expect(orphan.spendUsd).toBeCloseTo(0.2); // its second version's cost was not recorded
  });

  it("at full privacy no goal or repo name is shown", () => {
    const names = buildTimeline(REALISTIC, "full", REALISTIC_NOW_MS).loops.map((l) => l.name);
    expect(names).toEqual(["An unnamed loop (0a1b2c3d)", "calendar", "pipeline", "tests"]);
  });

  it("with the heavy loop the meter warns", () => {
    const heavy = buildTimeline(REALISTIC_HEAVY, "off", REALISTIC_NOW_MS);
    expect(heavy.month.approved).toBe(3);
    expect(budgetOf(heavy.month.spendUsd).text).toBe(
      "$438.00 of the $500.00 monthly budget (87%): getting close to it",
    );
  });
});

describe("5.2 FX1: a stop at the grader pin's cap on unseen looks", () => {
  it("parses in the timeline's answer and reads in fixed words", () => {
    const answer = structuredClone(REALISTIC);
    const withStops = must(answer.loops.find((l) => l.stops.length > 0));
    withStops.stops[0] = { ...must(withStops.stops[0]), reason: "unseen_used_up" };
    const parsed = timelineSchema.parse(answer);
    expect(parsed.loops.some((l) => l.stops.some((s) => s.reason === "unseen_used_up"))).toBe(true);
    expect(
      eventText({ kind: "stop", repo: REPO_A, at: 1, number: null, usd: null, reason: "unseen_used_up" }),
    ).toBe("stopped: the unseen set has been scored as often as it safely can be; a fresh set is needed");
  });
});
