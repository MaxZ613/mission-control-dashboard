import type { Alert, AlertKind } from "@/api/agents";

/*
 * A4: which alerts become a toast, and when. Pure apart from its storage: the clock is passed in, and nothing here shows
 * anything (the hook does, with the words from text.ts and the privacy level at that moment).
 *
 * The backend (core/agents/alerts.py) decides which alerts exist: each run's latest ENTRY into a waiting or failed state,
 * with an id that is the same after any restart, rebuild or trimming of the run's old history. This file decides the
 * toasts:
 *   - an id is toasted at most once, ever: the ids already handled are kept in localStorage (`mc.alerts.v1`, bounded),
 *     so a webview reload, an app restart or a backend restart shows nothing twice;
 *   - the first answer after the app starts gives at most ONE summary toast ("3 agents need you"), never one per run;
 *   - after that, a new alert is shown at once, and any more within GROUP_WINDOW_MS of the last toast wait and become one
 *     toast at the window's end ("3 agents need you"): a burst gives at most two toasts per window;
 *   - the per-run cool-down: an alert raised (source time, `raised_at`) less than RUN_COOLDOWN_MS after the run's last
 *     alert that passed it is no toast ("waiting, answered, waiting again" within 2 minutes is one toast). Only an alert
 *     that passes it moves the run's anchor, and the anchors are stored with the handled ids, so the cool-down survives a
 *     restart; a failure always passes it (a run that fails right after asking for approval is worth telling);
 *   - alerts that are off in Settings, or that arrive while the user is looking at the Agents page, are marked as
 *     handled and never shown later.
 *
 * 5.2 SA: the same detection tells the chime (sound.ts) what rose. Every id that joins the handled set after this
 * scheduler's first look (an update or an acknowledge) is a rise, whatever the toast switches, the permission or the page
 * say; the ids of that first look are the baseline (what was open when the app started), and ids handled in an earlier
 * session stay handled, so a reload or a restart rises nothing twice. `takeRises` hands them over once.
 */

export const GROUP_WINDOW_MS = 10_000;
export const RUN_COOLDOWN_MS = 120_000;
export const SEEN_KEY = "mc.alerts.v1";
export const MAX_SEEN = 1000; // twice the backend's MAX_ALERTS: more open alerts than this would evict live ids
export const SEEN_TTL_MS = 30 * 24 * 3600 * 1000;

export interface AlertPrefs {
  enabled: boolean;
  approval: boolean;
  input: boolean;
  failed: boolean;
  finished: boolean; // B4
  stuck: boolean; // B4
  cost: boolean; // B7
}

/** One toast to show: a single alert, a group of new ones, or the summary at start. */
export interface PlannedToast {
  type: "single" | "group" | "summary";
  alerts: Alert[];
}

type StorageLike = Pick<Storage, "getItem" | "setItem">;

function defaultStorage(): StorageLike | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

interface Saved {
  v: 1;
  seen: [string, number][];
  runs: [string, number][];
}

function isPairList(value: unknown): value is [string, number][] {
  return (
    Array.isArray(value) &&
    value.every(
      (entry) =>
        Array.isArray(entry) &&
        entry.length === 2 &&
        typeof entry[0] === "string" &&
        entry[0].length <= 40 &&
        typeof entry[1] === "number" &&
        Number.isFinite(entry[1]),
    )
  );
}

export class AlertScheduler {
  private readonly seen = new Map<string, number>();
  /** run_id -> the source time (ms) of its last alert that passed the cool-down. */
  private readonly runs = new Map<string, number>();
  private started = false;
  private lastToastAt = Number.NEGATIVE_INFINITY;
  private pending: Alert[] = [];
  /** 5.2 SA: whether the first look (the baseline) is done, and the rises since the last `takeRises`. */
  private baselined = false;
  private risen: Alert[] = [];

  /** `windowMs`: the grouping window (tests shorten it; the app uses GROUP_WINDOW_MS). */
  constructor(
    private readonly storage: StorageLike | undefined = defaultStorage(),
    private readonly windowMs: number = GROUP_WINDOW_MS,
  ) {
    this.load();
  }

  /** Feed the current open alerts (the attention answer's `alerts`). Returns the toasts to show now. */
  update(alerts: readonly Alert[], now: number, prefs: AlertPrefs, suppress: boolean): PlannedToast[] {
    const open = new Set(alerts.map((a) => a.alert_id));
    // answered before its toast, or its kind turned off meanwhile: nothing to say
    this.pending = this.pending.filter((a) => open.has(a.alert_id) && allowed(a.kind, prefs));
    const fresh: Alert[] = [];
    let changed = false;
    for (const alert of alerts) {
      if (this.seen.has(alert.alert_id)) continue;
      this.seen.set(alert.alert_id, now);
      this.rose(alert);
      changed = true;
      // a kind that is off is handled without a toast and never anchors the cool-down (else it would silence a kind
      // that is on); a suppressed alert does anchor it (the user saw it on the page)
      if (!allowed(alert.kind, prefs)) continue;
      if (!this.passesCooldown(alert)) continue;
      if (suppress) continue;
      fresh.push(alert);
    }
    const first = !this.started;
    this.started = true;
    this.baselined = true;
    let out: PlannedToast[] = [];
    if (first) {
      if (fresh.length > 0) out = [this.toast("summary", fresh, now)];
    } else if (fresh.length > 0) {
      if (this.pending.length === 0 && now - this.lastToastAt >= this.windowMs) {
        out = [this.toast(fresh.length === 1 ? "single" : "group", fresh, now)];
      } else {
        this.pending.push(...fresh);
      }
    }
    if (changed) this.save(now);
    return out;
  }

  /** When the waiting toasts are due (null: none wait). */
  dueAt(): number | null {
    return this.pending.length === 0 ? null : this.lastToastAt + this.windowMs;
  }

  /** The waiting toasts as one, once their window is over (else nothing). Kinds turned off meanwhile are dropped. */
  flush(now: number, prefs: AlertPrefs): PlannedToast[] {
    if (this.pending.length === 0 || now < this.lastToastAt + this.windowMs) return [];
    const alerts = this.pending.filter((a) => allowed(a.kind, prefs));
    this.pending = [];
    if (alerts.length === 0) return [];
    const toast = this.toast(alerts.length === 1 ? "single" : "group", alerts, now);
    this.save(now);
    return [toast];
  }

  /** The user opened the Agents page: what waits is dropped and every current alert counts as handled. */
  acknowledge(alerts: readonly Alert[], now: number): void {
    this.pending = [];
    for (const alert of alerts)
      if (!this.seen.has(alert.alert_id)) {
        this.seen.set(alert.alert_id, now);
        this.rose(alert);
        this.passesCooldown(alert); // seen on the page: it anchors the run's cool-down like a toast would
      }
    this.baselined = true;
    this.save(now);
  }

  /** 5.2 SA: the alerts that rose since the last call (each once; none from the first look), oldest first. */
  takeRises(): Alert[] {
    const out = this.risen;
    this.risen = [];
    return out;
  }

  private rose(alert: Alert): void {
    if (this.baselined && this.risen.length < MAX_SEEN) this.risen.push(alert);
  }

  private toast(type: PlannedToast["type"], alerts: Alert[], now: number): PlannedToast {
    this.lastToastAt = now;
    return { type, alerts };
  }

  /** The per-run cool-down, in source time. A passing alert becomes the run's new anchor. */
  private passesCooldown(alert: Alert): boolean {
    const raised = alert.raised_at === null ? Number.NaN : Date.parse(alert.raised_at);
    if (!Number.isFinite(raised)) return true; // no usable time: never silence an alert for it
    const anchor = this.runs.get(alert.run_id);
    if (alert.kind !== "failed" && anchor !== undefined && raised < anchor + RUN_COOLDOWN_MS) return false;
    this.runs.delete(alert.run_id); // re-inserted last: the bound keeps the most recent runs
    this.runs.set(alert.run_id, raised);
    return true;
  }

  private load(): void {
    let saved: unknown;
    try {
      const raw = this.storage?.getItem(SEEN_KEY) ?? null;
      saved = raw === null ? null : JSON.parse(raw);
    } catch {
      saved = null; // unreadable: start empty (at worst one summary toast at start)
    }
    if (typeof saved !== "object" || saved === null) return;
    const { v, seen, runs } = saved as Partial<Saved>;
    if (v !== 1 || !isPairList(seen) || !isPairList(runs)) return;
    for (const [id, at] of seen.slice(-MAX_SEEN)) this.seen.set(id, at);
    for (const [id, at] of runs.slice(-MAX_SEEN)) this.runs.set(id, at);
  }

  private save(now: number): void {
    const keep = (map: Map<string, number>) => {
      const entries = [...map.entries()].filter(([, at]) => now - at < SEEN_TTL_MS).slice(-MAX_SEEN);
      map.clear();
      for (const [id, at] of entries) map.set(id, at);
      return entries;
    };
    const value: Saved = { v: 1, seen: keep(this.seen), runs: keep(this.runs) };
    try {
      this.storage?.setItem(SEEN_KEY, JSON.stringify(value));
    } catch {
      /* full or blocked storage: this session still remembers */
    }
  }
}

export function allowed(kind: AlertKind, prefs: AlertPrefs): boolean {
  return prefs.enabled && prefs[kind];
}
