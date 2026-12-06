import { http } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  agentsHealthSchema,
  NOTICE_WATCHDOG_MS,
  openAgentsNotices,
  postDiag,
  signedRequest,
  type NoticeSource,
} from "@/api/agents";
import { countDiag, DIAG_FIELDS, noteFetch, resetDiag, setDiagState, takeDiag } from "@/api/agentsDiag";
import { AGENTS_BASE, healthBody, signedJson } from "@/test/agents";
import { server } from "@/test/server";

/* HC-lag (docs/briefs/s4-hc-lag-report.md): the change notices' counters, the watchdog for a frozen connection, the
 * back-off reset on open, and the once-a-minute report. */

class Notices implements NoticeSource {
  static made: Notices[] = [];
  listeners = new Map<string, (event: Event) => void>();
  closed = false;
  constructor(readonly url: string) {
    Notices.made.push(this);
  }
  addEventListener(type: string, listener: (event: Event) => void): void {
    this.listeners.set(type, listener);
  }
  close(): void {
    this.closed = true;
  }
  emit(type: string): void {
    this.listeners.get(type)?.(new Event(type));
  }
}

afterEach(() => {
  Notices.made = [];
  vi.useRealTimers();
  resetDiag();
});

const noReport = () => Promise.resolve();

function tickets() {
  let n = 0;
  return vi.fn(() => Promise.resolve(String(++n).padStart(32, "0")));
}

describe("the diagnostics counters", () => {
  it("a report has exactly the server's fields, and the counts start again after it", () => {
    countDiag("notices");
    countDiag("notices");
    countDiag("deferred");
    noteFetch(120.4, "ok");
    noteFetch(1800, "aborted");
    noteFetch(Number.NaN, "failed");
    setDiagState(1);
    const report = takeDiag(59_600);
    expect(Object.keys(report)).toEqual([...DIAG_FIELDS]);
    expect(report).toMatchObject({
      interval_s: 60,
      notices: 2,
      deferred: 1,
      fetch_ok: 1,
      fetch_aborted: 1,
      fetch_failed: 1,
      fetch_max_ms: 1800,
      fetch_slow: 1,
      state: 1,
    });
    expect(takeDiag(0)).toMatchObject({ notices: 0, fetch_ok: 0, fetch_max_ms: 0, state: 1 }); // the state is kept
  });

  it("a signed GET is timed and its outcome counted; an aborted one counts as aborted; a POST is not counted", async () => {
    server.use(
      http.get(`${AGENTS_BASE}/api/agents/health`, ({ request }) => signedJson(request, healthBody())),
      http.post(`${AGENTS_BASE}/api/agents/diag`, ({ request }) =>
        signedJson(request, { ok: true, logged: true }),
      ),
    );
    await signedRequest("GET", "/api/agents/health", agentsHealthSchema);
    const controller = new AbortController();
    controller.abort();
    await expect(
      signedRequest("GET", "/api/agents/health", agentsHealthSchema, { signal: controller.signal }),
    ).rejects.toBeDefined();
    server.use(http.get(`${AGENTS_BASE}/api/agents/health`, () => Response.error()));
    await expect(signedRequest("GET", "/api/agents/health", agentsHealthSchema)).rejects.toMatchObject({
      error: "unreachable",
    });
    // an answer that arrived but is unusable (no proof) is a failure too, not an answer
    server.use(http.get(`${AGENTS_BASE}/api/agents/health`, () => new Response("{}", { status: 200 })));
    await expect(signedRequest("GET", "/api/agents/health", agentsHealthSchema)).rejects.toMatchObject({
      error: "unverified answer",
    });
    expect(takeDiag(0)).toMatchObject({ fetch_ok: 1, fetch_aborted: 1, fetch_failed: 2 });
    await postDiag(takeDiag(0));
    expect(takeDiag(0)).toMatchObject({ fetch_ok: 0, fetch_aborted: 0, fetch_failed: 0 });
  });

  it("postDiag sends the report signed, as JSON, to the diag route", async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${AGENTS_BASE}/api/agents/diag`, async ({ request }) => {
        bodies.push(await request.clone().json());
        return signedJson(request, { ok: true, logged: false });
      }),
    );
    countDiag("pings");
    await expect(postDiag(takeDiag(60_000))).resolves.toEqual({ ok: true, logged: false });
    expect(bodies).toEqual([expect.objectContaining({ interval_s: 60, pings: 1, state: 3 })]);
  });
});

describe("openAgentsNotices: HC-lag", () => {
  it("a connection silent for the watchdog time is closed and opened again; a ping or a notice keeps it", async () => {
    vi.useFakeTimers();
    const getTicket = tickets();
    const onNotice = vi.fn();
    const stop = openAgentsNotices({
      onNotice,
      EventSource: Notices,
      getTicket,
      retryMs: 100,
      report: noReport,
      reportMs: 3_600_000,
    });
    await vi.advanceTimersByTimeAsync(0);
    Notices.made[0]?.emit("open");
    for (let i = 0; i < 4; i += 1) {
      await vi.advanceTimersByTimeAsync(NOTICE_WATCHDOG_MS - 1);
      Notices.made[0]?.emit(i % 2 === 0 ? "ping" : "agents");
    }
    expect(Notices.made).toHaveLength(1); // alive for 3 minutes on pings and notices
    expect(onNotice).toHaveBeenCalledTimes(2); // a ping is no notice
    await vi.advanceTimersByTimeAsync(NOTICE_WATCHDOG_MS);
    expect(Notices.made[0]?.closed).toBe(true); // frozen: nothing for 45 s
    await vi.advanceTimersByTimeAsync(100);
    expect(Notices.made).toHaveLength(2);
    expect(getTicket).toHaveBeenCalledTimes(2);
    Notices.made[0]?.emit("error"); // a late error from the dropped one retries no second time
    Notices.made[0]?.emit("agents"); // ... and its notice is no notice
    await vi.advanceTimersByTimeAsync(10_000);
    expect(getTicket).toHaveBeenCalledTimes(2);
    expect(onNotice).toHaveBeenCalledTimes(2);
    expect(takeDiag(0)).toMatchObject({ watchdog: 1, pings: 2, notices: 2, opens: 1, errors: 0, tickets: 2 });
    stop();
  });

  it("a connection that never opens is dropped by the watchdog too", async () => {
    vi.useFakeTimers();
    const getTicket = tickets();
    const stop = openAgentsNotices({
      onNotice: vi.fn(),
      EventSource: Notices,
      getTicket,
      retryMs: 100,
      report: noReport,
    });
    await vi.advanceTimersByTimeAsync(NOTICE_WATCHDOG_MS + 100);
    expect(Notices.made).toHaveLength(2);
    expect(Notices.made[0]?.closed).toBe(true);
    stop();
  });

  it("an open connection sets the back-off back to its start (not only a notice)", async () => {
    vi.useFakeTimers();
    let fail = 3;
    let n = 0;
    const getTicket = vi.fn(() =>
      fail-- > 0 ? Promise.reject(new Error("down")) : Promise.resolve(String(++n).padStart(32, "0")),
    );
    const stop = openAgentsNotices({
      onNotice: vi.fn(),
      EventSource: Notices,
      getTicket,
      retryMs: 100,
      report: noReport,
    });
    await vi.advanceTimersByTimeAsync(0); // fails: next in 100
    await vi.advanceTimersByTimeAsync(100); // fails: next in 200
    await vi.advanceTimersByTimeAsync(200); // fails: next in 400
    await vi.advanceTimersByTimeAsync(400); // opens
    expect(Notices.made).toHaveLength(1);
    Notices.made[0]?.emit("open");
    Notices.made[0]?.emit("error"); // a quiet store: no notice ever came, but it was open
    await vi.advanceTimersByTimeAsync(100);
    expect(Notices.made).toHaveLength(2); // 100 ms, not 800
    expect(takeDiag(0)).toMatchObject({ ticket_failures: 3, tickets: 2, opens: 1, errors: 1, state: 0 });
    stop();
    expect(takeDiag(0).state).toBe(3);
  });

  it("reports once a minute while it runs, with the interval's counts, and not after stop", async () => {
    vi.useFakeTimers();
    const report = vi.fn(() => Promise.reject(new Error("lost"))); // a lost report is only a missing line
    const stop = openAgentsNotices({ onNotice: vi.fn(), EventSource: Notices, getTicket: tickets(), report });
    await vi.advanceTimersByTimeAsync(0);
    Notices.made[0]?.emit("open");
    Notices.made[0]?.emit("agents");
    await vi.advanceTimersByTimeAsync(30_000);
    Notices.made[0]?.emit("ping");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report).toHaveBeenLastCalledWith(
      expect.objectContaining({
        interval_s: 60,
        notices: 1,
        pings: 1,
        opens: 1,
        tickets: 1,
        watchdog: 0,
        state: 1,
      }),
    );
    Notices.made[0]?.emit("ping");
    await vi.advanceTimersByTimeAsync(30_000);
    Notices.made[0]?.emit("ping");
    await vi.advanceTimersByTimeAsync(30_000);
    expect(report).toHaveBeenLastCalledWith(
      expect.objectContaining({ notices: 0, pings: 2, opens: 0, watchdog: 0, state: 1 }),
    );
    stop();
    await vi.advanceTimersByTimeAsync(180_000);
    expect(report).toHaveBeenCalledTimes(2);
  });

  it("without EventSource there is no report either", async () => {
    vi.useFakeTimers();
    const report = vi.fn(() => Promise.resolve());
    const stop = openAgentsNotices({ onNotice: vi.fn(), getTicket: tickets(), report });
    await vi.advanceTimersByTimeAsync(120_000);
    expect(report).not.toHaveBeenCalled();
    stop();
  });
});
