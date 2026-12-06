import { afterEach, describe, expect, it, vi } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import { STREAM_KEYS, type StreamBodies } from "@/api/schemas";
import { CONNECTING_GRACE_MS, createStream } from "@/api/stream";
import { FakeEventSource } from "@/test/fake-event-source";

const URL = "http://127.0.0.1:8000/api/stream";
const events = loadCapture("ok").streamEvents;
const systemBody = events.find((e) => e.event === "system")?.data.body as Record<string, unknown>;
const weatherBody = events.find((e) => e.event === "weather")?.data.body as Record<string, unknown>;

const envelope = (version: number, body: unknown, extra: Record<string, unknown> = {}) => ({
  version,
  available: true,
  body,
  error: null,
  ...extra,
});

function setup(options: { report?: (path: string, issue: string) => void; reconnectDelayMs?: number } = {}) {
  const clock = { now: 1_000 };
  const report = options.report ?? vi.fn();
  const stream = createStream({
    url: URL,
    EventSource: FakeEventSource,
    now: () => clock.now,
    report,
    ...(options.reconnectDelayMs === undefined ? {} : { reconnectDelayMs: options.reconnectDelayMs }),
  });
  return { stream, clock, report, source: FakeEventSource.latest };
}

describe("createStream", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("opens one connection to the URL and keeps the first snapshot of a key, validated, with its receive time", () => {
    const { stream, source, clock } = setup();
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(source.url).toBe(URL);
    expect(stream.getStatus()).toBe("connecting");
    source.open();
    clock.now = 5_000;
    source.send("system", envelope(1, systemBody));
    const entry = stream.getEntry("system");
    expect(entry).toMatchObject({ version: 1, available: true, error: null, receivedAt: 5_000 });
    expect(entry?.body?.cpu_pct).toBe(systemBody["cpu_pct"]);
    expect(stream.getEntry("weather")).toBeUndefined();
    expect(stream.getStatus()).toBe("open");
  });

  it("keeps an unavailable event (no body, the 503's error) as such", () => {
    const { stream, source } = setup();
    source.open();
    source.send("system", { version: 3, available: false, body: null, error: "sampler down" });
    expect(stream.getEntry("system")).toMatchObject({
      version: 3,
      available: false,
      body: null,
      error: "sampler down",
    });
  });

  it("ignores an event for a key it does not know (an older backend's gcp, removed in W0)", () => {
    const { stream, source } = setup();
    source.open();
    source.send("gcp", { version: 3, available: false, body: null, error: "no key file" });
    expect(stream.getEntry("gcp" as never)).toBeUndefined();
    expect(STREAM_KEYS).not.toContain("gcp");
    expect(stream.getStatus()).toBe("open");
  });

  it("ignores a version that is not higher within a connection, and keeps the other keys' entries untouched", () => {
    const { stream, source } = setup();
    source.open();
    source.send("system", envelope(5, systemBody));
    source.send("weather", envelope(1, weatherBody));
    const weatherEntry = stream.getEntry("weather");
    source.send("system", envelope(5, { ...systemBody, cpu_pct: 1 }));
    source.send("system", envelope(4, { ...systemBody, cpu_pct: 2 }));
    expect(stream.getEntry("system")?.body?.cpu_pct).toBe(systemBody["cpu_pct"]);
    source.send("system", envelope(6, { ...systemBody, cpu_pct: 3 }));
    expect(stream.getEntry("system")?.version).toBe(6);
    expect(stream.getEntry("weather")).toBe(weatherEntry); // same reference: nothing re-renders for it
  });

  it("accepts a lower version after a reconnect (a new open is a fresh snapshot)", () => {
    const { stream, source } = setup();
    source.open();
    source.send("system", envelope(40, systemBody));
    source.fail();
    expect(stream.getStatus()).toBe("connecting");
    source.open();
    expect(stream.getStatus()).toBe("open");
    source.send("system", envelope(1, { ...systemBody, cpu_pct: 77 }));
    expect(stream.getEntry("system")).toMatchObject({ version: 1 });
    expect(stream.getEntry("system")?.body?.cpu_pct).toBe(77);
  });

  it("a bad body keeps the previous good value and sets error 'unexpected response', reported once per key", () => {
    const { stream, source, report } = setup();
    source.open();
    source.send("system", envelope(1, systemBody));
    source.send("system", envelope(2, { cpu_pct: "high" }));
    source.send("system", envelope(3, { cpu_pct: "higher" }));
    const entry = stream.getEntry("system");
    expect(entry?.body?.cpu_pct).toBe(systemBody["cpu_pct"]);
    expect(entry).toMatchObject({ available: true, error: "unexpected response", version: 3 });
    expect(report).toHaveBeenCalledTimes(1);
    expect(JSON.stringify(vi.mocked(report).mock.calls)).not.toContain("higher");
    source.send("system", envelope(4, systemBody));
    expect(stream.getEntry("system")?.error).toBeNull(); // a good body clears it
  });

  it("a bad body with nothing before it is unavailable; junk and wrong-shape payloads are survived", () => {
    const { stream, source, report } = setup();
    source.open();
    source.send("weather", envelope(1, { nope: true }));
    expect(stream.getEntry("weather")).toMatchObject({
      available: false,
      body: null,
      error: "unexpected response",
    });
    source.send("hn", "this is not json");
    source.send("hn", JSON.stringify({ version: "x" }));
    source.send("news", JSON.stringify(null));
    expect(stream.getEntry("hn")).toMatchObject({
      available: false,
      error: "unexpected response",
      version: 0,
    });
    expect(stream.getEntry("news")?.error).toBe("unexpected response");
    expect(report).toHaveBeenCalledTimes(3);
    source.sendRaw("hn", 42); // a payload that is not even a string
    expect(stream.getEntry("hn")?.error).toBe("unexpected response");
  });

  it("goes down when the browser gives up (CLOSED) and opens a new connection after the delay", () => {
    vi.useFakeTimers();
    const { stream, source } = setup({ reconnectDelayMs: 1000 });
    source.open();
    source.fail({ closed: true });
    expect(stream.getStatus()).toBe("down");
    expect(source.closed).toBe(true);
    vi.advanceTimersByTime(999);
    expect(FakeEventSource.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(FakeEventSource.instances).toHaveLength(2);
    expect(stream.getStatus()).toBe("down"); // stays down until an open, so a persistent refusal does not flicker
    FakeEventSource.latest.open();
    expect(stream.getStatus()).toBe("open");
  });

  it("while the browser retries it is connecting, and down once that lasts more than 5 s; an open ends it", () => {
    vi.useFakeTimers();
    const { stream, source } = setup();
    source.fail(); // the first attempt failed, the browser retries
    vi.advanceTimersByTime(CONNECTING_GRACE_MS - 1);
    source.fail(); // another failed retry does not restart the grace period
    expect(stream.getStatus()).toBe("connecting");
    vi.advanceTimersByTime(1);
    expect(stream.getStatus()).toBe("down");
    source.fail(); // still down, no change
    expect(stream.getStatus()).toBe("down");
    source.open();
    expect(stream.getStatus()).toBe("open");
    vi.advanceTimersByTime(CONNECTING_GRACE_MS * 2);
    expect(stream.getStatus()).toBe("open");
  });

  it("notifies subscribers on every change, and not after unsubscribing", () => {
    const { stream, source } = setup();
    const listener = vi.fn();
    const unsubscribe = stream.subscribe(listener);
    source.open();
    source.send("system", envelope(1, systemBody));
    expect(listener).toHaveBeenCalledTimes(2);
    unsubscribe();
    source.send("system", envelope(2, systemBody));
    expect(listener).toHaveBeenCalledTimes(2);
  });

  it("shares one connection between several subscribers", () => {
    const { stream, source } = setup();
    const [a, b] = [vi.fn(), vi.fn()];
    stream.subscribe(a);
    stream.subscribe(b);
    source.open();
    expect(FakeEventSource.instances).toHaveLength(1);
    expect([a.mock.calls.length, b.mock.calls.length]).toEqual([1, 1]);
  });

  it("applyBody puts a refresh answer into the key at once, but never an older one over a newer one", () => {
    const { stream, source, clock } = setup();
    source.open();
    source.send("weather", envelope(7, { ...weatherBody, fetched_at: "2026-11-13T10:00:05Z" }));
    clock.now = 9_000;
    stream.applyBody("weather", {
      ...(weatherBody as unknown as StreamBodies["weather"]),
      fetched_at: "2026-11-13T10:00:01Z",
    });
    expect(stream.getEntry("weather")?.body?.fetched_at).toBe("2026-11-13T10:00:05Z");
    stream.applyBody("weather", {
      ...(weatherBody as unknown as StreamBodies["weather"]),
      fetched_at: "2026-11-13T10:00:09Z",
      temperature: 11,
    });
    expect(stream.getEntry("weather")).toMatchObject({ version: 7, receivedAt: 9_000 });
    expect(stream.getEntry("weather")?.body?.temperature).toBe(11);
    // fetched_at without a fraction sorts after one with it as text, but is older as a time
    stream.applyBody("weather", {
      ...(weatherBody as unknown as StreamBodies["weather"]),
      fetched_at: "2026-11-13T10:00:09.250000Z",
      temperature: 12,
    });
    stream.applyBody("weather", {
      ...(weatherBody as unknown as StreamBodies["weather"]),
      fetched_at: "2026-11-13T10:00:09Z",
      temperature: 13,
    });
    expect(stream.getEntry("weather")?.body?.temperature).toBe(12);
    stream.applyBody("weather", {
      ...(weatherBody as unknown as StreamBodies["weather"]),
      fetched_at: "2026-11-13T10:00:09.250000Z",
      temperature: 11,
    });
    // a key with no entry yet takes it too
    stream.applyBody("news", {
      ...(events.find((e) => e.event === "news")?.data.body as unknown as StreamBodies["news"]),
    });
    expect(stream.getEntry("news")).toMatchObject({ version: 0, available: true });
    // and the next real event of that key is still accepted
    source.send("weather", envelope(8, { ...weatherBody, temperature: 12 }));
    expect(stream.getEntry("weather")?.body?.temperature).toBe(12);
  });

  it("close() stops everything: the source is closed and no reconnect or grace timer fires", () => {
    vi.useFakeTimers();
    const { stream, source } = setup({ reconnectDelayMs: 10 });
    source.fail({ closed: true });
    stream.close();
    vi.advanceTimersByTime(60_000);
    expect(FakeEventSource.instances).toHaveLength(1);
    expect(source.closed).toBe(true);
    expect(stream.getStatus()).toBe("down");
  });

  it("falls back to the global EventSource when none is injected", () => {
    const original = globalThis.EventSource;
    vi.stubGlobal("EventSource", FakeEventSource);
    try {
      const stream = createStream({ url: URL });
      expect(FakeEventSource.instances).toHaveLength(1);
      stream.close();
    } finally {
      vi.stubGlobal("EventSource", original);
    }
  });
});
