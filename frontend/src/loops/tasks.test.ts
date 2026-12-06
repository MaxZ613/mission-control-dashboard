import { describe, expect, it } from "vitest";
import { formatDate } from "@/shell/Header";
import { clockTime } from "@/lib/format";
import { loopDetailSchema, loopRowSchema, type Approved, type LoopDetail, type LoopRow } from "./api";
import {
  bestText,
  bestUnseen,
  cardLoopText,
  endText,
  groupTasks,
  isNow,
  latestStartText,
  matchRepo,
  runDateText,
  taskKey,
  topScoreText,
  totalsText,
} from "./tasks";
import { FIXTURE_ROWS, fixture, must, optionsBody, rowOf } from "./testing";

/* s5-loops-list: the pure parts of the task cards (grouping, matching, the best-so-far and history words). */

const approved = (version: number | null, unseen: number | null): Approved => ({
  commit: "a".repeat(40),
  version,
  unseen,
});

/** A detail whose start point is version `version` with the unseen average `mean` (the repeats loop starts at 5). */
function startingAt(version: number, mean: number | null, direction: "max" | "min" = "max"): LoopDetail {
  const d = structuredClone(fixture("repeats"));
  d.loop.direction = direction;
  d.chart.points = d.chart.points.map((p) =>
    p.status === "start" ? { ...p, version, unseen_mean: mean } : p,
  );
  return d;
}

describe("grouping the runs into tasks", () => {
  it("7 calendar runs, 2 pipeline runs and 1 arithmetic run (5.2 D4) make 3 tasks, the newest activity first", () => {
    const tasks = groupTasks(FIXTURE_ROWS);
    expect(tasks.map((t) => [t.name, t.runs.length])).toEqual([
      ["calendar", 7],
      ["pipeline", 2],
      ["arithmetic", 1],
    ]);
    const cal = must(tasks[0]);
    expect(cal.now.map((r) => r.run_id)).toEqual(
      [rowOf("setting-up"), rowOf("pending"), rowOf("repeats")].map((r) => r.run_id),
    );
    expect(cal.ended.map((r) => r.run_id)).toEqual(
      [rowOf("crash-streak"), rowOf("approved"), rowOf("plateau"), rowOf("stopped-by-you")].map(
        (r) => r.run_id,
      ),
    );
  });

  it("a task with something on now comes before an idle one, else the newest run's place decides", () => {
    const idleFirst = [rowOf("crash-streak"), rowOf("mid-loop")]; // the calendar run ended, the pipeline one runs
    expect(groupTasks(idleFirst).map((t) => t.name)).toEqual(["pipeline", "calendar"]);
    const bothIdle = [
      rowOf("approved"),
      { ...rowOf("mid-loop"), status: "stopped" as const, stop_reason: "user" as const },
    ];
    expect(groupTasks(bothIdle).map((t) => t.name)).toEqual(["calendar", "pipeline"]);
  });

  it("the task is the pair: the same name with another goal, or another name with the same goal, are 2 cards", () => {
    const base = rowOf("crash-streak");
    const otherGoal = { ...rowOf("approved"), goal: "Schedules your week" };
    expect(groupTasks([base, otherGoal]).map((t) => [t.name, t.goal])).toEqual([
      ["calendar", base.goal],
      ["calendar", "Schedules your week"],
    ]);
    const otherName = { ...rowOf("approved"), name: "calendar-b" };
    const tasks = groupTasks([base, otherName]);
    expect(tasks.map((t) => [t.name, t.goal])).toEqual([
      ["calendar", base.goal],
      ["calendar-b", base.goal],
    ]);
    expect(new Set(tasks.map((t) => t.key)).size).toBe(2); // their History folds are remembered apart
  });
  it("a stopped run whose card still waits stays on now, not in the history", () => {
    const waiting = { ...rowOf("pending"), status: "stopped" as const, stop_reason: "iterations" as const };
    expect(isNow(waiting)).toBe(true);
    expect(must(groupTasks([waiting])[0]).ended).toEqual([]);
  });

  it("the task key is a stable hashed word (no goal text is stored)", () => {
    const key = taskKey("calendar", "Schedules your day to match your calendar");
    expect(key).toMatch(/^task:[0-9a-f]{8}$/);
    expect(taskKey("calendar", "Schedules your day to match your calendar")).toBe(key);
    expect(taskKey("calendar", "Another goal")).not.toBe(key);
  });

  it("totals add up every run's spend", () => {
    const rows = [rowOf("crash-streak"), rowOf("approved")];
    const sum = rows.reduce((s, r) => s + r.spent_usd, 0);
    expect(totalsText({ runs: rows })).toBe(`2 runs · $${sum.toFixed(2)} spent all time`);
    expect(totalsText({ runs: [rowOf("approved")] })).toMatch(/^1 run · /);
  });
});

describe("matching a task to an options repo", () => {
  const task = { name: "calendar", goal: "Schedules your day to match your calendar" };
  const repo = must(optionsBody().repos[0]);

  it("by equal name and goal", () => {
    const options = optionsBody({ repos: [{ ...repo, name: "calendar" }] });
    expect(matchRepo(task, options)?.id).toBe(repo.id);
  });

  it("C9: a task without its goal matches on the name alone (still none for several)", () => {
    const named = { name: "calendar", goal: null };
    const options = optionsBody({ repos: [{ ...repo, name: "calendar" }] });
    expect(matchRepo(named, options)?.id).toBe(repo.id);
    const twice = [
      { ...repo, name: "calendar" },
      { ...repo, id: "h:c0ffee00c0ffee09", name: "calendar", goal: "Another goal" },
    ];
    expect(matchRepo(named, optionsBody({ repos: twice }))).toBeNull();
    expect(matchRepo(task, optionsBody({ repos: twice }))?.id).toBe(repo.id);
  });

  it("none for no match, a hidden name, several matches or no options yet", () => {
    expect(matchRepo(task, optionsBody())).toBeNull(); // the names differ
    expect(matchRepo(task, optionsBody({ repos: [{ ...repo, name: null }] }))).toBeNull();
    const twice = [
      { ...repo, name: "calendar" },
      { ...repo, id: "h:c0ffee00c0ffee09", name: "calendar" },
    ];
    expect(matchRepo(task, optionsBody({ repos: twice }))).toBeNull();
    expect(matchRepo(task, undefined)).toBeNull();
  });
});

describe("the approved version and the latest start", () => {
  it("C9 U-4: the approved version's line, with its score, without one, unnumbered, or none", () => {
    expect(bestText(approved(3, 0.665), "unseen days")).toBe("Version 3, 0.665 on unseen days");
    expect(bestText(approved(3, null), "unseen days")).toBe("Version 3 (no unseen score recorded)");
    expect(bestText(approved(null, 0.5), "unseen days")).toBe(
      "A version (number not known), 0.500 on unseen days",
    );
    expect(bestText(null, "unseen days")).toBe("None yet");
  });

  it("shown when the newest run's start beats the approved score under another number", () => {
    expect(latestStartText(startingAt(6, 0.717), approved(3, 0.665), "unseen days")).toBe(
      "Latest start: v6, 0.717 on unseen days (not approved)",
    );
    expect(latestStartText(startingAt(6, 0.4, "min"), approved(3, 0.5), "unseen tasks")).toBe(
      "Latest start: v6, 0.400 on unseen tasks (not approved)",
    );
  });

  it("skipped in every other case", () => {
    const u = "unseen days";
    expect(latestStartText(startingAt(3, 0.717), approved(3, 0.665), u)).toBeNull(); // same number, newer grader
    expect(latestStartText(startingAt(6, 0.6), approved(3, 0.665), u)).toBeNull(); // not better
    expect(latestStartText(startingAt(6, 0.665), approved(3, 0.665), u)).toBeNull(); // equal
    expect(latestStartText(startingAt(6, 0.6, "min"), approved(3, 0.5), u)).toBeNull(); // lower is better: worse
    expect(latestStartText(startingAt(6, null), approved(3, 0.665), u)).toBeNull(); // no start score yet
    expect(latestStartText(startingAt(6, 0.717), approved(3, null), u)).toBeNull(); // no approved score
    expect(latestStartText(startingAt(6, 0.717), approved(null, 0.665), u)).toBeNull(); // approved number unknown
    expect(latestStartText(startingAt(6, 0.717), null, u)).toBeNull();
    expect(latestStartText(undefined, approved(3, 0.665), u)).toBeNull(); // the detail has not come
    const noStart = structuredClone(fixture("repeats"));
    noStart.chart.points = noStart.chart.points.filter((p) => p.status !== "start");
    expect(latestStartText(noStart, approved(3, 0.665), u)).toBeNull();
  });
});

describe("C9 U-2: a Needs you card's loop line", () => {
  it("the loop's name, its goal and when the run started (D9 P-7: two loops with like goals are told apart)", () => {
    const d = fixture("approved");
    expect(cardLoopText(d)).toBe(`${d.loop.name}: ${d.loop.goal ?? ""} · started ${must(runDateText(d))}`);
    expect(cardLoopText(d)).toMatch(/^calendar: Schedules your day to match your calendar · started /);
    // a goal that is the name itself is said once
    expect(cardLoopText({ ...d, loop: { ...d.loop, goal: d.loop.name } })).toBe(
      `${d.loop.name} · started ${must(runDateText(d))}`,
    );
  });

  it("the loop's name when the goal is not served (privacy semi and full), and no date without a start or a feed", () => {
    const d = fixture("approved");
    const hidden = { ...d, loop: { ...d.loop, goal: null }, feed: [] };
    expect(cardLoopText(hidden)).toBe(`${d.loop.name} · started ${must(runDateText(d))}`); // C9 E-5: started_at
    expect(cardLoopText({ ...hidden, started_at: null })).toBe(d.loop.name);
  });

  it("a task with no goal is keyed and titled by its name alone", () => {
    const row = { ...rowOf("approved"), goal: null };
    const [task] = groupTasks([row]);
    expect(task?.goal).toBeNull();
    expect(task?.key).toBe(taskKey(row.name, null));
    expect(taskKey(row.name, null)).not.toBe(taskKey(row.name, "x"));
  });
});

describe("a history line's words", () => {
  it("C9 E-5: the date is the run's started_at, in the header's style with the time, even with no feed", () => {
    const d = fixture("approved");
    expect(d.started_at).toBe(Math.min(...d.feed.map((l) => l.at))); // the fixture's run logged its start at once
    const start = must(d.started_at) - 7200; // a long run: the newest 200 lines began after it started
    const early = { ...d, started_at: start };
    expect(runDateText(early)).toBe(`${formatDate(new Date(start * 1000))}, ${clockTime(start)}`);
    expect(runDateText({ ...early, feed: [] })).toBe(runDateText(early));
    expect(runDateText({ started_at: start })).toBe(runDateText(early)); // a list row alone (no detail yet)
  });

  it("an older collector (no started_at, or null): the run's first feed line, else no date", () => {
    const d = fixture("approved");
    const first = Math.min(...d.feed.map((l) => l.at));
    const fromFeed = `${formatDate(new Date(first * 1000))}, ${clockTime(first)}`;
    const old: Omit<LoopDetail, "started_at"> = structuredClone(d);
    delete (old as Partial<LoopDetail>).started_at;
    expect(runDateText(old)).toBe(fromFeed);
    expect(runDateText({ ...d, started_at: null })).toBe(fromFeed);
    expect(runDateText({ ...old, feed: [] })).toBeNull();
    expect(runDateText({ started_at: null })).toBeNull();
    // the schema keeps it optional: an older collector's row and detail still parse
    const oldRow: Partial<LoopRow> = structuredClone(rowOf("approved"));
    delete oldRow.started_at;
    expect(loopRowSchema.parse(oldRow).started_at).toBeUndefined();
    expect(loopRowSchema.parse({ ...oldRow, started_at: null }).started_at).toBeNull();
    expect(loopRowSchema.safeParse({ ...oldRow, started_at: -1 }).success).toBe(false);
    expect(loopDetailSchema.parse(old).started_at).toBeUndefined();
    expect(loopDetailSchema.parse(d).started_at).toBe(d.started_at);
  });

  it("the best unseen score among the run's points that passed, and its version, for its direction", () => {
    // version 4 scored highest (0.685) but the rules rejected it: the top score is version 2's, the approved one
    const top = bestUnseen(fixture("approved"));
    expect(top?.score).toBeCloseTo(0.68);
    expect(top?.version).toBe(2);
    expect(
      bestUnseen({ ...fixture("approved"), loop: { ...fixture("approved").loop, direction: "min" } })?.score,
    ).toBe(0.62);
    expect(bestUnseen(fixture("setting-up"))).toBeNull();
  });

  it("C9 U-1: a version rejected by the rules, crashed or turned down by you is never a run's top score", () => {
    const d = structuredClone(fixture("approved"));
    for (const status of ["turned_down", "crashed", "rejected"] as const) {
      d.chart.points = d.chart.points.map((p) => (p.version === 2 ? { ...p, status, unseen_mean: 0.99 } : p));
      expect(bestUnseen(d)?.version).not.toBe(2);
    }
    d.chart.points = d.chart.points.map((p) => ({ ...p, status: "turned_down" as const }));
    expect(bestUnseen(d)).toBeNull();
  });

  it("C9 U-4: a top score, never called best; tagged against the approved version when that is known", () => {
    const top = { version: 4, score: 0.685 };
    expect(topScoreText(top, approved(2, 0.68), "unseen days")).toBe(
      "top score 0.685 on unseen days (not approved)",
    );
    expect(topScoreText(top, null, "unseen days")).toBe("top score 0.685 on unseen days (not approved)");
    expect(topScoreText(top, approved(4, 0.68), "unseen days")).toBe(
      "top score 0.685 on unseen days (approved)",
    );
    expect(topScoreText(top, approved(null, 0.68), "unseen days")).toBe("top score 0.685 on unseen days");
    expect(topScoreText(top, undefined, "unseen days")).toBe("top score 0.685 on unseen days");
  });

  it("why it ended, in the list's words", () => {
    expect(endText(rowOf("plateau"))).toBe("Stopped: 3 versions in a row were rejected by the rules");
    expect(endText(rowOf("stopped-by-you"))).toBe("Stopped by you");
    expect(endText(rowOf("crash-streak"))).toBe("Stopped: 3 crashes in a row");
    expect(endText({ ...rowOf("approved"), stop_reason: null })).toBe("Stopped");
  });
});

describe("5.2 FX1: a run stopped by the grader pin's cap on unseen looks", () => {
  it("still parses (row and detail) and reads in fixed words", () => {
    const row = loopRowSchema.parse({ ...rowOf("stopped-by-you"), stop_reason: "unseen_used_up" });
    expect(endText(row)).toBe(
      "Stopped: the unseen items have been scored as often as they safely can be. A fresh set of unseen items is needed to go on.",
    );
    const detail = loopDetailSchema.parse({ ...fixture("stopped-by-you"), stop_reason: "unseen_used_up" });
    expect(detail.stop_reason).toBe("unseen_used_up");
    expect(loopRowSchema.safeParse({ ...row, stop_reason: "unseen" }).success).toBe(false); // still a strict list
  });
});
