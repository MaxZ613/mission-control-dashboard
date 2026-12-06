import { useCallback, useSyncExternalStore } from "react";

/*
 * s4-ui (Draft 2 M4): what a viewer chose to keep open or closed, remembered per viewer in localStorage. Extracted from
 * B6b's run tree (its key `mc.agents.tree.v1:<scope>` and its behaviour are unchanged) and parameterised by key, so the
 * Run details folds (`mc.agents.folds.v1`), the Agents page cards (`mc.agents.cards.v1`), the Launched groups
 * (`mc.agents.launched.v1`) and the Settings tab (`mc.settings.tab.v1`) use the one pattern. Every storage call is
 * wrapped: blocked storage or a planted value is "nothing remembered", and a choice made then still holds for the
 * session.
 */

/** The explicit open/close choices, by id. */
export type Choices = Readonly<Record<string, boolean>>;
export const NO_CHOICES: Choices = Object.freeze({});
/** The explicit choices kept per key (the oldest go first). */
export const MAX_REMEMBERED = 300;
/** A remembered id: a run id's characters, bounded (a planted value of any other shape is dropped). */
export const CHOICE_KEY = /^[\w:.-]{1,80}$/;

const listeners = new Set<() => void>();
const parsed = new Map<string, { raw: string | null; value: Choices }>();
/** A value written while storage refused it: kept for this session only. */
const session = new Map<string, string>();

function readRaw(key: string): string | null {
  try {
    return globalThis.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function notify(): void {
  listeners.forEach((l) => {
    l();
  });
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The remembered choices under `key`; anything unreadable (blocked storage, a planted value) is none. */
export function readChoices(key: string): Choices {
  const raw = readRaw(key);
  const cached = parsed.get(key);
  if (cached !== undefined && cached.raw === raw) return cached.value;
  let value: Choices = NO_CHOICES;
  try {
    const data: unknown = raw === null ? null : JSON.parse(raw);
    if (typeof data === "object" && data !== null && !Array.isArray(data)) {
      const out: Record<string, boolean> = {};
      for (const [id, open] of Object.entries(data as Record<string, unknown>))
        if (CHOICE_KEY.test(id) && typeof open === "boolean") out[id] = open;
      value = out;
    }
  } catch {
    value = NO_CHOICES;
  }
  parsed.set(key, { raw, value });
  return value;
}

/** Remembers one choice under `key` (re-added last: the newest `max` choices are the ones kept). */
export function rememberChoice(key: string, id: string, open: boolean, max = MAX_REMEMBERED): void {
  const next = [...Object.entries(readChoices(key)).filter(([k]) => k !== id), [id, open] as const].slice(
    -max,
  );
  const raw = JSON.stringify(Object.fromEntries(next));
  try {
    globalThis.localStorage.setItem(key, raw);
  } catch {
    // blocked storage: remembered for this session only (below)
  }
  parsed.set(key, { raw: readRaw(key), value: Object.fromEntries(next) });
  notify();
}

/** The choices under `key`, re-read when any remembered choice changes. */
export function useChoices(key: string): Choices {
  return useSyncExternalStore(
    subscribe,
    () => readChoices(key),
    () => NO_CHOICES,
  );
}

/** One remembered open/closed state: the viewer's choice for `id` under `key`, else `fallback`. */
export function useRemembered(
  key: string,
  id: string,
  fallback: boolean,
): [boolean, (open: boolean) => void] {
  const choices = useChoices(key);
  const set = useCallback(
    (open: boolean) => {
      rememberChoice(key, id, open);
    },
    [key, id],
  );
  return [choices[id] ?? fallback, set];
}

/* --- one remembered word (the Settings tab) ------------------------------------------------------------------------- */

/** The remembered word under `key` when it is one of `allowed`; else null. */
export function readValue<T extends string>(key: string, allowed: readonly T[]): T | null {
  const raw = session.get(key) ?? readRaw(key);
  if (raw === null) return null;
  try {
    const data: unknown = JSON.parse(raw);
    return typeof data === "string" && (allowed as readonly string[]).includes(data) ? (data as T) : null;
  } catch {
    return null;
  }
}

/** Remembers one word under `key` (the one reader, Settings, keeps its own state: nothing to notify). */
export function rememberValue(key: string, value: string): void {
  const raw = JSON.stringify(value);
  try {
    globalThis.localStorage.setItem(key, raw);
    session.delete(key);
  } catch {
    session.set(key, raw); // blocked storage: remembered for this session only
  }
}
