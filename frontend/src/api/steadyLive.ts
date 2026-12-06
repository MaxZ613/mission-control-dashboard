import type { QueryClient } from "@tanstack/react-query";
import type { Warmup } from "@/api/agents";
import type { Source } from "@/api/useSource";

/*
 * 5.2 WU (docs/briefs/s5-2-wu-report.md), moved into the data hook by 5.2 RW: the agents board holds steady while the
 * server warms up, for EVERY reader (the Agents page, the grid layout's Agents widget, the sidebar badge).
 *
 * The cause (WU's probe): after a sidecar restart (5.2 CR's one-time restart on new code, or any restart) the new
 * backend reads the store from the start; past the server's 30 s cap it answers "late" with the half-read board, and a
 * reader drew every one of those answers as it came: old runs shown as working one after another, an empty board
 * between two, pills that changed when the read reached their end. The rule:
 *
 * - A full answer (`partial: false`) is drawn as it is and remembered.
 * - While the answers are a warm-up's half-read board (`warmup: "late"`), the last full board stays drawn, as it was
 *   (its rows, order and pills: nothing from the half-read answer is mixed in), marked `partial: true`, so its header
 *   says "still loading" the way a ready server's partial answer does (one wording). A row present in it stays until a
 *   full board drops it.
 * - A ready server's answer that is partial only because one refresh stopped at its time cap (busy bursts) is drawn as
 *   served: its rows are read in order from a caught-up state, so they never jump (WU self-review R1).
 * - First load, no full board yet, half-read answers: Loading (the same quiet "Loading agents…" as a warm-up's loading
 *   answer), never a half-read row. A rebuilt app reloads the page, so after a restart this is the usual case.
 * - Bounded, so a server that never catches up never freezes a reader: past HOLD_MAX_MS of half-read answers (the
 *   server's own catch-up limit) the held board or the Loading line gives way; the answers are then drawn as served,
 *   with the server's own "still catching up" note (and no header mark, so the card never says it twice).
 * - The hold is per privacy level: a level change never shows the previous level's board.
 *
 * One hold per query client and key (`holdSteady`), so a reader that mounts in the middle of a warm-up (the page opened
 * from the grid) draws the same held board as the ones already mounted. The times are the client's arrival times of
 * the answers (`receivedAt`), so the hold only moves when an answer comes.
 */

/** The longest a last full board is held over partial answers: the server's CATCH_UP_MAX_S (core/agents/api.py). */
export const HOLD_MAX_MS = 300_000;
/** The longest a first load shows Loading over half-read answers: the same bound (WU self-review R2: a shorter one
 * brought the half-read boards back in the user's own case, a rebuilt app opening during the warm-up). */
export const FIRST_HOLD_MS = HOLD_MAX_MS;
/** The header's mark while the drawn board is partial (held for a warm-up, or a ready server's busy refresh). */
export const STILL_LOADING_TEXT = "still loading";

/** What the hold reads of an answer (the agents envelope). */
export interface Envelope {
  partial: boolean;
  warmup: Warmup;
}

export interface SteadyState<T> {
  /** The last full answer (at `privacy`), or null. */
  full: Source<T> | null;
  privacy: string;
  /** The arrival time of the first half-read answer since the last full one (null: none since). */
  since: number | null;
}

export interface SteadyView<T> {
  /** What a reader draws: the answer itself, the held full board (marked partial), or Loading. */
  source: Source<T>;
  /** True while the drawn board stands in for half-read answers. */
  holding: boolean;
}

export const EMPTY_STEADY: SteadyState<never> = { full: null, privacy: "", since: null };

const FIRST_LOADING: Source<never> = {
  status: "loading",
  data: null,
  stale: false,
  error: null,
  fetchedAt: null,
  receivedAt: null,
  version: null,
  warmup: "loading",
};

/** The held board's data, marked partial: one copy per full answer, so every reader gets the very same object. */
const marked = new WeakMap<object, object>();
function markPartial<T extends Envelope>(data: T): T {
  if (data.partial) return data;
  let copy = marked.get(data) as T | undefined;
  if (copy === undefined) {
    copy = { ...data, partial: true };
    marked.set(data, copy);
  }
  return copy;
}

/** The held view of one full answer (stable per full answer, staleness and reason). */
const views = new WeakMap<object, Map<string, Source<unknown>>>();
function heldView<T extends Envelope>(full: Source<T>, stale: boolean, error: string | null): Source<T> {
  const data = full.data;
  if (data === null) return full;
  const key = `${String(stale)}|${error ?? ""}|${String(full.receivedAt)}`;
  let byKey = views.get(data);
  if (byKey === undefined) {
    byKey = new Map();
    views.set(data, byKey);
  }
  let view = byKey.get(key) as Source<T> | undefined;
  if (view === undefined) {
    view = { ...full, data: markPartial(data), stale, error };
    byKey.set(key, view);
  }
  return view;
}

/**
 * One step of the rule: given the state so far, the source as useSource serves it and the privacy level asked for,
 * the next state and what to draw. Pure and idempotent: the same inputs again return the same state object.
 */
export function steadyLive<T extends Envelope>(
  prev: SteadyState<T>,
  source: Source<T>,
  privacy: string,
): { state: SteadyState<T>; view: SteadyView<T> } {
  const before: SteadyState<T> = prev.privacy === privacy ? prev : { ...EMPTY_STEADY, privacy };
  const data = source.status === "ok" ? source.data : null;
  if (data === null) return { state: before, view: { source, holding: false } };
  if (!data.partial) {
    const state: SteadyState<T> =
      before.full?.data === data &&
      before.full.stale === source.stale &&
      before.full.error === source.error &&
      before.since === null
        ? before
        : { full: source, privacy, since: null };
    return { state, view: { source, holding: false } };
  }
  if (data.warmup !== "late") {
    // a ready server's partial answer: drawn as served (the last full board stays remembered for a later warm-up)
    const state = before.since === null ? before : { ...before, since: null };
    return { state, view: { source, holding: false } };
  }
  // (an answer with no arrival time never moves the hold: in practice useSource always sets it)
  const arrived = source.receivedAt;
  const state = before.since === null && arrived !== null ? { ...before, since: arrived } : before;
  const held = arrived === null || state.since === null ? 0 : arrived - state.since;
  const full = state.full;
  if (full !== null && held < HOLD_MAX_MS) {
    // the last full board, as it was; stale if it already was, or if the newest attempt failed (with its reason)
    const stale = full.stale || source.stale;
    return {
      state,
      view: { source: heldView(full, stale, source.stale ? source.error : full.error), holding: true },
    };
  }
  if (full === null && held < FIRST_HOLD_MS) return { state, view: { source: FIRST_LOADING, holding: true } };
  return { state, view: { source, holding: false } };
}

/** The one hold per query client and key (a new client, as in each test, starts with none). */
const stores = new WeakMap<QueryClient, Map<string, SteadyState<unknown>>>();

/**
 * The steady view of `key`'s answer, shared by every reader on `client`. Idempotent (the same answer read by two
 * readers moves the hold once), so it is safe to call while rendering.
 */
export function holdSteady<T extends Envelope>(
  client: QueryClient,
  key: string,
  source: Source<T>,
  privacy: string,
): SteadyView<T> {
  let byKey = stores.get(client);
  if (byKey === undefined) {
    byKey = new Map();
    stores.set(client, byKey);
  }
  const prev = (byKey.get(key) ?? EMPTY_STEADY) as SteadyState<T>;
  const out = steadyLive(prev, source, privacy);
  if (out.state !== prev) byKey.set(key, out.state);
  return out.view;
}
