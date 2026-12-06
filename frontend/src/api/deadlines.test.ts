import { describe, expect, it, vi } from "vitest";
import { deadlineRemaining, graceRemaining } from "@/api/deadlines";

describe("deadline countdowns", () => {
  it("counts down from remaining_seconds and the time of the response, across a fake 2 s", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-11-13T10:00:00Z"));
      const receivedAt = Date.now();
      const task = { remaining_seconds: 100, grace_remaining_seconds: 3700 };
      expect(deadlineRemaining(task, receivedAt, Date.now())).toBe(100);
      vi.advanceTimersByTime(2000);
      expect(deadlineRemaining(task, receivedAt, Date.now())).toBe(98);
      expect(graceRemaining(task, receivedAt, Date.now())).toBe(3698);
    } finally {
      vi.useRealTimers();
    }
  });

  it("goes negative past the deadline, while grace is floored at 0", () => {
    const task = { remaining_seconds: 1.5, grace_remaining_seconds: 2 };
    expect(deadlineRemaining(task, 0, 4000)).toBe(-2.5);
    expect(graceRemaining(task, 0, 4000)).toBe(0);
  });

  it("ignores the ISO times entirely (DST-proof): only the seconds fields matter", () => {
    const task = {
      remaining_seconds: 60,
      grace_remaining_seconds: 3660,
      start: "x",
      deadline: "not even a date",
    };
    expect(deadlineRemaining(task, 10_000, 10_000)).toBe(60);
  });
});
