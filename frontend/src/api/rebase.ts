import type { QueryClient } from "@tanstack/react-query";
import { setApiBase, validateApiBase } from "@/api/base";
import type { Stream } from "@/api/stream";

export interface RebaseDeps {
  /** The stream in use now; it is closed. */
  stream: Stream;
  queryClient: QueryClient;
  /** Opens a stream on the given `/api/stream` URL. */
  createStream: (url: string) => Stream;
}

/**
 * The backend moved (the sidecar restarted on a new port): validate the new base like `initApiBase` does (a refused
 * URL throws before anything changes), make it the base, close the old stream, open a new one on the new URL and
 * invalidate every query so the polled routes refetch at once. Returns the new stream.
 */
export function rebase(url: string, deps: RebaseDeps): Stream {
  const base = validateApiBase(url);
  setApiBase(base);
  deps.stream.close();
  const stream = deps.createStream(`${base}/api/stream`);
  void deps.queryClient.invalidateQueries();
  return stream;
}

/** 5.2 CR: after one restart for new code, no other for this long (a backend still stale after it never loops). */
export const CODE_RESTART_COOLDOWN_MS = 5 * 60_000;

export interface CodeRestartDeps {
  /** Restarts the sidecar and resolves to its new base URL (`restartBackend`). */
  restart: () => Promise<string>;
  /** Moves the app to that URL (`useRebase()`). */
  rebase: (url: string) => void;
}

export interface CodeRestarter {
  /** Restarts the backend unless one is under way or the last one is younger than the cool-down. True when it did. */
  request(deps: CodeRestartDeps): Promise<boolean>;
  /** Forgets the cool-down (tests: the app's one restarter starts each test fresh). */
  reset(): void;
}

/**
 * 5.2 CR (docs/briefs/s5-2-cr-report.md): the backend works the Agents rows out with rule code it loaded when it started.
 * When the collector restarts on newer code, the backend's health answer says `server_code: "stale"`, and the app
 * restarts its sidecar and moves to it (as the banner's Restart does), so the page shows the new rules' rows without
 * reopening the app. One restart at a time, and at most one per `CODE_RESTART_COOLDOWN_MS`; a failed restart is
 * swallowed (the banner covers a backend that stays down) and still counts for the cool-down.
 */
export function createCodeRestarter(now: () => number = Date.now): CodeRestarter {
  let running = false;
  let lastAt = Number.NEGATIVE_INFINITY;
  return {
    async request(deps) {
      if (running || now() - lastAt < CODE_RESTART_COOLDOWN_MS) return false;
      running = true;
      lastAt = now();
      try {
        const url = await deps.restart();
        deps.rebase(url);
        return true;
      } catch {
        return false;
      } finally {
        running = false;
      }
    },
    reset() {
      lastAt = Number.NEGATIVE_INFINITY;
    },
  };
}

/** The app's one restarter (useSource asks it when a health answer says the backend's code is stale). */
export const codeRestarter: CodeRestarter = createCodeRestarter();
