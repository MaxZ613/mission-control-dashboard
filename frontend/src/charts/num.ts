/**
 * Number hygiene for the charts: nothing here lets a NaN or an Infinity reach an SVG attribute.
 * Rule: NaN counts as 0; an infinity clamps to the nearest bound; series drop non-finite points.
 */

/** Clamps to [min, max]; NaN becomes `min`. */
export function clamp(value: number, min: number, max: number): number {
  if (Number.isNaN(value)) return min;
  return Math.min(max, Math.max(min, value));
}

/** The finite numbers of a list, in order. */
export function finiteOnly(values: readonly number[]): number[] {
  return values.filter((value) => Number.isFinite(value));
}

/** Rounds for SVG output so paths stay short and stable. */
export function r2(value: number): number {
  return Math.round(value * 100) / 100;
}

/** A gradient id safe to use in `url(#...)`: React's useId contains colons. */
export function gradientId(base: string, name: string): string {
  return `${name}-${base.replace(/[^a-zA-Z0-9_-]/g, "")}`;
}
