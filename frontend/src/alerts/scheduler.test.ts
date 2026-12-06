import { describe, expect, it } from "vitest";
import type { Alert } from "@/api/agents";
import {
  AlertScheduler,
  GROUP_WINDOW_MS,
  MAX_SEEN,
  RUN_COOLDOWN_MS,
  SEEN_KEY,
  SEEN_TTL_MS,
  type AlertPrefs,
} from "./scheduler";

const ON: AlertPrefs = {
  enabled: true,
  approval: true,
  input: true,
  failed: true,
  finished: true,
  stuck: true,
  cost: true,
};
const T0 = Date.parse("2026-11-17T09:00:05.000Z"); // arrival time, a few seconds after the source time below
const RAISED = "2026-11-17T09:00:00.000Z";

function alert(n: number, overrides: Partial<Alert> = {}): Alert {
  return {
    alert_id: `a-${String(n)}`,
    run_id: `r-${String(n)}`,
    kind: "approval",
    raised_at: RAISED,
    project: "Orion",
    actions: [],
    ...overrides,
  };
}

function memory(initial: Record<string, string> = {}) {
  const items = new Map(Object.entries(initial));
  return {
    items,
    getItem: (key: string) => items.get(key) ?? null,
    setItem: (key: string, value: string) => {
      items.set(key, value);
    },
  };
}

/** A scheduler past its first answer (an empty one), so the next alerts are "new", not the start-up summary. */
function running(storage = memory()) {
  const plan = new AlertScheduler(storage);
  expect(plan.update([], T0, ON, false)).toEqual([]);
  return plan;
}

const ids = (toasts: { alerts: Alert[] }[]) => toasts.map((t) => t.alerts.map((a) => a.alert_id));

describe("the start-up summary", () => {
  it("the first answer gives ONE summary toast for every waiting run, never one per run", () => {
    const plan = new AlertScheduler(memory());
    const toasts = plan.update([alert(1), alert(2), alert(3, { kind: "failed" })], T0, ON, false);
    expect(toasts).toHaveLength(1);
    expect(toasts[0]?.type).toBe("summary");
    expect(ids(toasts)).toEqual([["a-1", "a-2", "a-3"]]);
    expect(plan.update([alert(1), alert(2), alert(3)], T0 + 60_000, ON, false)).toEqual([]);
  });

  it("an empty first answer gives nothing; a lone waiting run at start is a summary of one", () => {
    expect(new AlertScheduler(memory()).update([], T0, ON, false)).toEqual([]);
    const toasts = new AlertScheduler(memory()).update([alert(1)], T0, ON, false);
    expect(toasts.map((t) => t.type)).toEqual(["summary"]);
  });

  it("after a restart (a new scheduler on the same storage) nothing already handled is shown again", () => {
    const storage = memory();
    const first = running(storage);
    expect(ids(first.update([alert(1)], T0 + 1000, ON, false))).toEqual([["a-1"]]);
    const restarted = new AlertScheduler(storage);
    expect(restarted.update([alert(1)], T0 + 5000, ON, false)).toEqual([]);
    // only what is really new since makes the summary
    const again = new AlertScheduler(storage);
    expect(ids(again.update([alert(1), alert(2)], T0 + 9000, ON, false))).toEqual([["a-2"]]);
  });
});

describe("grouping", () => {
  it("a new alert is shown at once; more within the window wait and become one toast at its end", () => {
    const plan = running();
    expect(plan.update([alert(1)], T0 + 1000, ON, false).map((t) => t.type)).toEqual(["single"]);
    expect(plan.update([alert(1), alert(2)], T0 + 2000, ON, false)).toEqual([]);
    expect(plan.update([alert(1), alert(2), alert(3)], T0 + 3000, ON, false)).toEqual([]);
    expect(plan.dueAt()).toBe(T0 + 1000 + GROUP_WINDOW_MS);
    expect(plan.flush(T0 + 1000 + GROUP_WINDOW_MS - 1, ON)).toEqual([]);
    const group = plan.flush(T0 + 1000 + GROUP_WINDOW_MS, ON);
    expect(group.map((t) => t.type)).toEqual(["group"]);
    expect(ids(group)).toEqual([["a-2", "a-3"]]);
    expect(plan.dueAt()).toBeNull();
  });

  it("several new alerts in one answer after a quiet spell are one group toast", () => {
    const plan = running();
    const toasts = plan.update([alert(1), alert(2)], T0 + GROUP_WINDOW_MS, ON, false);
    expect(toasts.map((t) => t.type)).toEqual(["group"]);
  });

  it("a waiting alert answered before the window ends is dropped from the group (one left: a single toast)", () => {
    const plan = running();
    plan.update([alert(1)], T0 + 1000, ON, false);
    plan.update([alert(1), alert(2), alert(3)], T0 + 2000, ON, false);
    plan.update([alert(1), alert(3)], T0 + 3000, ON, false); // run 2 was answered
    const toasts = plan.flush(T0 + 20_000, ON);
    expect(toasts.map((t) => t.type)).toEqual(["single"]);
    expect(ids(toasts)).toEqual([["a-3"]]);
    plan.update([alert(1)], T0 + 21_000, ON, false);
    plan.update([alert(1), alert(4)], T0 + 22_000, ON, false);
    plan.update([alert(1)], T0 + 23_000, ON, false);
    expect(plan.flush(T0 + 40_000, ON)).toEqual([]); // everything that waited was answered: nothing to say
  });

  it("a burst of 50 alerts within one second gives at most two toasts", () => {
    const plan = running();
    const shown: string[] = [];
    const all: Alert[] = [];
    for (let n = 0; n < 50; n += 1) {
      all.push(alert(n));
      for (const toast of plan.update([...all], T0 + 5000 + n * 20, ON, false)) shown.push(toast.type);
    }
    for (let t = T0 + 6000; t <= T0 + 60_000; t += 500)
      for (const toast of plan.flush(t, ON)) shown.push(toast.type);
    expect(shown).toEqual(["single", "group"]);
  });

  it("B4: 50 turn ends across runs within one second give at most two toasts, and none after a restart", () => {
    const storage = memory();
    const plan = running(storage);
    const shown: string[] = [];
    const all: Alert[] = [];
    for (let n = 0; n < 50; n += 1) {
      all.push(alert(n, { alert_id: `f-${String(n)}`, kind: "finished" }));
      for (const toast of plan.update([...all], T0 + 5000 + n * 20, ON, false)) shown.push(toast.type);
    }
    for (let t = T0 + 6000; t <= T0 + 60_000; t += 500)
      for (const toast of plan.flush(t, ON)) shown.push(toast.type);
    expect(shown).toEqual(["single", "group"]);
    // a restart, a reconnect or a rebuild serves the same ids: nothing is raised again
    const again = new AlertScheduler(storage);
    expect(again.update([...all], T0 + 120_000, ON, false)).toEqual([]);
    for (let t = T0 + 120_000; t <= T0 + 180_000; t += 500) expect(again.flush(t, ON)).toEqual([]);
  });

  it("B4: a finished or stuck alert follows its own switch", () => {
    const plan = running();
    const off = { ...ON, finished: false };
    expect(plan.update([alert(1, { kind: "finished" })], T0 + 5000, off, false)).toEqual([]);
    expect(
      ids(plan.update([alert(1, { kind: "finished" }), alert(2, { kind: "stuck" })], T0 + 6000, off, false)),
    ).toEqual([["a-2"]]);
  });

  it("the window is counted from the last toast: alerts spread over time are paced, never lost", () => {
    const plan = running();
    const seen: number[] = [];
    const all: Alert[] = [];
    for (let n = 0; n < 20; n += 1) {
      all.push(alert(n));
      const now = T0 + 1000 + n * 3000; // one every 3 s, for a minute
      for (const toast of [...plan.flush(now, ON), ...plan.update([...all], now, ON, false)])
        seen.push(toast.alerts.length);
    }
    for (const toast of plan.flush(T0 + 120_000, ON)) seen.push(toast.alerts.length);
    expect(seen.reduce((a, b) => a + b, 0)).toBe(20); // every alert was in a toast
    expect(seen.length).toBeLessThanOrEqual(1 + Math.ceil(60_000 / GROUP_WINDOW_MS)); // at most one per window
  });
});

describe("the run guard, prefs, suppression and acknowledging", () => {
  it("the per-run cool-down counts in source time from the last alert that passed it, and survives a restart", () => {
    const storage = memory();
    const plan = running(storage);
    const raisedAt = (ms: number) => new Date(Date.parse(RAISED) + ms).toISOString();
    const entry = (n: string, ms: number, kind: Alert["kind"] = "approval") =>
      alert(1, { alert_id: `a-1-${n}`, raised_at: raisedAt(ms), kind });
    expect(plan.update([alert(1)], T0 + 1000, ON, false)).toHaveLength(1);
    // waiting, answered, waiting again: a new entry (a new id) inside the cool-down is no toast, whenever it arrives
    expect(plan.update([entry("b", RUN_COOLDOWN_MS - 1)], T0 + 900_000, ON, false)).toEqual([]);
    // the silenced entry did not move the anchor: 2 minutes after the FIRST one is a toast again
    expect(plan.update([entry("c", RUN_COOLDOWN_MS)], T0 + 950_000, ON, false)).toHaveLength(1);
    // a re-derived older entry (a run whose history was re-read) is never a toast
    expect(plan.update([entry("old", 5)], T0 + 960_000, ON, false)).toEqual([]);
    // after a restart the anchor is still known
    const restarted = new AlertScheduler(storage);
    restarted.update([], T0 + 970_000, ON, false);
    expect(restarted.update([entry("d", RUN_COOLDOWN_MS + 60_000)], T0 + 980_000, ON, false)).toEqual([]);
    // a failure always passes it
    expect(
      restarted.update([entry("e", RUN_COOLDOWN_MS + 61_000, "failed")], T0 + 990_000, ON, false),
    ).toHaveLength(1);
  });

  it("an alert seen while suppressed or acknowledged still anchors the run's cool-down", () => {
    const plan = running();
    const later = alert(1, {
      alert_id: "a-1-later",
      raised_at: new Date(Date.parse(RAISED) + 30_000).toISOString(),
    });
    plan.update([alert(1)], T0 + 1000, ON, true);
    expect(plan.update([later], T0 + 60_000, ON, false)).toEqual([]);
    const other = running();
    other.acknowledge([alert(1)], T0 + 1000);
    expect(other.update([later], T0 + 60_000, ON, false)).toEqual([]);
  });

  it("an alert of a kind that is off, or with notifications off, is never shown, not even after turning it on", () => {
    const plan = running();
    const prefs = { ...ON, input: false };
    expect(plan.update([alert(1, { kind: "input" })], T0 + 1000, prefs, false)).toEqual([]);
    expect(plan.update([alert(1, { kind: "input" })], T0 + 30_000, ON, false)).toEqual([]);
    expect(plan.update([alert(2)], T0 + 31_000, { ...ON, enabled: false }, false)).toEqual([]);
    expect(plan.update([alert(2)], T0 + 62_000, ON, false)).toEqual([]);
    for (const kind of ["approval", "input", "failed"] as const) {
      const only = { ...ON, [kind]: false };
      const other = kind === "approval" ? "input" : "approval";
      const p = running();
      expect(p.update([alert(9, { kind })], T0 + 100_000, only, false)).toEqual([]);
      expect(
        p.update([alert(9, { kind }), alert(10, { kind: other })], T0 + 200_000, only, false),
      ).toHaveLength(1);
    }
  });

  it("start-up with notifications off: no summary, and the old alerts stay handled", () => {
    const storage = memory();
    expect(new AlertScheduler(storage).update([alert(1)], T0, { ...ON, enabled: false }, false)).toEqual([]);
    expect(new AlertScheduler(storage).update([alert(1)], T0 + 1000, ON, false)).toEqual([]);
  });

  it("alerts that arrive while suppressed (looking at the Agents page) are handled, never shown later", () => {
    const plan = running();
    expect(plan.update([alert(1)], T0 + 1000, ON, true)).toEqual([]);
    expect(plan.update([alert(1)], T0 + 30_000, ON, false)).toEqual([]);
  });

  it("acknowledging drops what waits and marks every current alert as handled", () => {
    const plan = running();
    plan.update([alert(1)], T0 + 1000, ON, false);
    plan.update([alert(1), alert(2)], T0 + 2000, ON, false);
    plan.acknowledge([alert(1), alert(2), alert(3)], T0 + 3000);
    expect(plan.dueAt()).toBeNull();
    expect(plan.flush(T0 + 60_000, ON)).toEqual([]);
    expect(plan.update([alert(1), alert(2), alert(3)], T0 + 61_000, ON, false)).toEqual([]);
  });
});

describe("the stored set", () => {
  it("is bounded, drops entries older than its TTL, and survives a corrupt or foreign value", () => {
    const storage = memory();
    const plan = running(storage);
    plan.update(
      Array.from({ length: MAX_SEEN + 20 }, (_, n) => alert(n)),
      T0 + 1000,
      ON,
      false,
    );
    const saved = JSON.parse(storage.items.get(SEEN_KEY) ?? "{}") as { v: number; seen: unknown[] };
    expect(saved.v).toBe(1);
    expect(saved.seen).toHaveLength(MAX_SEEN);
    // the oldest were dropped (the newest kept): a restart re-summarises only the dropped ones
    const after = new AlertScheduler(storage).update([alert(0), alert(MAX_SEEN + 19)], T0 + 2000, ON, false);
    expect(ids(after)).toEqual([["a-0"]]);
    // past the TTL nothing is remembered
    const late = new AlertScheduler(storage);
    late.update([], T0 + SEEN_TTL_MS + 5000, ON, false);
    late.acknowledge([], T0 + SEEN_TTL_MS + 5000);
    expect(JSON.parse(storage.items.get(SEEN_KEY) ?? "{}")).toEqual({ v: 1, seen: [], runs: [] });
    for (const bad of [
      "not json",
      JSON.stringify({ v: 2, seen: [], runs: [] }),
      JSON.stringify({ v: 1, seen: [[1, 2]], runs: [] }),
      "null",
    ]) {
      const fresh = new AlertScheduler(memory({ [SEEN_KEY]: bad }));
      expect(fresh.update([alert(1)], T0, ON, false).map((t) => t.type)).toEqual(["summary"]);
    }
  });

  it("blocked storage still works for this session", () => {
    const blocked = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("full");
      },
    };
    const plan = new AlertScheduler(blocked);
    expect(plan.update([alert(1)], T0, ON, false)).toHaveLength(1);
    expect(plan.update([alert(1)], T0 + 1000, ON, false)).toEqual([]);
    expect(new AlertScheduler(undefined).update([alert(1)], T0, ON, false)).toHaveLength(1);
  });
});

describe("an alert without a usable time", () => {
  it("is never silenced by the cool-down (and sets no anchor)", () => {
    const plan = running();
    expect(plan.update([alert(1, { raised_at: null })], T0 + 1000, ON, false)).toHaveLength(1);
    const again = alert(1, { alert_id: "a-1-b", raised_at: null });
    expect(plan.update([again], T0 + GROUP_WINDOW_MS + 2000, ON, false)).toHaveLength(1);
  });
});

describe("review 2: prefs and the cool-down, prefs and the waiting group", () => {
  const RAISED_MS = Date.parse(RAISED);
  it("an alert of a kind that is off never anchors the cool-down, so it can't silence a kind that is on", () => {
    const plan = running();
    const prefs = { ...ON, approval: false };
    expect(plan.update([alert(1)], T0 + 1000, prefs, false)).toEqual([]); // approval: off, handled silently
    const input = alert(1, {
      alert_id: "a-1-input",
      kind: "input",
      raised_at: new Date(RAISED_MS + 30_000).toISOString(),
    });
    expect(plan.update([input], T0 + 31_000, prefs, false).map((t) => t.alerts[0]?.alert_id)).toEqual([
      "a-1-input",
    ]);
  });

  it("a kind turned off while its alert waits in the group is dropped, by the next answer or by the flush", () => {
    const plan = running();
    plan.update([alert(1)], T0 + 1000, ON, false); // shown, opens the window
    plan.update([alert(1), alert(2, { kind: "input" }), alert(3)], T0 + 2000, ON, false); // two wait
    const noInput = { ...ON, input: false };
    // the flush alone drops it
    const flushed = plan.flush(T0 + 1000 + GROUP_WINDOW_MS, noInput);
    expect(ids(flushed)).toEqual([["a-3"]]);
    // and an answer drops it from what waits
    const other = running();
    other.update([alert(1)], T0 + 1000, ON, false);
    other.update([alert(1), alert(2, { kind: "input" })], T0 + 2000, ON, false);
    other.update([alert(1), alert(2, { kind: "input" })], T0 + 3000, noInput, false);
    expect(other.dueAt()).toBeNull();
    // everything that waited turned off: the flush says nothing
    const third = running();
    third.update([alert(1)], T0 + 1000, ON, false);
    third.update([alert(1), alert(2, { kind: "input" })], T0 + 2000, ON, false);
    expect(third.flush(T0 + 1000 + GROUP_WINDOW_MS, noInput)).toEqual([]);
  });
});
