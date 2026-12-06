import { describe, expect, it } from "vitest";
import {
  DISK_BAR_SCALE,
  NETWORK_BAR_SCALE,
  barFraction,
  changeTone,
  ringTone,
  systemTone,
  type Tone,
} from "./tone";

describe("ringTone (the mockup's gradient pairs)", () => {
  it.each([
    [0, ["--accent", "--accent2"]],
    [69.99, ["--accent", "--accent2"]],
    [70, ["--amber", "--accent2"]],
    [84.99, ["--amber", "--accent2"]],
    [85, ["--red", "--amber"]],
    [100, ["--red", "--amber"]],
  ])("%d%%", (pct, expected) => {
    expect(ringTone(pct)).toEqual(expected);
  });
});

describe("V1 widget tone rules, on every boundary", () => {
  const rules: [string, (value: number) => Tone, number, Tone][] = [
    ["systemTone", systemTone, 69.99, "accent"],
    ["systemTone", systemTone, 70, "amber"],
    ["systemTone", systemTone, 84.99, "amber"],
    ["systemTone", systemTone, 85, "red"],
  ];
  it.each(rules)("%s at %d -> %s", (_name, fn, value, expected) => {
    expect(fn(value)).toBe(expected);
  });

  it("treats NaN as the calm tone", () => {
    expect(systemTone(Number.NaN)).toBe("accent");
  });
});

describe("bar scales", () => {
  it("keeps V1's scales in bytes per second", () => {
    expect(NETWORK_BAR_SCALE).toBe(26_214_400);
    expect(DISK_BAR_SCALE).toBe(104_857_600);
  });

  it("clamps bar fractions and survives bad input", () => {
    expect(barFraction(NETWORK_BAR_SCALE / 2, NETWORK_BAR_SCALE)).toBe(0.5);
    expect(barFraction(NETWORK_BAR_SCALE * 3, NETWORK_BAR_SCALE)).toBe(1);
    expect(barFraction(-1, NETWORK_BAR_SCALE)).toBe(0);
    expect(barFraction(Number.NaN, NETWORK_BAR_SCALE)).toBe(0);
    expect(barFraction(Infinity, NETWORK_BAR_SCALE)).toBe(0);
    expect(barFraction(5, 0)).toBe(0);
  });
});

describe("changeTone (Markets: the percent chip and the sparkline share it)", () => {
  it.each([
    [0.01, "green"],
    [0, "green"],
    [-0, "green"],
    [-0.01, "red"],
    [Number.NaN, "red"],
  ])("a change of %s is %s", (change, tone) => {
    expect(changeTone(change)).toBe(tone);
  });
});
