/**
 * Colour rules. Each returns a token name, never a colour: V1's cyan is the `accent` token. The widget rules come
 * from V1 (backend plan §9.3 frontend notes) and win over the generic ring rule where they differ.
 */

export type Tone = "accent" | "amber" | "red";

/** A gradient's two stops, as CSS variable names without the `var()`. */
export type RingTone = readonly [from: string, to: string];

/** The mockup's ring gradient: 85 and above red to amber, 70 and above amber to accent2, else accent to accent2. */
export function ringTone(pct: number): RingTone {
  if (pct >= 85) return ["--red", "--amber"];
  if (pct >= 70) return ["--amber", "--accent2"];
  return ["--accent", "--accent2"];
}

function bands(value: number, amberFrom: number, redFrom: number): Tone {
  if (value >= redFrom) return "red";
  if (value >= amberFrom) return "amber";
  return "accent";
}

/** System metric values: accent below 70, amber from 70 to below 85, red from 85. */
export function systemTone(pct: number): Tone {
  return bands(pct, 70, 85);
}

/** A price change's colour: green from zero up (an unchanged price is green, as the sparkline has always had it), red below. */
export function changeTone(change: number): "green" | "red" {
  return change >= 0 ? "green" : "red";
}

/** V1's bar scales, in bytes per second: network (down + up) and disk I/O (read + write). */
export const NETWORK_BAR_SCALE = 25 * 1024 * 1024;
export const DISK_BAR_SCALE = 100 * 1024 * 1024;

/** A rate as a 0-1 share of a bar scale, clamped. Non-finite or negative input is 0. */
export function barFraction(rate: number, scale: number): number {
  if (!Number.isFinite(rate) || !(scale > 0)) return 0;
  return Math.min(1, Math.max(0, rate / scale));
}
