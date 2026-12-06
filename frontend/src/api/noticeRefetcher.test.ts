import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { resetDiag, takeDiag } from "@/api/agentsDiag";
import {
  invalidateAgentsQueries,
  NOTICE_SKIPPED,
  NOTICE_THROTTLE_MS,
  NOTICE_THROTTLED,
  noticeRefetcher,
} from "@/api/useSource";

/*
 * HC-lag (docs/briefs/s4-hc-lag-report.md): a working agent changes the store every second, so a change notice arrives
 * every second. When an agents fetch takes longer than that (signing, verifying, a busy backend, the webview's six
 * connections per host), invalidating on each notice aborted the fetch before it: no answer arrived until the writes
 * stopped. These tests drive one agents query with a fetch of 1.5 s and a notice every 1 s, on fake timers.
 */

const FETCH_MS = 1500;
const NOTICE_MS = 1000;

function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const server = { version: 0 };
  const counts = { started: 0, aborted: 0, answered: 0 };
  const observer = new QueryObserver<number>(client, {
    queryKey: ["agents-live", "off"],
    queryFn: ({ signal }) =>
      new Promise<number>((resolve, reject) => {
        counts.started += 1;
        const seen = server.version; // the backend reads the store when the request arrives
        const timer = setTimeout(() => {
          counts.answered += 1;
          resolve(seen);
        }, FETCH_MS);
        signal.addEventListener("abort", () => {
          clearTimeout(timer);
          counts.aborted += 1;
          reject(new DOMException("aborted", "AbortError"));
        });
      }),
  });
  const shown: number[] = [];
  const unsubscribe = observer.subscribe((result) => {
    if (result.data !== undefined && shown.at(-1) !== result.data) shown.push(result.data);
  });
  return { client, server, counts, shown, unsubscribe };
}

/** `seconds` of a working agent: the store changes, then a notice, every second. */
async function burst(server: { version: number }, notice: () => void, seconds: number) {
  for (let i = 0; i < seconds; i += 1) {
    server.version += 1;
    notice();
    await vi.advanceTimersByTimeAsync(NOTICE_MS);
  }
}

afterEach(() => {
  vi.useRealTimers();
  resetDiag();
});

describe("change notices while a fetch takes longer than the time between them", () => {
  it("the old invalidate-on-notice aborts every fetch: nothing new shows until the writes stop (the cause)", async () => {
    vi.useFakeTimers();
    const { client, server, counts, shown, unsubscribe } = setup();
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    expect(shown).toEqual([0]);
    await burst(server, () => void invalidateAgentsQueries(client), 10);
    expect(shown).toEqual([0]); // 10 s of a working agent, and the page never saw it
    expect(counts.aborted).toBe(9);
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    expect(shown).toEqual([0, 10]); // only once it was over
    unsubscribe();
  });

  it("the notice refetcher never aborts: answers keep coming during the run, and the last one is current", async () => {
    vi.useFakeTimers();
    const { client, server, counts, shown, unsubscribe } = setup();
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    await burst(server, refetcher.notice, 10);
    expect(counts.aborted).toBe(0);
    expect(shown.length).toBeGreaterThanOrEqual(5); // an answer at least every fetch time (1.5 s) during the 10 s
    expect(shown.slice(1, 3)).toEqual([1, 2]); // the first change showed within one fetch time of its notice
    await vi.advanceTimersByTimeAsync(2 * FETCH_MS);
    expect(shown.at(-1)).toBe(10); // a fetch that started after the last notice: nothing is left behind
    await vi.advanceTimersByTimeAsync(60_000);
    expect(counts.started).toBe(counts.answered); // and then it is quiet (no refetch loop)
    refetcher.stop();
    unsubscribe();
  });

  it("many notices during one fetch owe one more fetch, which starts when it ends", async () => {
    vi.useFakeTimers();
    const { client, server, counts, shown, unsubscribe } = setup();
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    takeDiag(0);
    refetcher.notice(); // idle: refetched at once
    expect(counts.started).toBe(2);
    server.version = 5;
    refetcher.notice();
    refetcher.notice();
    refetcher.notice();
    expect(counts.started).toBe(2); // held behind the running fetch
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    expect(counts.started).toBe(3); // the owed fetch
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    expect(shown.at(-1)).toBe(5);
    expect(counts.started).toBe(3);
    const report = takeDiag(0);
    expect([report.refetches, report.deferred]).toEqual([2, 1]);
    refetcher.stop();
    unsubscribe();
  });

  it("after stop, a fetch that ends owes nothing; other queries and inactive ones follow the usual rules", async () => {
    vi.useFakeTimers();
    const { client, counts, unsubscribe } = setup();
    client.setQueryData(["agents-usage", "off"], 1); // no observer: inactive
    client.setQueryData(["weather"], 1); // not an agents query
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    takeDiag(0);
    refetcher.notice();
    refetcher.notice(); // owed
    expect(takeDiag(0)).toMatchObject({ refetches: 1, deferred: 1 }); // the inactive one sends nothing: not counted
    expect(client.getQueryState(["agents-usage", "off"])?.isInvalidated).toBe(true);
    expect(client.getQueryState(["weather"])?.isInvalidated).toBe(false);
    refetcher.stop();
    await vi.advanceTimersByTimeAsync(3 * FETCH_MS);
    expect(counts.started).toBe(2);
    unsubscribe();
  });

  it("a query removed while it owes a fetch is forgotten", async () => {
    vi.useFakeTimers();
    const { client, counts, unsubscribe } = setup();
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(FETCH_MS);
    refetcher.notice();
    refetcher.notice();
    unsubscribe();
    client.removeQueries({ queryKey: ["agents-live"] });
    await vi.advanceTimersByTimeAsync(3 * FETCH_MS);
    expect(counts.started).toBe(2);
    refetcher.stop();
  });
});

/*
 * S4-perf F3 (docs/briefs/s4-profile-report.md, cause 4): a notice no longer refetches agents-health (its 10 s poll
 * stays), and refetches agents-usage and agents-projects at most once per NOTICE_THROTTLE_MS, with a trailing refetch
 * owed so the last change always lands. The HC-lag rule holds for them too: a running fetch is never aborted.
 */
function observe(client: QueryClient, key: string, server: { version: number }, fetchMs = 100) {
  const counts = { started: 0, aborted: 0, answered: 0 };
  const shown: number[] = [];
  const observer = new QueryObserver<number>(client, {
    queryKey: [key, "off"],
    refetchInterval: false,
    queryFn: ({ signal }) =>
      new Promise<number>((resolve, reject) => {
        counts.started += 1;
        const seen = server.version;
        const timer = setTimeout(() => {
          counts.answered += 1;
          resolve(seen);
        }, fetchMs);
        signal.addEventListener("abort", () => {
          clearTimeout(timer);
          counts.aborted += 1;
          reject(new DOMException("aborted", "AbortError"));
        });
      }),
  });
  const unsubscribe = observer.subscribe((result) => {
    if (result.data !== undefined && shown.at(-1) !== result.data) shown.push(result.data);
  });
  return { counts, shown, unsubscribe };
}

function quietClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

describe("S4-perf: which queries a notice refetches, and how often", () => {
  it("names the skipped and throttled keys", () => {
    expect(NOTICE_SKIPPED).toBe("agents-health");
    expect([...NOTICE_THROTTLED]).toEqual(["agents-usage", "agents-projects"]);
    expect(NOTICE_THROTTLE_MS).toBe(10_000);
  });

  it("a notice never refetches agents-health, while the board's queries are refetched on each one", async () => {
    vi.useFakeTimers();
    const client = quietClient();
    const server = { version: 0 };
    const health = observe(client, "agents-health", server);
    const live = observe(client, "agents-live", server);
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(200);
    for (let i = 0; i < 5; i += 1) {
      server.version += 1;
      refetcher.notice();
      await vi.advanceTimersByTimeAsync(1000);
    }
    expect(health.counts.started).toBe(1); // only its first fetch: nothing a notice signals changes it
    expect(live.counts.started).toBe(6);
    expect(client.getQueryState(["agents-health", "off"])?.isInvalidated).toBe(false);
    refetcher.stop();
    health.unsubscribe();
    live.unsubscribe();
  });

  it.each(["agents-usage", "agents-projects"])(
    "%s: at most one notice refetch per 10 s, and the last change always lands",
    async (key) => {
      vi.useFakeTimers();
      const client = quietClient();
      const server = { version: 0 };
      const { counts, shown, unsubscribe } = observe(client, key, server);
      const refetcher = noticeRefetcher(client);
      await vi.advanceTimersByTimeAsync(200);
      takeDiag(0);
      const starts: number[] = [];
      let seen = counts.started;
      for (let i = 0; i < 25; i += 1) {
        // 25 s of a working agent: a notice every second
        server.version += 1;
        refetcher.notice();
        await vi.advanceTimersByTimeAsync(1000);
        if (counts.started !== seen) {
          starts.push(i);
          seen = counts.started;
        }
      }
      // at once on the first notice, then at the end of each 10 s window (the second ends during the 20th second)
      expect(starts).toEqual([0, 9, 19]);
      expect(counts.started).toBe(4);
      expect(shown.at(-1)).toBe(20); // the last 5 notices are inside the third window...
      await vi.advanceTimersByTimeAsync(NOTICE_THROTTLE_MS);
      expect(counts.started).toBe(5); // ...so one trailing refetch is owed, and it lands
      expect(shown.at(-1)).toBe(25);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(counts.started).toBe(5); // and then it is quiet
      expect(counts.aborted).toBe(0);
      expect(takeDiag(0).refetches).toBe(4);
      refetcher.stop();
      unsubscribe();
    },
  );

  it("a trailing refetch that falls on a running fetch waits for it: never aborted, one more fetch after it", async () => {
    vi.useFakeTimers();
    const client = quietClient();
    const server = { version: 0 };
    const { counts, shown, unsubscribe } = observe(client, "agents-usage", server, 12_000);
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(12_000); // the first answer
    refetcher.notice(); // refetched at once: it runs until 24 s
    expect(counts.started).toBe(2);
    await vi.advanceTimersByTimeAsync(1000);
    server.version = 7;
    refetcher.notice(); // inside the window: owed at its end (22 s)
    await vi.advanceTimersByTimeAsync(9000);
    expect(counts.started).toBe(2); // the window ended while the fetch runs: held behind it
    await vi.advanceTimersByTimeAsync(2000);
    expect(counts.started).toBe(3); // and started as soon as it ended
    await vi.advanceTimersByTimeAsync(12_000);
    expect(shown.at(-1)).toBe(7);
    expect(counts.aborted).toBe(0);
    expect(counts.started).toBe(counts.answered);
    refetcher.stop();
    unsubscribe();
  });

  it("an owed trailing refetch is dropped by the query's removal and by stop()", async () => {
    vi.useFakeTimers();
    const client = quietClient();
    const server = { version: 0 };
    const usage = observe(client, "agents-usage", server);
    const projects = observe(client, "agents-projects", server);
    const refetcher = noticeRefetcher(client);
    await vi.advanceTimersByTimeAsync(200);
    refetcher.notice();
    await vi.advanceTimersByTimeAsync(1000);
    refetcher.notice(); // both owe a trailing refetch now
    projects.unsubscribe();
    client.removeQueries({ queryKey: ["agents-projects"] });
    await vi.advanceTimersByTimeAsync(NOTICE_THROTTLE_MS);
    expect(usage.counts.started).toBe(3); // usage's trailing refetch ran
    expect(projects.counts.started).toBe(2); // the removed one owed nothing
    const again = observe(client, "agents-projects", server); // mounted again: a new query, with no window of its own
    await vi.advanceTimersByTimeAsync(200);
    refetcher.notice();
    expect(again.counts.started).toBe(2); // refetched at once, not held by the removed query's window
    again.unsubscribe();
    refetcher.notice(); // owed at the end of the new window...
    refetcher.stop(); // ...and dropped
    await vi.advanceTimersByTimeAsync(2 * NOTICE_THROTTLE_MS);
    expect(usage.counts.started).toBe(3);
    usage.unsubscribe();
  });
});
