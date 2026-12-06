import { useEffect, useMemo, useRef, useState } from "react";
import type { Alert } from "@/api/agents";
import { useSource } from "@/api/useSource";
import { useSettings } from "@/settings";
import { useAlertHighlight } from "./highlight";
import { PRESENCE_TOAST_ID } from "@/security/usePresenceAlerts";
import type { SettingsTab } from "@/shell/settingsLink";
import { getNotifier, type Notifier } from "./notifier";
import { readPermission, usePermission } from "./permission";
import { REPLY_TOAST_ID } from "./replyNotice";
import { useRequestToasts } from "./requestToasts";
import {
  focusActive,
  FocusLedger,
  focusPrefs,
  heldLevels,
  holdRises,
  snoozeMemory,
  summaryText,
  useQuietRefetch,
  wakeRises,
  type SnoozeMemory,
} from "./quiet";
import { AlertScheduler, type PlannedToast } from "./scheduler";
import { risesOf, useChime } from "./sound";
import { alertText, groupText, TOAST_BODY } from "./text";
import { FIRST_ALERT_TOAST_ID, TOAST_IDS } from "./toastIds";

/*
 * A4: agent alerts as OS toasts, while the app runs (minimized, hidden, or on another page). Mounted once, by the shell.
 *
 * The alerts come with the attention answer the sidebar badge already reads (signed, polled, refetched on every agents
 * notice), so a toast follows a status change within seconds and needs no extra request. A toast is not shown while the
 * window has focus AND the Agents page is open (the badge and the list say it already), and reaching that state
 * acknowledges every current alert (the items stay on the list and on the badge). A click on a toast opens the Agents
 * page with its run(s) highlighted; the Rust side has already brought the window up.
 */

export interface AlertToastsOptions {
  /** The Agents page is the one open now. */
  agentsVisible: boolean;
  /** Opens the Agents page (the same path as the sidebar entry). */
  openAgents: () => void;
  /** b9b F1: opens a Settings tab (a click on a Hello key toast opens Launch & approvals, where the key is). */
  openSettings?: (tab: SettingsTab) => void;
  notifier?: Notifier;
  scheduler?: AlertScheduler;
  /** 5.2 FO: what focus held, per focus period (tests pass their own, on their own storage). */
  ledger?: FocusLedger;
  now?: () => number;
}

/** The window is in front: the document is visible and has the focus (a minimized or hidden window is neither). */
export function useWindowFocused(): boolean {
  const read = () => document.visibilityState === "visible" && document.hasFocus();
  const [focused, setFocused] = useState(read);
  useEffect(() => {
    const update = () => {
      setFocused(read());
    };
    window.addEventListener("focus", update);
    window.addEventListener("blur", update);
    document.addEventListener("visibilitychange", update);
    return () => {
      window.removeEventListener("focus", update);
      window.removeEventListener("blur", update);
      document.removeEventListener("visibilitychange", update);
    };
  }, []);
  return focused;
}

const MAX_TOAST_ID = 2_000_000_000; // the plugin's ids are i32
const FIRST_TOAST_ID = FIRST_ALERT_TOAST_ID; // below it, the fixed ids (toastIds.ts)
/** 5.2 FO: the focus summary's fixed id: a click opens the Agents page. 5.2 SF1: it shared the Hello key toast's id,
 * so a click on it opened Settings. */
export const FOCUS_SUMMARY_TOAST_ID = TOAST_IDS.focusSummary;

export function useAlertToasts({
  agentsVisible,
  openAgents,
  openSettings,
  notifier: given,
  scheduler: givenScheduler,
  ledger: givenLedger,
  now = Date.now,
}: AlertToastsOptions): void {
  const source = useSource("agents-attention", { raw: true });
  const settingsPrefs = useSettings((s) => s.notifications);
  // 5.2 FO: while focus is on, what it holds is a kind that is off for the toasts (handled, never shown later)
  const focus = source.data?.hold ?? null;
  const holdAll = source.data?.hold_all ?? false;
  const held = heldLevels(focusActive(focus, now()), holdAll);
  const prefs = useMemo(
    () => focusPrefs(settingsPrefs, { needs: held.needs, turn: held.turn }),
    [settingsPrefs, held.needs, held.turn],
  );
  const [ledger] = useState(() => givenLedger ?? new FocusLedger());
  // 5.2 SN/FO: the attention answer is read again just after a wake or a focus end
  useQuietRefetch({ focus, holdAll, snoozed: source.data?.snoozed ?? [] }, now);
  const focused = useWindowFocused();
  const looking = focused && agentsVisible;
  const notifier = given ?? getNotifier();
  const [plan] = useState(() => givenScheduler ?? new AlertScheduler());
  // toast id -> the runs it was about (for the click); ids start at a random point so a reload never reuses a recent one
  const [toastRuns] = useState(() => new Map<number, readonly string[]>());
  const [firstId] = useState(() => FIRST_TOAST_ID + Math.floor(Math.random() * 1_000_000));
  const nextId = useRef(firstId);
  // The permission is only read here, never requested: asking is the Settings switch's job (Build 3). Until it is known,
  // alerts wait (else the start-up summary would be marked as handled without being shown).
  const permission = usePermission((s) => s.state);
  const granted = !settingsPrefs.enabled ? false : permission === null ? null : permission === "granted";
  // 5.2 SA: the chime, fed by the same rises as the toasts (the alerts below, the launch requests here)
  const chime = useChime({ looking, now });
  const heldRef = useRef(held);
  const lookingRef = useRef(looking);
  useEffect(() => {
    heldRef.current = held;
    lookingRef.current = looking;
  });
  useRequestToasts({
    looking: looking || held.needs, // 5.2 FO: "hold everything" holds the request toast as if the page were in front
    granted,
    notifier,
    now,
    // a launch request is "needs you": listened for only while that chime is on (5.2 FO: or while focus counts it)
    ...(settingsPrefs.sound.needs || held.needs
      ? {
          onRise: (count: number) => {
            const step = holdRises({ needs: count, turn: 0 }, heldRef.current);
            if (!lookingRef.current) ledger.add(step.held); // as the alerts: not counted while the user looks
            if (step.play.needs > 0 && useSettings.getState().notifications.sound.needs) chime(step.play);
          },
        }
      : {}),
  }); // B8c: an agent asked for a launch (fixed text, throttled)
  useEffect(() => {
    if (settingsPrefs.enabled) void readPermission(notifier);
  }, [notifier, settingsPrefs.enabled]);
  const openRef = useRef(openAgents);
  const settingsRef = useRef(openSettings);
  const nowRef = useRef(now);
  const agentsRef = useRef(agentsVisible);
  useEffect(() => {
    openRef.current = openAgents;
    settingsRef.current = openSettings;
    nowRef.current = now;
    agentsRef.current = agentsVisible;
  });
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let unlisten: (() => void) | undefined;
    let live = true;
    void notifier
      .onClick((id) => {
        // 5.2 RW: a reply notification only brings the window up (the Rust side); the card is the shell's, on every page,
        // and the window gaining focus is what focuses its button (replyNotice.ts): no page change
        if (id === REPLY_TOAST_ID) return;
        if (id === PRESENCE_TOAST_ID && settingsRef.current !== undefined) {
          settingsRef.current("launch"); // b9b F1: a Hello key alert is about Settings → Launch & approvals
          return;
        }
        const runs = id === null ? undefined : toastRuns.get(id);
        openRef.current();
        if (runs !== undefined && runs.length > 0) useAlertHighlight.getState().show(runs, nowRef.current());
      })
      .then((stop) => {
        if (live) unlisten = stop;
        else stop();
      });
    return () => {
      live = false;
      unlisten?.();
    };
  }, [notifier, toastRuns]);

  // wi-m: only from an answer the server has read to its store's head ("ready"). A loading answer is no data here (the
  // source is loading); a late one (rows served after the server's time cap) carries no alerts anyway, and is skipped
  // too, so the first ready answer is the one the start-up summary is made from.
  const alerts: readonly Alert[] | null = source.data?.warmup === "ready" ? source.data.alerts : null;

  // Opening the Agents page (in front) acknowledges the toasts: nothing that waits is shown later.
  useEffect(() => {
    if (looking && alerts !== null) plan.acknowledge(alerts, nowRef.current());
  }, [looking, alerts, plan]);

  useEffect(() => {
    if (alerts === null || granted === null) return undefined;
    const show = (toasts: PlannedToast[]) => {
      if (!granted) return;
      // the privacy level in force NOW, not the one the alerts were fetched at
      const privacy = useSettings.getState().privacy;
      for (const toast of toasts) {
        const id = nextId.current;
        nextId.current = id >= MAX_TOAST_ID ? FIRST_TOAST_ID : id + 1;
        const [first] = toast.alerts;
        const title =
          toast.type === "single" && first !== undefined
            ? alertText(first.kind, first.project, privacy)
            : groupText(toast.alerts.map((a) => a.kind));
        toastRuns.set(
          id,
          toast.alerts.map((a) => a.run_id),
        );
        if (toastRuns.size > 200) {
          const oldest = toastRuns.keys().next().value;
          if (oldest !== undefined) toastRuns.delete(oldest);
        }
        notifier.show({ id, title, body: TOAST_BODY });
      }
    };
    show(plan.update(alerts, nowRef.current(), prefs, looking || !granted));
    const due = plan.dueAt();
    if (due === null) return undefined;
    const timer = setTimeout(
      () => {
        // the user may have come to the Agents page since this effect ran (the focus event's render not yet committed):
        // read the window now, and acknowledge instead of showing
        const lookingNow = agentsRef.current && document.visibilityState === "visible" && document.hasFocus();
        if (lookingNow) plan.acknowledge(alerts, nowRef.current());
        else show(plan.flush(nowRef.current(), prefs));
        setTick((t) => t + 1);
      },
      Math.max(0, due - nowRef.current()),
    );
    return () => {
      clearTimeout(timer);
    };
  }, [alerts, prefs, looking, granted, notifier, tick, plan, toastRuns]);

  // 5.2 SA: after the two effects above (declared after them, so run after them), what they saw rise is chimed once.
  // A decision (a loop's promotion card) has no alert: it rises when the answer's count of them grows.
  const ready = source.data?.warmup === "ready" ? source.data : null;
  const decisions = ready === null ? null : decisionsOf(ready);
  const lastDecisions = useRef<number | null>(null);
  // 5.2 SN: the snoozed rows of the last ready answer (null before the first: nothing wakes then)
  const lastSnoozed = useRef<SnoozeMemory | null>(null);
  useEffect(() => {
    if (decisions === null || ready === null) return;
    const before = lastDecisions.current;
    lastDecisions.current = decisions;
    const rises = risesOf(plan.takeRises().map((a) => a.kind));
    if (before !== null && decisions > before) rises.needs += decisions - before;
    // 5.2 SN: a snoozed row whose time came up and that still needs the user chimes once, at its level
    const woke = wakeRises(lastSnoozed.current, ready);
    lastSnoozed.current = snoozeMemory(ready.snoozed);
    rises.needs += woke.needs;
    rises.turn += woke.turn;
    // 5.2 FO: what focus holds is not played, and is counted for the summary (not while the user looks at the page)
    const step = holdRises(rises, heldRef.current);
    if (!looking) ledger.add(step.held);
    if (step.play.needs > 0 || step.play.turn > 0) chime(step.play);
  }, [alerts, decisions, looking, granted, plan, chime, ready, ledger]);

  // 5.2 FO: when focus ends (or the app starts after it ended), one quiet summary toast of what it held: no chime
  const focusSince = source.data === null ? undefined : held.turn && focus !== null ? focus.since : null;
  useEffect(() => {
    // no answer yet (nothing is known about focus), or the permission not known yet (the summary waits for it)
    if (focusSince === undefined || granted === null) return;
    const ended = ledger.step(focusSince);
    if (ended === null || !granted) return;
    notifier.show({ id: FOCUS_SUMMARY_TOAST_ID, title: summaryText(ended), body: TOAST_BODY });
  }, [focusSince, ledger, granted, notifier]);
}

/** The loops' promotion cards waiting (C5b): in the needs-you count, never an item (count = items + stuck + cards). */
function decisionsOf(answer: {
  count: number;
  items: readonly unknown[];
  stuck: readonly unknown[];
}): number {
  return Math.max(0, answer.count - answer.items.length - answer.stuck.length);
}
