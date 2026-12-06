import { createContext, useContext, useSyncExternalStore } from "react";

/**
 * One shared 1 s tick for the whole app (the header clock, every Panel's age). The interval runs only while something
 * is subscribed, and the time is read once per tick, so a hundred subscribers cost one timer.
 */
let current: number | null = null;
let timer: ReturnType<typeof setInterval> | undefined;
const listeners = new Set<() => void>();

function tick() {
  current = Date.now();
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  if (timer === undefined) {
    current = Date.now(); // the held value may be old if nothing was subscribed for a while
    timer = setInterval(tick, 1000);
  }
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && timer !== undefined) {
      clearInterval(timer);
      timer = undefined;
    }
  };
}

const snapshot = (): number => (current ??= Date.now());

/** Tests (and `PanelView`) pin the clock for everything below with this; the app never provides it. */
export const NowContext = createContext<number | null>(null);

/** The time (ms since the epoch) as of the last shared tick, or the pinned time of a `NowContext`. */
export function useNow(): number {
  const pinned = useContext(NowContext);
  const shared = useSyncExternalStore(subscribe, snapshot);
  return pinned ?? shared;
}
