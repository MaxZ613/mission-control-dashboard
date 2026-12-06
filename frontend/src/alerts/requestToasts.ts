import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { launchesQuery } from "@/agents/jobs/api";
import { useSettings } from "@/settings";
import type { Notifier } from "./notifier";
import { TOAST_BODY } from "./text";
import { TOAST_IDS } from "./toastIds";

/*
 * B8c: a toast when an agent asks for a launch. The text is fixed (never the template, brief or asker), at most one toast
 * per REQUEST_THROTTLE_MS however many requests come, and none while the user is looking at the Agents page (reaching
 * it acknowledges every open request). A request already seen is never toasted again. The launches answer is read on
 * its own interval here (the Agents page reads it faster while it is open: React Query keeps the shorter one).
 */

export const REQUEST_TOAST_ID = TOAST_IDS.launchRequest; // a click opens the Agents page, nothing highlighted
export const REQUEST_TOAST_TITLE = "An agent asked for a launch";
export const REQUEST_THROTTLE_MS = 5 * 60_000;
export const REQUEST_POLL_MS = 30_000;

export interface RequestToastState {
  /** request ids already toasted, acknowledged or seen while toasts were off */
  seen: ReadonlySet<string>;
  /** when the last request toast showed (null: none yet) */
  shownAt: number | null;
}

export const EMPTY_REQUEST_STATE: RequestToastState = { seen: new Set(), shownAt: null };

/** One step: whether to show the toast now, and the next state. A new request held back by the throttle stays unseen,
 * so it is toasted once the 5 minutes are over (if it is still open and nobody looked). */
export function planRequestToast(
  state: RequestToastState,
  open: readonly string[],
  now: number,
  { enabled, looking }: { enabled: boolean; looking: boolean },
): { show: boolean; state: RequestToastState } {
  const fresh = open.filter((id) => !state.seen.has(id));
  const keep = new Set([...state.seen].filter((id) => open.includes(id))); // forget the ones that closed
  if (fresh.length === 0) return { show: false, state: { seen: keep, shownAt: state.shownAt } };
  if (looking || !enabled) return { show: false, state: { seen: new Set(open), shownAt: state.shownAt } };
  if (state.shownAt !== null && now - state.shownAt < REQUEST_THROTTLE_MS)
    return { show: false, state: { seen: keep, shownAt: state.shownAt } };
  return { show: true, state: { seen: new Set(open), shownAt: now } };
}

/** When a held-back toast may show (null: nothing waits). */
export function requestToastDue(state: RequestToastState, open: readonly string[]): number | null {
  if (state.shownAt === null || !open.some((id) => !state.seen.has(id))) return null;
  return state.shownAt + REQUEST_THROTTLE_MS;
}

/**
 * 5.2 SA: how many requests joined the open set since the last answer (`known`: the ids open then; null before the
 * first answer, whose requests are the baseline and rise nothing). Apart from the toast's state: a request held back by
 * the throttle is still unseen there, but it rose only once.
 */
export function requestRises(
  known: ReadonlySet<string> | null,
  open: readonly string[],
): { rises: number; known: ReadonlySet<string> } {
  const next = new Set(open);
  if (known === null) return { rises: 0, known: next };
  return { rises: open.filter((id) => !known.has(id)).length, known: next };
}

export function useRequestToasts({
  looking,
  granted,
  notifier,
  now,
  onRise,
}: {
  looking: boolean;
  /** null: the permission is not known yet (nothing is decided until it is) */
  granted: boolean | null;
  notifier: Notifier;
  now: () => number;
  /** 5.2 SA: called with the number of new open requests (never for the first answer's); while it is given, the
   * launches answer is read even with request toasts off. */
  onRise?: (count: number) => void;
}): void {
  const privacy = useSettings((s) => s.privacy);
  const prefs = useSettings((s) => s.notifications);
  const wanted = prefs.enabled && prefs.request;
  const listening = onRise !== undefined;
  const query = useQuery({
    ...launchesQuery(privacy), // C1b: the shared launches query's one function (its answer carries the job facts)
    refetchInterval: REQUEST_POLL_MS,
    retry: false,
    enabled: wanted || listening,
  });
  const state = useRef<RequestToastState>(EMPTY_REQUEST_STATE);
  const known = useRef<ReadonlySet<string> | null>(null);
  const riseRef = useRef(onRise);
  useEffect(() => {
    riseRef.current = onRise;
  });
  const [tick, setTick] = useState(0);
  const requests = query.data?.requests;
  // 5.2 SA: the rises, whatever the permission and the toast switch say (the chime has its own switches)
  useEffect(() => {
    if (requests === undefined) return;
    if (!listening) {
      known.current = null; // listening again later starts from a new baseline
      return;
    }
    const step = requestRises(
      known.current,
      requests.map((r) => r.request_id),
    );
    known.current = step.known;
    if (step.rises > 0) riseRef.current?.(step.rises);
  }, [requests, listening]);
  useEffect(() => {
    if (requests === undefined || granted === null) return undefined;
    const open = requests.map((r) => r.request_id);
    const step = planRequestToast(state.current, open, now(), { enabled: wanted && granted, looking });
    state.current = step.state;
    if (step.show) notifier.show({ id: REQUEST_TOAST_ID, title: REQUEST_TOAST_TITLE, body: TOAST_BODY });
    const due = requestToastDue(state.current, open);
    if (due === null) return undefined;
    const timer = setTimeout(
      () => {
        setTick((t) => t + 1);
      },
      Math.max(0, due - now()),
    );
    return () => {
      clearTimeout(timer);
    };
  }, [requests, granted, wanted, looking, notifier, now, tick]);
}
