import { describe, expect, it } from "vitest";
import {
  DASH,
  MINUS,
  bytesRate,
  compact,
  countdown,
  money,
  percent,
  signedPercent,
  timeAgo,
  clockTime,
} from "./format";

const MB = 1024 * 1024;
const GB = MB * 1024;

describe("bytesRate (V1 format_bytes_rate)", () => {
  // Expected strings come from V1's own function run once under Python (the repo .venv):
  //   f"{b/1024**3:.1f} GB/s" / f"{b/1024**2:.1f} MB/s" / f"{b/1024:.0f} KB/s" / f"{b:.0f} B/s"
  // Python rounds exact ties to even; JavaScript's toFixed rounds them up, so the .5 / .25 / .75 rows matter.
  it.each([
    [0, "0 B/s"],
    [0.5, "0 B/s"],
    [1.5, "2 B/s"],
    [2.5, "2 B/s"],
    [1023, "1023 B/s"],
    [1023.5, "1024 B/s"],
    [1024, "1 KB/s"],
    [1536, "2 KB/s"],
    [2560, "2 KB/s"],
    [3584, "4 KB/s"],
    [1048575, "1024 KB/s"],
    [1048576, "1.0 MB/s"],
    [MB * 1.25, "1.2 MB/s"],
    [MB * 1.75, "1.8 MB/s"],
    [MB * 2.25, "2.2 MB/s"],
    [1073741823, "1024.0 MB/s"],
    [1073741824, "1.0 GB/s"],
    [GB * 1.25, "1.2 GB/s"],
    [GB * 1.75, "1.8 GB/s"],
    [2201170739.2, "2.0 GB/s"],
    [524340428.8, "500.1 MB/s"],
  ])("%d -> %s", (input, expected) => {
    expect(bytesRate(input)).toBe(expected);
  });

  it("clamps negatives to 0 B/s and shows a dash for NaN and the infinities", () => {
    expect(bytesRate(-5)).toBe("0 B/s");
    expect(bytesRate(Number.NaN)).toBe(DASH);
    expect(bytesRate(Infinity)).toBe(DASH);
    expect(bytesRate(-Infinity)).toBe(DASH);
  });
});

describe("compact", () => {
  it.each([
    [0, "0"],
    [999, "999"],
    [1000, "1.0K"],
    [41_200, "41.2K"],
    [412_000, "412K"],
    [999_499, "999K"],
    [999_500, "1.0M"],
    [999_999, "1.0M"],
    [41_200_000, "41.2M"],
    [1_000_000_000, "1.0B"],
    [2_500_000_000_000, "2.5T"],
    [-412_000, `${MINUS}412K`],
    [12.4, "12"],
    [-0.4, "0"],
    [99_950, "100K"],
    [99_950_000, "100M"],
  ])("%d -> %s", (input, expected) => {
    expect(compact(input)).toBe(expected);
  });

  it("gives a dash for non-finite input", () => {
    expect(compact(Number.NaN)).toBe(DASH);
    expect(compact(Infinity)).toBe(DASH);
  });
});

describe("percent, money, signedPercent", () => {
  it("formats percentages with the requested digits and never shows -0", () => {
    expect(percent(71)).toBe("71%");
    expect(percent(71.44, 1)).toBe("71.4%");
    expect(percent(-0.2)).toBe("0%");
    expect(percent(-3.5)).toBe("-4%");
    expect(percent(Number.NaN)).toBe(DASH);
  });

  it("formats money with separators and a real minus sign", () => {
    expect(money(693.38)).toBe("$693.38");
    expect(money(1234567.891)).toBe("$1,234,567.89");
    expect(money(0)).toBe("$0.00");
    expect(money(-5)).toBe(`${MINUS}$5.00`);
    expect(money(-0.001)).toBe("$0.00");
    expect(money(Infinity)).toBe(DASH);
  });

  it("signs percentages with a plus or a real minus, and leaves zero unsigned", () => {
    expect(signedPercent(0.8)).toBe("+0.8%");
    expect(signedPercent(-0.3)).toBe(`${MINUS}0.3%`);
    expect(signedPercent(0)).toBe("0.0%");
    expect(signedPercent(-0.04)).toBe("0.0%");
    expect(signedPercent(12.5, 2)).toBe("+12.50%");
    expect(signedPercent(Number.NaN)).toBe(DASH);
    expect(signedPercent(-Infinity)).toBe(DASH);
  });
});

describe("timeAgo", () => {
  const now = Date.UTC(2026, 10, 13, 12, 0, 0);
  it.each([
    [0, "0 s ago"],
    [58, "58 s ago"],
    [59.9, "59 s ago"],
    [60, "1 min ago"],
    [300, "5 min ago"],
    [3599, "59 min ago"],
    [3600, "1 h ago"],
    [3 * 3600 + 59, "3 h ago"],
    [86_399, "23 h ago"],
    [86_400, "1 d ago"],
    [2 * 86_400 + 5, "2 d ago"],
  ])("%d s old -> %s", (age, expected) => {
    expect(timeAgo(now - age * 1000, now)).toBe(expected);
  });

  it("accepts Dates and ISO strings, treats the future as 0 s, and dashes unparseable input", () => {
    expect(timeAgo(new Date(now - 5000), new Date(now))).toBe("5 s ago");
    expect(timeAgo("2026-11-13T11:55:00Z", now)).toBe("5 min ago");
    expect(timeAgo(now + 60_000, now)).toBe("0 s ago");
    expect(timeAgo("not a date", now)).toBe(DASH);
    expect(timeAgo(Number.NaN, now)).toBe(DASH);
    expect(timeAgo(now, Infinity)).toBe(DASH);
  });
});

describe("countdown", () => {
  it.each([
    [30, "30s"],
    [59.9, "59s"],
    [60, "1m"],
    [45 * 60, "45m"],
    [3599, "59m"],
    [3600, "1h"],
    [2 * 3600 + 17 * 60 + 5, "2h 17m"],
    [86_399, "23h 59m"],
    [86_400, "1d"],
    [86_400 + 14 * 3600, "1d 14h"],
    [6 * 86_400, "6d"],
    [6 * 86_400 + 3599, "6d"],
    [0, "0s"],
    [0.9, "0s"],
    [-100, "0s"],
    [Number.NaN, "0s"],
    [Infinity, DASH],
    [-Infinity, "0s"],
  ])("%d s -> %s", (input, expected) => {
    expect(countdown(input)).toBe(expected);
  });
});

describe("clockTime", () => {
  const local = (h: number, m: number, day = 12) => new Date(2026, 10, day, h, m).getTime() / 1000; // 2026-11-12 is a Thursday
  it("is HH:MM, 24 hours, zero padded", () => {
    expect(clockTime(local(14, 35))).toBe("14:35");
    expect(clockTime(local(9, 5))).toBe("09:05");
    expect(clockTime(local(0, 0))).toBe("00:00");
    expect(clockTime(local(23, 59))).toBe("23:59");
  });
  it("adds the short weekday when asked", () => {
    expect(clockTime(local(14, 35), true)).toBe("Thu 14:35");
    expect(clockTime(local(8, 0, 13), true)).toBe("Fri 08:00");
  });
  it("gives a dash for an unusable value", () => {
    expect(clockTime(Number.NaN)).toBe(DASH);
    expect(clockTime(Number.POSITIVE_INFINITY, true)).toBe(DASH);
  });
});
