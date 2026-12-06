import type { AgentsLive } from "@/api/agents";
import { STILL_LOADING_TEXT } from "@/api/steadyLive";
import type { Source } from "@/api/useSource";
import { defineWidget } from "../types";
import { AgentsStatusBody } from "./AgentsStatus";
import { agentsReason } from "./common";

/** 5.2 WU/RW: the header says "still loading" while the drawn board is partial: a ready server's busy refresh, or the
 * last full board held through a warm-up (useSource marks it partial). Not for a half-read board drawn past the hold's
 * cap: that one carries the server's own "still catching up" note in the body, and the card never says it twice. */
export function boardMeta(data: AgentsLive): string {
  const live = data.counts.working + data.counts.waiting + data.counts.idle;
  return data.partial && data.warmup !== "late"
    ? `${String(live)} live · ${STILL_LOADING_TEXT}`
    : `${String(live)} live`;
}

const once = new WeakMap<Source<AgentsLive>, Source<AgentsLive>>();

/**
 * 5.2 RW: the partial header says it once: either "still loading" or the Stale pill, never both. A refresh that failed
 * (an error: the pill's tooltip says why) shows the pill alone; a board that is only old because newer rows are on
 * their way (a board kept across a re-warm, with no error) shows "still loading" alone.
 */
export function sayOnce(source: Source<AgentsLive>): Source<AgentsLive> {
  const data = source.data;
  if (data === null || !source.stale || !data.partial || data.warmup === "late") return source;
  let view = once.get(source);
  if (view === undefined) {
    view =
      source.error !== null ? { ...source, data: { ...data, partial: false } } : { ...source, stale: false };
    once.set(source, view);
  }
  return view;
}

export default defineWidget({
  id: "agents-status",
  title: "Agents",
  category: "agents",
  description: "Live agent runs: status, time in status and tokens today",
  sources: ["agents-live", "agents-health"],
  defaultSize: { w: 7, h: 6 },
  minSize: { w: 4, h: 3 },
  privacy: "names",
  Component: AgentsStatusBody,
  meta: boardMeta,
  cardSource: sayOnce,
  reason: agentsReason,
});
