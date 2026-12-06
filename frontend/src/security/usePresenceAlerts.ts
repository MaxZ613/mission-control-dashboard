import { useEffect, useRef } from "react";
import { fetchPresence, type PresenceAlert } from "@/api/agents";
import { getNotifier, type Notifier } from "@/alerts/notifier";
import { TOAST_IDS } from "@/alerts/toastIds";
import { useSettings } from "@/settings";
import { settingsPath } from "@/shell/settingsLink";
import { ALERT_TEXT } from "./SecuritySettings";

/*
 * B1: the collector's Hello key alerts (every enrolment, a change outside the dashboard, a removal) as OS toasts while
 * the app runs, so a key the user didn't enrol is noticed even with Settings closed. Mounted once, by the shell. Polls the
 * collector's presence state (signed) every POLL_MS; an alert id already toasted is remembered in this browser profile,
 * so a restart never repeats one. Shown only with agent notifications on and the permission granted (never asked here).
 */

export const POLL_MS = 60_000;
// a fixed id of its own (alerts/toastIds.ts). b9b F1: it once shared the launch requests' id, so a click on either
// opened Agents; a click on this one opens Settings → Launch.
export const PRESENCE_TOAST_ID = TOAST_IDS.presence;
export const SEEN_KEY = "mc.presence-alerts.v1";
export const TOAST_BODY = `Mission Control · ${settingsPath("launch")}`; // s4-ui: Security's tab
const MAX_SEEN = 100;

function readSeen(): string[] {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(SEEN_KEY) ?? "[]");
    return Array.isArray(raw)
      ? raw.filter((id): id is string => typeof id === "string").slice(-MAX_SEEN)
      : [];
  } catch {
    return [];
  }
}

function writeSeen(ids: string[]): void {
  try {
    localStorage.setItem(SEEN_KEY, JSON.stringify(ids.slice(-MAX_SEEN)));
  } catch {
    // a blocked storage costs only a repeated toast after a restart
  }
}

/** The toast for the alerts not shown yet: one names its kind; several are counted. */
export function presenceToastTitle(fresh: readonly PresenceAlert[]): string | null {
  const [only] = fresh;
  if (only === undefined) return null;
  return fresh.length === 1 ? ALERT_TEXT[only.kind] : `${String(fresh.length)} Hello key alerts`;
}

export function usePresenceAlerts({
  notifier: given,
  fetch = fetchPresence,
  pollMs = POLL_MS,
}: { notifier?: Notifier; fetch?: () => Promise<{ alerts: PresenceAlert[] }>; pollMs?: number } = {}): void {
  const notifier = given ?? getNotifier();
  const enabled = useSettings((s) => s.notifications.enabled);
  const fetchRef = useRef(fetch);
  useEffect(() => {
    fetchRef.current = fetch;
  });
  useEffect(() => {
    if (!enabled) return undefined;
    let live = true;
    const check = async () => {
      try {
        const [{ alerts }, permission] = await Promise.all([fetchRef.current(), notifier.permission()]);
        if (!live || permission !== "granted") return;
        const seen = readSeen();
        const fresh = alerts.filter((alert) => !seen.includes(alert.alert_id));
        const title = presenceToastTitle(fresh);
        if (title === null) return;
        writeSeen([...seen, ...fresh.map((alert) => alert.alert_id)]);
        notifier.show({ id: PRESENCE_TOAST_ID, title, body: TOAST_BODY });
      } catch {
        // the collector down, no signer yet: the next poll tries again
      }
    };
    void check();
    const timer = setInterval(() => {
      void check();
    }, pollMs);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [enabled, notifier, pollMs]);
}
