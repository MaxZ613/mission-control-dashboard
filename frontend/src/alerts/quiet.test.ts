import { describe, expect, it } from "vitest";
import { agentsAttentionSchema, type SnoozedItem } from "@/api/agents";
import { attentionBody, attentionItem, stuckItem, yourTurnItem } from "@/test/agents";
import {
  clockText,
  FOCUS_KEY,
  focusActive,
  FocusLedger,
  focusPrefs,
  heldLevels,
  holdRises,
  nextChangeAt,
  NOTHING_HELD,
  snoozeMemory,
  summaryText,
  wakeRises,
} from "./quiet";

/* 5.2 SN and FO: the app's own rules (pure): what focus holds, the summary, and the wake chime. */

const T = Date.parse("2026-11-30T09:00:00.000Z");
const iso = (ms: number) => new Date(ms).toISOString();

function snoozed(runId: string, until: number, level: "needs" | "turn" = "needs"): SnoozedItem {
  return {
    run_id: runId,
    group_key: runId,
    kind: "claude-code",
    model: null,
    project: "Vega",
    project_masked: false,
    project_hash: null,
    title: null,
    run_class: null,
    assumed_model: null,
    assumed_basis: null,
    desktop_id: null,
    level,
    snoozed_at: iso(T - 60_000),
    until: iso(until),
  };
}

function memoryStorage(seed: Record<string, string> = {}) {
  const data = new Map(Object.entries(seed));
  return {
    data,
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => {
      data.set(key, value);
    },
    removeItem: (key: string) => {
      data.delete(key);
    },
  };
}

describe("the snoozed rows as read from the answer", () => {
  it("a malformed row is dropped on its own; the others stay, with their Wake now", () => {
    const good = [snoozed("r-a", T), snoozed("r-b", T, "turn")];
    const raw = { ...attentionBody([]), snoozed: [good[0], { run_id: "r-x", level: "loud" }, good[1]] };
    expect(agentsAttentionSchema.parse(raw).snoozed).toEqual(good);
  });

  it("an older server (no list) or a list that is not one means nothing snoozed", () => {
    const older: Partial<ReturnType<typeof attentionBody>> = attentionBody([]);
    delete older.snoozed;
    expect(agentsAttentionSchema.parse(older).snoozed).toEqual([]);
    expect(agentsAttentionSchema.parse({ ...attentionBody([]), snoozed: "x" }).snoozed).toEqual([]);
  });
});

describe("focus: on, off, and what it holds", () => {
  it("a timed focus is on until its end and off from then; one until turned off stays on", () => {
    const focus = { since: iso(T), until: iso(T + 30 * 60_000) };
    expect(focusActive(focus, T + 30 * 60_000 - 1)).toBe(true);
    expect(focusActive(focus, T + 30 * 60_000)).toBe(false);
    expect(focusActive({ since: iso(T), until: null }, T + 1e10)).toBe(true);
    expect(focusActive(null, T)).toBe(false);
  });

  it("holds your turn while on; needs you only with hold everything; nothing while off", () => {
    expect(heldLevels(true, false)).toEqual({ needs: false, turn: true });
    expect(heldLevels(true, true)).toEqual({ needs: true, turn: true });
    expect(heldLevels(false, true)).toEqual(NOTHING_HELD);
  });

  it("turns off the your-turn toasts, or every toast but cost with hold everything, and leaves them alone when off", () => {
    const prefs = {
      enabled: true,
      approval: true,
      input: true,
      failed: true,
      stuck: true,
      finished: true,
      cost: true,
    };
    expect(focusPrefs(prefs, heldLevels(true, false))).toEqual({ ...prefs, finished: false });
    const off = { approval: false, input: false, failed: false, stuck: false, finished: false };
    expect(focusPrefs(prefs, heldLevels(true, true))).toEqual({ ...prefs, ...off }); // cost and the master stay on
    expect(focusPrefs(prefs, NOTHING_HELD)).toBe(prefs);
  });

  it("splits the rises into what may sound and what focus held", () => {
    const rises = { needs: 2, turn: 3 };
    expect(holdRises(rises, heldLevels(true, false))).toEqual({
      play: { needs: 2, turn: 0 },
      held: { needs: 0, turn: 3 },
    });
    expect(holdRises(rises, heldLevels(true, true))).toEqual({
      play: { needs: 0, turn: 0 },
      held: { needs: 2, turn: 3 },
    });
    expect(holdRises(rises, NOTHING_HELD)).toEqual({ play: rises, held: { needs: 0, turn: 0 } });
  });
});

describe("the focus summary", () => {
  it("says what was held, in counts only", () => {
    expect(summaryText({ needs: 0, turn: 3 })).toBe("While you focused: 3 your turn");
    expect(summaryText({ needs: 1, turn: 0 })).toBe("While you focused: 1 needs you");
    expect(summaryText({ needs: 2, turn: 1 })).toBe("While you focused: 2 need you, 1 your turn");
  });

  it("counts per focus period and hands the count back once when the period ends", () => {
    const ledger = new FocusLedger(memoryStorage());
    expect(ledger.step(iso(T))).toBeNull();
    ledger.add({ needs: 0, turn: 2 });
    ledger.add({ needs: 1, turn: 1 });
    expect(ledger.step(iso(T))).toBeNull(); // the same period again
    expect(ledger.step(null)).toEqual({ since: iso(T), needs: 1, turn: 3 });
    expect(ledger.step(null)).toBeNull(); // once
  });

  it("a period that held nothing ends with no summary; nothing is counted while focus is off", () => {
    const ledger = new FocusLedger(memoryStorage());
    ledger.add({ needs: 5, turn: 5 }); // off: not counted
    ledger.step(iso(T));
    expect(ledger.step(null)).toBeNull();
  });

  it("a new period right after another ends the first (its summary) and counts from zero", () => {
    const ledger = new FocusLedger(memoryStorage());
    ledger.step(iso(T));
    ledger.add({ needs: 0, turn: 1 });
    expect(ledger.step(iso(T + 1000))).toEqual({ since: iso(T), needs: 0, turn: 1 });
    expect(ledger.current()).toEqual({ since: iso(T + 1000), needs: 0, turn: 0 });
  });

  it("survives a reload or a restart in the middle of a period (its own storage), and an ended one after a restart", () => {
    const storage = memoryStorage();
    const first = new FocusLedger(storage);
    first.step(iso(T));
    first.add({ needs: 0, turn: 2 });
    const second = new FocusLedger(storage); // the app again
    expect(second.step(iso(T))).toBeNull();
    second.add({ needs: 0, turn: 1 });
    const third = new FocusLedger(storage); // focus ended while the app was closed
    expect(third.step(null)).toEqual({ since: iso(T), needs: 0, turn: 3 });
    expect(storage.data.has(FOCUS_KEY)).toBe(false);
  });

  it("an unreadable or planted ledger is no ledger, and counts are bounded", () => {
    expect(new FocusLedger(memoryStorage({ [FOCUS_KEY]: "{" })).current()).toBeNull();
    expect(new FocusLedger(memoryStorage({ [FOCUS_KEY]: '{"since": 5}' })).current()).toBeNull();
    const planted = new FocusLedger(
      memoryStorage({ [FOCUS_KEY]: JSON.stringify({ since: iso(T), needs: -4, turn: 1e12 }) }),
    );
    expect(planted.current()).toEqual({ since: iso(T), needs: 0, turn: 100_000 });
  });
});

describe("the wake chime (SN)", () => {
  const back = {
    items: [attentionItem({ run_id: "r-ask" })],
    your_turn: [yourTurnItem({ run_id: "r-done" })],
    stuck: [stuckItem({ run_id: "r-stuck" })],
  };

  it("a row snoozed in the last answer and woken by time now rises once, at the level it is on now", () => {
    const before = snoozeMemory([snoozed("r-ask", T), snoozed("r-done", T, "turn"), snoozed("r-stuck", T)]);
    const now = attentionBody([], { ...back, woke: ["r-ask", "r-done", "r-stuck"] });
    expect(wakeRises(before, now)).toEqual({ needs: 2, turn: 1 });
  });

  it("nothing before the first answer, and nothing for a row that was not snoozed in the last answer", () => {
    const now = attentionBody([], { ...back, woke: ["r-ask"] });
    expect(wakeRises(null, now)).toEqual({ needs: 0, turn: 0 });
    expect(wakeRises(snoozeMemory([]), now)).toEqual({ needs: 0, turn: 0 }); // woken long ago: chimed then
  });

  it("a row that left the snoozed list any other way (a new rise, Wake now, resolved) is no wake", () => {
    const before = snoozeMemory([snoozed("r-ask", T)]);
    expect(wakeRises(before, attentionBody([], back))).toEqual({ needs: 0, turn: 0 });
  });

  it("a woken run on no list (a planted or stale answer) is no wake", () => {
    const before = snoozeMemory([snoozed("r-gone", T)]);
    expect(wakeRises(before, attentionBody([], { woke: ["r-gone", "r-gone"] }))).toEqual({
      needs: 0,
      turn: 0,
    });
  });
});

describe("timers and words", () => {
  it("the next change is the soonest wake or focus end still ahead", () => {
    const view = {
      focus: { since: iso(T), until: iso(T + 30_000) },
      holdAll: false,
      snoozed: [snoozed("a", T + 60_000), snoozed("b", T + 10_000), snoozed("c", T - 5)],
    };
    expect(nextChangeAt(view, T)).toBe(T + 10_000);
    expect(
      nextChangeAt({ focus: { since: iso(T), until: null }, holdAll: false, snoozed: [] }, T),
    ).toBeNull();
  });

  it("a wake time reads as local hours and minutes", () => {
    const at = new Date(2026, 10, 30, 14, 5);
    expect(clockText(at.toISOString())).toBe("14:05");
    expect(clockText("nope")).toBe("");
  });
});
