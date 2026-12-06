import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import {
  AGENTS_KEYS,
  changeAgentsSettings,
  RUN_ID_RX,
  type AgentsAttention,
  type Focus,
  type SettingsChange,
  type SnoozedItem,
} from "@/api/agents";
import { ApiError } from "@/api/client";
import { useSource } from "@/api/useSource";
import type { Rises, SoundLevel } from "./sound";

/*
 * 5.2 SN and FO in the app: snoozed rows and focus mode.
 *
 * The state lives in ONE store, the collector's (core/agents/quiet.py, agents-quiet.json), behind one rules function
 * (quiet.apply_change) that the settings route calls for the app's buttons and that the desk's command tool (CM) will
 * call too. The app never keeps a second copy: it reads the state from the attention answer (`snoozed`, `hold`: focus
 * mode, `hold_all`) and changes it with a signed settings change, then reads the answers again.
 *
 * What the app decides here (pure, so it is tested without React):
 *   - while focus is on, "your turn" sounds and toasts are held; "needs you" still chimes and toasts unless "hold
 *     everything" is set (`heldLevels`, `focusPrefs`, `holdRises`). The taskbar dot and the lists are never touched;
 *   - what was held is counted, per level, and kept with the focus period's start (`FocusLedger`, localStorage
 *     `mc.focus.v1`), so a reload or a restart in the middle loses nothing; when focus ends, one quiet summary toast
 *     ("While you focused: 3 your turn"), no chime, and nothing at all when nothing was held;
 *   - a snoozed row that moves from the answer's `snoozed` list to its `woke` list (the server's judgment: its time is
 *     up, it is back on a list, and it has not risen since) gets one chime at its level (`wakeRises`); one that
 *     resolved meanwhile, one woken early by a new approval (it rises as usual) and one undone with "Wake now" never
 *     reach `woke`.
 */

/** Focus is on at `now` (the client's clock: the same machine as the server's). */
export function focusActive(focus: Focus | null, now: number): boolean {
  if (focus === null) return false;
  if (focus.until === null) return true;
  const until = Date.parse(focus.until);
  return Number.isNaN(until) || now < until;
}

/** Which levels focus holds now: "your turn" always while on; "needs you" too with "hold everything". */
export interface Held {
  needs: boolean;
  turn: boolean;
}

export const NOTHING_HELD: Held = { needs: false, turn: false };

export function heldLevels(active: boolean, holdAll: boolean): Held {
  return active ? { needs: holdAll, turn: true } : NOTHING_HELD;
}

/** The toast switches with what focus holds turned off (a held alert is then handled without a toast, as an alert of a
 * kind that is off is: it is never shown later, and the summary counts it). A cost alert is never held: it is about
 * money, and the server never snoozes it either. */
export function focusPrefs<
  P extends { approval: boolean; input: boolean; failed: boolean; stuck: boolean; finished: boolean },
>(prefs: P, held: Held): P {
  if (held.needs)
    return { ...prefs, approval: false, input: false, failed: false, stuck: false, finished: false };
  if (held.turn) return { ...prefs, finished: false };
  return prefs;
}

/** The rises that may still sound, and the ones focus held. */
export function holdRises(rises: Rises, held: Held): { play: Rises; held: Rises } {
  return {
    play: { needs: held.needs ? 0 : rises.needs, turn: held.turn ? 0 : rises.turn },
    held: { needs: held.needs ? rises.needs : 0, turn: held.turn ? rises.turn : 0 },
  };
}

/** The snoozed rows of the last answer, by run id. */
export type SnoozeMemory = ReadonlySet<string>;

export function snoozeMemory(snoozed: readonly SnoozedItem[]): SnoozeMemory {
  return new Set(snoozed.map((s) => s.run_id));
}

/** The level a run is on in this answer's lists now (null: on none). */
export function levelNow(
  answer: Pick<AgentsAttention, "items" | "stuck" | "your_turn">,
  runId: string,
): SoundLevel | null {
  if (answer.items.some((i) => i.run_id === runId) || answer.stuck.some((s) => s.run_id === runId))
    return "needs";
  if (answer.your_turn.some((t) => t.run_id === runId)) return "turn";
  return null;
}

/**
 * The rows that were snoozed in the last answer (`before`: null before the first answer, which wakes nothing) and that
 * the server now lists as woken by time (`woke`): one rise each, at the level they are on now. A row that left the
 * snoozed list any other way (a new rise, "Wake now", resolved) is never in `woke`, so it is never a wake here.
 */
export function wakeRises(
  before: SnoozeMemory | null,
  answer: Pick<AgentsAttention, "items" | "stuck" | "your_turn" | "woke">,
): Rises {
  const out = { needs: 0, turn: 0 };
  if (before === null) return out;
  for (const runId of new Set(answer.woke)) {
    if (!before.has(runId)) continue;
    const level = levelNow(answer, runId);
    if (level !== null) out[level] += 1;
  }
  return out;
}

/* --- the focus ledger: what focus held, per focus period --------------------------------------------------------------- */

export const FOCUS_KEY = "mc.focus.v1";
const MAX_COUNT = 100_000;

export interface Ledger {
  /** The focus period's start (the server's `since`). */
  since: string;
  needs: number;
  turn: number;
}

type StorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function defaultStorage(): StorageLike | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

const count = (value: unknown): number =>
  typeof value === "number" && Number.isInteger(value) && value >= 0 ? Math.min(value, MAX_COUNT) : 0;

/** The summary's words: "While you focused: 2 need you, 3 your turn" (counts only, never a name). */
export function summaryText({ needs, turn }: { needs: number; turn: number }): string {
  const parts = [
    ...(needs > 0 ? [`${String(needs)} ${needs === 1 ? "needs" : "need"} you`] : []),
    ...(turn > 0 ? [`${String(turn)} your turn`] : []),
  ];
  return `While you focused: ${parts.join(", ")}`;
}

/**
 * What focus held, kept per period so a reload or a restart in the middle keeps the count. `step` is called with each
 * answer's focus: a new period starts a new ledger; a period that is over (focus off, or another period) hands back
 * its ledger once (the summary) and forgets it. Held rises are added with `add` while a period is on.
 */
export class FocusLedger {
  private ledger: Ledger | null = null;

  constructor(private readonly storage: StorageLike | undefined = defaultStorage()) {
    this.ledger = this.load();
  }

  /** The focus now (its `since`, or null while off). Returns the ledger of a period that just ended (once), else null. */
  step(since: string | null): Ledger | null {
    const current = this.ledger;
    if (current !== null && current.since === since) return null;
    this.ledger = since === null ? null : { since, needs: 0, turn: 0 };
    this.save();
    return current !== null && (current.needs > 0 || current.turn > 0) ? current : null;
  }

  add(held: Rises): void {
    if (this.ledger === null || (held.needs <= 0 && held.turn <= 0)) return;
    this.ledger = {
      ...this.ledger,
      needs: Math.min(MAX_COUNT, this.ledger.needs + held.needs),
      turn: Math.min(MAX_COUNT, this.ledger.turn + held.turn),
    };
    this.save();
  }

  current(): Ledger | null {
    return this.ledger;
  }

  private load(): Ledger | null {
    try {
      const raw = this.storage?.getItem(FOCUS_KEY) ?? null;
      const saved: unknown = raw === null ? null : JSON.parse(raw);
      if (typeof saved !== "object" || saved === null) return null;
      const { since, needs, turn } = saved as Partial<Record<keyof Ledger, unknown>>;
      if (typeof since !== "string" || since.length > 30) return null;
      return { since, needs: count(needs), turn: count(turn) };
    } catch {
      return null; // unreadable: no ledger (at worst one summary is lost)
    }
  }

  private save(): void {
    try {
      if (this.ledger === null) this.storage?.removeItem(FOCUS_KEY);
      else this.storage?.setItem(FOCUS_KEY, JSON.stringify(this.ledger));
    } catch {
      /* full or blocked storage: this session still counts */
    }
  }
}

/* --- reading and changing the state ------------------------------------------------------------------------------------ */

export interface QuietView {
  focus: Focus | null;
  holdAll: boolean;
  snoozed: readonly SnoozedItem[];
}

/** The quiet state as the attention answer serves it (nothing while there is no answer). */
export function useQuiet(): QuietView {
  const data = useSource("agents-attention", { raw: true }).data;
  return {
    focus: data?.hold ?? null,
    holdAll: data?.hold_all ?? false,
    snoozed: data?.snoozed ?? [],
  };
}

/** Why a change did not happen, in plain words. */
export function quietProblem(error: unknown): string {
  if (error instanceof ApiError && error.error === "collector down")
    return "The collector is not running, so nothing changed.";
  if (error instanceof ApiError && error.error === "unknown run")
    return "This row is no longer on the list, so there is nothing to snooze.";
  return "That did not work. Try again in a moment.";
}

export type QuietChange = Extract<
  SettingsChange,
  { snooze: string } | { wake: string } | { focus: "on" | "off" } | { focus_hold_all: boolean }
>;

/** One snooze, wake or focus change (a signed settings change: the collector applies its rules), then the agents
 * answers are read again so the lists, the Snoozed fold and the switch follow at once. */
export function useQuietChange() {
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const run = async (change: QuietChange): Promise<boolean> => {
    const runId = "snooze" in change ? change.snooze : "wake" in change ? change.wake : null;
    if (runId !== null && !RUN_ID_RX.test(runId)) return false;
    setBusy(true);
    setProblem(null);
    try {
      await changeAgentsSettings(change);
      await client.invalidateQueries({
        predicate: (query) => (AGENTS_KEYS as readonly unknown[]).includes(query.queryKey[0]),
      });
      return true;
    } catch (error: unknown) {
      setProblem(quietProblem(error));
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { run, busy, problem };
}

/** The soonest moment the quiet state changes by itself (a snooze's wake, a timed focus's end), or null. */
export function nextChangeAt(view: QuietView, now: number): number | null {
  const times = [
    ...view.snoozed.map((s) => Date.parse(s.until)),
    ...(view.focus?.until != null ? [Date.parse(view.focus.until)] : []),
  ].filter((t) => !Number.isNaN(t) && t > now);
  return times.length === 0 ? null : Math.min(...times);
}

/** A little after a wake or a focus end, the attention answer is read again, so a row comes back (and chimes) on time
 * rather than at the next 15 s poll. Mounted once, by the alert hook. */
export const REFETCH_DELAY_MS = 500;

export function useQuietRefetch(view: QuietView, now: () => number = Date.now): void {
  const client = useQueryClient();
  const at = nextChangeAt(view, now());
  useEffect(() => {
    if (at === null) return undefined;
    const timer = setTimeout(
      () => {
        void client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "agents-attention" });
      },
      Math.max(0, at - now()) + REFETCH_DELAY_MS,
    );
    return () => {
      clearTimeout(timer);
    };
  }, [at, client, now]);
}

/** "14:30": a wake or end time in local time. */
export function clockText(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
}
