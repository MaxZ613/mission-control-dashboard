import { invoke, isTauri } from "@tauri-apps/api/core";
import {
  isPermissionGranted,
  onAction,
  requestPermission,
  sendNotification,
} from "@tauri-apps/plugin-notification";

/*
 * A4: the one place the app talks to the OS notification plugin (tauri-plugin-notification). Everything above this file
 * deals with a `Notifier`, so the tests replace it at this boundary and never show a real OS toast.
 *
 * In the Tauri app: the plugin. A click on a toast while it is on screen is reported twice: to the Rust handler in
 * `src-tauri/src/lib.rs`, which brings the window up (the single-instance path), and to `onClick` here, which opens the
 * Agents page. In a browser (the demo server, Playwright) there is no OS toast at all: toasts are recorded on
 * `globalThis.__mcToasts`, where the e2e reads them and can "click" one.
 */

export type Permission = "granted" | "denied" | "default";

export interface Toast {
  /** The plugin's notification id (an i32): the click reports it back. */
  id: number;
  title: string;
  body: string;
}

export interface Notifier {
  permission(): Promise<Permission>;
  /** Asks the user (only ever after they turned notifications on). */
  request(): Promise<Permission>;
  show(toast: Toast): void;
  /**
   * A click on a toast itself (the plugin's action id `tap`, as in `src-tauri/src/lib.rs`; any other action id, a stage 4a
   * button, is not a click). `id` is the clicked toast's id, or null when the platform did not say which. Resolves to an
   * unlisten function.
   */
  onClick(callback: (id: number | null) => void): Promise<() => void>;
  /**
   * HC-app: whose name Windows gives this copy's toasts. `build-folder`: a copy run from `src-tauri\target\debug` or
   * `\release` sends them as Windows PowerShell's (the plugin sets the app's own id only for an installed copy), so a
   * click on one never reaches the app. `app` everywhere else, and when it can't be told.
   */
  identity(): Promise<ToastIdentity>;
}

export type ToastIdentity = "app" | "build-folder";

function asPermission(value: unknown): Permission {
  return value === "granted" || value === "denied" ? value : "default";
}

/** The click on the toast itself (the plugin reports `tap`; a button would report its own id). */
export const TOAST_CLICK = "tap";

function actionOf(payload: unknown): unknown {
  return typeof payload === "object" && payload !== null
    ? (payload as { actionId?: unknown }).actionId
    : undefined;
}

function idOf(payload: unknown): number | null {
  if (typeof payload !== "object" || payload === null) return null;
  const notification = (payload as { notification?: unknown }).notification;
  if (typeof notification !== "object" || notification === null) return null;
  const id = (notification as { id?: unknown }).id;
  return typeof id === "number" && Number.isInteger(id) ? id : null;
}

export const tauriNotifier: Notifier = {
  async permission() {
    try {
      if (await isPermissionGranted()) return "granted";
      // the plugin's script keeps the answer on window.Notification.permission ("denied" once the user refused)
      return asPermission(
        (globalThis as { Notification?: { permission?: unknown } }).Notification?.permission,
      );
    } catch {
      return "denied";
    }
  },
  async request() {
    try {
      return asPermission(await requestPermission());
    } catch {
      return "denied";
    }
  },
  show(toast) {
    try {
      sendNotification({ id: toast.id, title: toast.title, body: toast.body });
    } catch {
      /* the plugin is not there or refused: the badge and the in-app list still show the alert */
    }
  },
  async onClick(callback) {
    try {
      const listener = await onAction((payload: unknown) => {
        if (actionOf(payload) === TOAST_CLICK) callback(idOf(payload));
      });
      return () => {
        void listener.unregister();
      };
    } catch {
      return () => undefined;
    }
  },
  async identity() {
    try {
      return (await invoke<unknown>("toast_identity")) === "build-folder" ? "build-folder" : "app";
    } catch {
      return "app";
    }
  },
};

/** What the browser stand-in records (the e2e reads `globalThis.__mcToasts`). */
export interface ToastLog {
  shown: Toast[];
  /** "Clicks" a recorded toast: what the plugin reports when the user clicks one (`actionId` defaults to `tap`). */
  click: (id: number | null, actionId?: string) => void;
  /** The permission the stand-in reports ("granted" unless a test set another before the app loaded). */
  permission: Permission;
  /** HC-app: the identity the stand-in reports (`app` unless a test set `build-folder`). */
  identity?: ToastIdentity;
}

declare global {
  var __mcToasts: ToastLog | undefined;
}

/** The browser stand-in: never an OS notification (no `window.Notification`), only a record. */
export function recordingNotifier(log: ToastLog = (globalThis.__mcToasts ??= newLog())): Notifier {
  const listeners = new Set<(id: number | null) => void>();
  log.click = (id, actionId = TOAST_CLICK) => {
    if (actionId !== TOAST_CLICK) return; // a toast button (stage 4a) is not a click on the toast
    for (const listener of listeners) listener(id);
  };
  return {
    permission: () => Promise.resolve(log.permission),
    request: () => Promise.resolve(log.permission === "default" ? "granted" : log.permission),
    show(toast) {
      log.shown.push(toast);
    },
    onClick(callback) {
      listeners.add(callback);
      return Promise.resolve(() => {
        listeners.delete(callback);
      });
    },
    identity: () => Promise.resolve(log.identity ?? "app"),
  };
}

function newLog(): ToastLog {
  return { shown: [], click: () => undefined, permission: "granted" };
}

let current: Notifier | undefined;

/** The app's notifier: the plugin in Tauri, the recorder elsewhere. */
export function getNotifier(): Notifier {
  current ??= isTauri() ? tauriNotifier : recordingNotifier();
  return current;
}

/** Tests: replace the notifier (undefined: back to the default choice). */
export function setNotifier(notifier: Notifier | undefined): void {
  current = notifier;
}
