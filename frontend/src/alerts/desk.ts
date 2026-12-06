import { useEffect, useRef } from "react";
import { create } from "zustand";
import { RUN_ID_RX, type DeskEntry, type DeskOpen } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { useAlertHighlight } from "./highlight";

/*
 * 5.2 CM: the desk's command tool (tools/agents_command.py) in the app.
 *
 * The desk never talks to the app: its commands go to the collector, which applies them by the app's own rules (snooze
 * and focus through the one quiet store, "seen" through B4's marks), so what a desk command changed shows here the
 * same way a button press does. Two things are the desk's own:
 *   - `open`: the collector keeps a short-lived request ("select this run", about 30 s) and serves it on the attention
 *     answer. The app acts on each request once: it opens the Agents page, highlights the run (its card opens) and
 *     selects it, so its detail shows. It never presses anything on it.
 *   - the log: the Desk card in Settings lists the recent commands in plain words.
 */

/** The run the desk asked the Agents page to select (`n` changes with every request, so the same run can be asked
 * for again). */
interface DeskOpenState {
  /** `until`: the request's end (ms); a request the page could not take by then (a layout edit's "discard?" was
   * cancelled) is never taken later. */
  request: { runId: string; n: number; until: number } | null;
  ask: (runId: string, until: number) => void;
}

export const useDeskOpen = create<DeskOpenState>()((set) => ({
  request: null,
  ask: (runId, until) => {
    set((s) => ({ request: { runId, n: (s.request?.n ?? 0) + 1, until } }));
  },
}));

/** The run of a desk request still in time, or null. */
export function deskRunNow(request: DeskOpenState["request"], now: number = Date.now()): string | null {
  return request !== null && RUN_ID_RX.test(request.runId) && now < request.until ? request.runId : null;
}

/** The run a desk request asked for before the Agents page mounted (its first selection), or null. Read only: the page
 * clears the request once mounted. */
export function pendingDeskRun(): string | null {
  return deskRunNow(useDeskOpen.getState().request);
}

/** The open request to act on now, or null: one not acted on yet, for a run id of the right shape, still in time. */
export function openToAct(open: DeskOpen | null, handled: ReadonlySet<string>, now: number): DeskOpen | null {
  if (open === null || handled.has(open.id) || !RUN_ID_RX.test(open.run_id)) return null;
  const until = Date.parse(open.until);
  return Number.isNaN(until) || until <= now ? null : open;
}

/** Mounted once, by the shell: each new open request opens the Agents page with that run highlighted and selected. */
export function useDeskOpenRequests(openAgents: () => void, now: () => number = Date.now): void {
  const open = useSource("agents-attention", { raw: true }).data?.desk.open ?? null;
  const handled = useRef(new Set<string>());
  const go = useRef(openAgents);
  useEffect(() => {
    go.current = openAgents;
  });
  useEffect(() => {
    const act = openToAct(open, handled.current, now());
    if (act === null) return;
    handled.current.add(act.id);
    useAlertHighlight.getState().show([act.run_id]);
    useDeskOpen.getState().ask(act.run_id, Date.parse(act.until));
    go.current();
  }, [open, now]);
}

/* --- the log in plain words --------------------------------------------------------------------------------------- */

const COMMAND_WORDS: Record<NonNullable<DeskEntry["command"]>, string> = {
  seen: "Seen",
  snooze: "Snooze",
  focus: "Focus",
  open: "Open",
  undo: "Undo",
  reply: "Reply",
};

/** "Snooze 15 min", "Focus off", "Focus until turned off", "Seen", "Reply (42 characters)" (5.2 RP: its length only,
 * never its words); "Unreadable command" when it could not be read. */
export function commandText(
  entry: Pick<DeskEntry, "command" | "minutes"> & { length?: number | null },
): string {
  if (entry.command === null) return "Unreadable command";
  if (entry.command === "reply") {
    const n = entry.length ?? null;
    return n === null ? "Reply" : `Reply (${String(n)} character${n === 1 ? "" : "s"})`;
  }
  if (entry.command === "focus") {
    if (entry.minutes === 0) return "Focus off";
    return entry.minutes === null ? "Focus until turned off" : `Focus ${String(entry.minutes)} min`;
  }
  const word = COMMAND_WORDS[entry.command];
  return entry.minutes === null ? word : `${word} ${String(entry.minutes)} min`;
}

const REASON_TEXT: Record<DeskEntry["reason"], string> = {
  done: "done",
  no_change: "nothing to change",
  nothing_waiting: "nothing was waiting",
  not_listed: "that row was not on the list",
  changed: "the row changed since the desk looked",
  not_allowed: "the desk only acts on finished turns",
  gone: "the row had gone",
  app_closed: "the app was not open",
  moved: "changed since, so left as it is",
  nothing_to_undo: "nothing to undo",
  too_late: "too late to undo",
  not_newest: "only the newest command can be undone",
  undo_of_undo: "an undo can't be undone",
  rate_limited: "too many commands, slowed down",
  bad_request: "not understood",
  repeat_id: "sent twice",
  not_saved: "could not be saved",
  timed_out: "the dashboard was too busy, so nothing was done",
  waiting: "waiting for you to confirm",
  opened: "copied and opened",
  sent: "sent",
  expired: "not confirmed in time",
  cancelled: "cancelled",
  ambiguous: "more than one session was waiting",
  pending: "another reply was still waiting",
};

/** 5.2 RP: a reply's done steps say which step ("waiting for you to confirm", "copied and opened", "sent"). */
const DONE_STEPS = new Set<DeskEntry["reason"]>(["waiting", "opened", "sent"]);

/** "done", or the reason in plain words ("refused: the row changed since the desk looked"). */
export function resultText(entry: Pick<DeskEntry, "result" | "reason"> & { count?: number }): string {
  if (entry.result === "done") return DONE_STEPS.has(entry.reason) ? REASON_TEXT[entry.reason] : "done";
  const why = REASON_TEXT[entry.reason];
  const times = entry.count !== undefined && entry.count > 1 ? ` (${String(entry.count)} times)` : "";
  return entry.result === "refused" ? `refused: ${why}${times}` : `nothing: ${why}${times}`;
}

/** "voice" or "gesture" (nothing when it could not be read). */
export const sourceText = (entry: Pick<DeskEntry, "source">): string => entry.source ?? "";
