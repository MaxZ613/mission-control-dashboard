import type { Location } from "@/api/schemas";

/** The settings object a form edits: the property names are the fields' `key`s. */
export type Draft = Record<string, unknown>;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** Deep equality for JSON-like values (a draft against what is saved), independent of key order. */
export function sameValue(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    return a.every((item, index) => sameValue(item, b[index]));
  }
  if (isRecord(a) && isRecord(b)) {
    const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
    return [...keys].every((key) => sameValue(a[key], b[key]));
  }
  return false;
}

/**
 * Parses a card's own settings the way the backend reads them: valid, and with no key the schema does not know (the backend
 * forbids extra keys and then uses the default, so a card holding one must not show it as its own).
 */
export function parseOwnSettings(
  schema: { safeParse: (value: unknown) => { success: boolean; data?: unknown } },
  value: unknown,
): { success: true; data: Draft } | { success: false } {
  const parsed = schema.safeParse(value);
  if (!parsed.success || !isRecord(parsed.data) || !isRecord(value)) return { success: false };
  const known = new Set(Object.keys(parsed.data));
  return Object.keys(value).every((key) => known.has(key))
    ? { success: true, data: parsed.data }
    : { success: false };
}

export function asStringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

export function asLocation(value: unknown): Location | null {
  if (!isRecord(value)) return null;
  const { name, latitude, longitude, station } = value;
  if (typeof name !== "string" || typeof latitude !== "number" || typeof longitude !== "number") return null;
  return { name, latitude, longitude, station: typeof station === "string" ? station : null };
}

export const asText = (value: unknown): string => (typeof value === "string" ? value : "");
export const asBool = (value: unknown): boolean => value === true;
