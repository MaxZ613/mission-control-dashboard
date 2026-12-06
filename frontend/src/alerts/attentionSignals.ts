import { useOpenRequestCount } from "@/agents/LaunchRequests";
import { useBackend, useSource } from "@/api/useSource";

/**
 * SS: what the sidebar's Agents entry, the window title and the taskbar dot all show, from one place so they always agree.
 * `needs`: the agent runs that need the user (waiting for approval or input, failed) or may be stuck, as the server counts
 * them (B4 defaults: a finished "your turn" row is not counted), plus the launch requests waiting on Hello (b9b F8).
 * `turn`: the runs whose turn has ended ("your turn"), counted apart. Both are 0 while the answer is unknown or unverified.
 */
export interface AttentionSignals {
  needs: number;
  turn: number;
}

export const NO_SIGNALS: AttentionSignals = { needs: 0, turn: 0 };

/** The signals with what the window signals also need to know about the answer behind them (SS fix round). */
export interface AttentionAnswer extends AttentionSignals {
  /** When the attention answer arrived (the client's clock; null with no answer): a new poll's answer is a new value
   * even when it says the same, so a failed taskbar or title call is tried again once per answer (review finding 6). */
  receivedAt: number | null;
  /** The answer is stale and the backend is down (its banner is up): the taskbar and the title then show nothing, so no
   * old alert sits outside the page (review finding 7). The sidebar keeps showing the last answer, as before. */
  outdated: boolean;
}

/** The window's own name (index.html's `<title>` and tauri.conf.json's window title). */
export const APP_TITLE = "Mission Control";

export function useAttentionSignals(): AttentionAnswer {
  // 5.2 RW: the counts come from the answer held steady through a warm-up (a half-read store's counts would make the
  // badge, the title and the taskbar dot jump); the arrival time and the staleness from the newest answer
  const source = useSource("agents-attention");
  const newest = useSource("agents-attention", { raw: true });
  const requests = useOpenRequestCount();
  const backend = useBackend();
  if (source.data === null) return { ...NO_SIGNALS, receivedAt: null, outdated: false };
  return {
    needs: source.data.count + requests,
    turn: source.data.your_turn.length,
    receivedAt: newest.receivedAt,
    outdated: newest.stale && backend.state === "down",
  };
}

/** What the taskbar dot shows: amber when anything needs you, lavender when only a finished turn waits, else nothing. */
export type Signal = "needs" | "turn" | null;

export const signalOf = ({ needs, turn }: AttentionSignals): Signal =>
  needs > 0 ? "needs" : turn > 0 ? "turn" : null;

/** "(2) Mission Control" when something needs you, so Alt-Tab shows it; a finished turn alone leaves it plain. */
export const windowTitle = ({ needs }: AttentionSignals): string =>
  needs > 0 ? `(${String(needs)}) ${APP_TITLE}` : APP_TITLE;
