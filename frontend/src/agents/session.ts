import { invoke, isTauri } from "@tauri-apps/api/core";
import { create } from "zustand";

/*
 * B5: jump to a Claude desktop session. The webview never builds or passes a URL: it hands a desktop id that passed the
 * store's own rule to the Rust command `open_desktop_session` (src-tauri/src/session.rs), which checks it again, detects
 * the `claude:` handler, builds the one fixed link and opens it. Everything above this file deals with a `SessionOpener`,
 * so the tests replace it at this boundary and never open a real session.
 *
 * In a browser (the demo server, Playwright) there is no Rust side: calls are recorded on `globalThis.__mcSessions`, where
 * the e2e reads them (and can make the next answers "unsupported" to see the copy fallback).
 */

/** `schema.DESKTOP_ID_RX` (core/agents/schema.py): `local_` + 36 of [0-9a-f-]. The Rust side checks the same rule. */
export const DESKTOP_ID_RX = /^local_[0-9a-f-]{36}$/;

export type OpenResult = "opened" | "unsupported" | "invalid";

export interface SessionOpener {
  /** Asks the OS to open the desktop app at this session. Never rejects: a failure is "unsupported". */
  open(desktopId: string): Promise<OpenResult>;
}

function asResult(value: unknown): OpenResult {
  return value === "opened" || value === "invalid" ? value : "unsupported";
}

/** The Rust command. Only a checked id is ever passed (`openSession` checks first). */
export const tauriOpener: SessionOpener = {
  async open(desktopId) {
    try {
      return asResult(await invoke<string>("open_desktop_session", { desktopId }));
    } catch {
      return "unsupported";
    }
  },
};

/** What the browser stand-in records (the e2e reads `globalThis.__mcSessions`). */
export interface SessionLog {
  opened: string[];
  /** What the stand-in answers ("opened" unless a test set another before the click). */
  answer: OpenResult;
}

declare global {
  var __mcSessions: SessionLog | undefined;
}

/** The browser stand-in: never opens anything, only records the id it was asked for. */
export function recordingOpener(log: SessionLog = (globalThis.__mcSessions ??= newLog())): SessionOpener {
  return {
    open(desktopId) {
      log.opened.push(desktopId);
      return Promise.resolve(log.answer);
    },
  };
}

function newLog(): SessionLog {
  return { opened: [], answer: "opened" };
}

let current: SessionOpener | undefined;

/** The app's opener: the Rust command in Tauri, the recorder elsewhere. */
export function getSessionOpener(): SessionOpener {
  current ??= isTauri() ? tauriOpener : recordingOpener();
  return current;
}

/** Tests: replace the opener (undefined: back to the default choice). */
export function setSessionOpener(opener: SessionOpener | undefined): void {
  current = opener;
}

/** Whether a row can offer "Open in Claude": it has a desktop id of the right shape (CLI runs and privacy full have none). */
export function canOpenSession(desktopId: string | null | undefined): desktopId is string {
  return typeof desktopId === "string" && DESKTOP_ID_RX.test(desktopId);
}

/** How long an "unsupported" answer turns every Open button into "Copy session name" before Open is tried again. */
export const UNSUPPORTED_MS = 5 * 60_000;

interface SupportState {
  /** When the last "unsupported" answer came (0: none, or an "opened" since). */
  unsupportedAt: number;
  set: (result: OpenResult, now: number) => void;
}

/** The handler's last known state, shared by every button (the Rust side detects it again on each call). */
export const useSessionSupport = create<SupportState>()((set) => ({
  unsupportedAt: 0,
  set: (result, now) => {
    if (result === "unsupported") set({ unsupportedAt: now });
    else if (result === "opened") set({ unsupportedAt: 0 });
  },
}));

/** True while the last answer was "unsupported" and not older than UNSUPPORTED_MS. */
export function isUnsupported(unsupportedAt: number, now: number): boolean {
  return unsupportedAt > 0 && now - unsupportedAt < UNSUPPORTED_MS;
}

/** Opens the session: "invalid" without asking anyone when the id fails the rule, else the opener's answer. */
export async function openSession(desktopId: string, now: () => number = Date.now): Promise<OpenResult> {
  if (!canOpenSession(desktopId)) return "invalid";
  const result = await getSessionOpener().open(desktopId);
  useSessionSupport.getState().set(result, now());
  return result;
}

export interface NamedSession {
  title: string | null;
  project: string | null;
  kind: string;
  /** When the run started, when known (the detail has it; a board row does not). */
  started?: string | null;
}

/** The text "Copy session name" copies: the title (served only with titles on, at privacy off), else the project (or
 * the agent's name) and the start time when known. Only what the row already shows; never an id. */
export function sessionName(run: NamedSession, agentName: string, locale?: string): string {
  if (run.title !== null && run.title !== "") return run.title;
  const who = run.project ?? agentName;
  if (run.started === null || run.started === undefined) return who;
  const at = new Date(run.started);
  if (Number.isNaN(at.getTime())) return who;
  const when = at.toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
  return `${who}, started ${when}`;
}
