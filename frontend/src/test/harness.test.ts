import { describe, expect, it, vi } from "vitest";
import { takeConsoleCalls } from "./console-guard";

describe("test harness", () => {
  it("records console.error and console.warn so the test fails in afterEach (the guard), even after restoreAllMocks", () => {
    vi.restoreAllMocks();
    console.error("stray error");
    console.warn("stray warning");
    // Drain to pass this test; an undrained call fails it (shown by hand in the F1 report).
    expect(takeConsoleCalls()).toEqual(["console.error: stray error", "console.warn: stray warning"]);
  });

  it("makes MSW refuse a request with no handler", async () => {
    const failure = await fetch("http://127.0.0.1:59999/unhandled").then(
      () => undefined,
      (error: unknown) => error,
    );
    expect(failure).toBeInstanceOf(Error);
    const text = String(failure) + String((failure as Error).cause);
    expect(text).toMatch(/handler|unhandled/i);
    takeConsoleCalls();
  });
});
