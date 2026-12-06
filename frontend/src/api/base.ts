import { invoke, isTauri } from "@tauri-apps/api/core";

const DEFAULT_API_BASE = "http://127.0.0.1:8000";
const LOOPBACK_BASE = /^http:\/\/(127\.0\.0\.1|localhost):([0-9]{1,5})$/;

let base: string | null = null;

/** Accepts only `http://127.0.0.1:<port>` or `http://localhost:<port>` (no path, no trailing slash); throws otherwise. */
export function validateApiBase(candidate: unknown): string {
  const match = typeof candidate === "string" ? LOOPBACK_BASE.exec(candidate) : null;
  const port = match?.[2] === undefined ? 0 : Number(match[2]);
  if (match === null || port < 1 || port > 65535) {
    throw new Error(
      `Refused API base "${typeof candidate === "string" ? candidate.slice(0, 80) : typeof candidate}": it must be http://127.0.0.1:<port> or http://localhost:<port>.`,
    );
  }
  return match[0];
}

/**
 * Resolves the backend's base URL once, before the first render (plan §6). In Tauri (detected with `isTauri()` from
 * `@tauri-apps/api/core`, which checks `globalThis.isTauri`) it asks the Rust command `get_api_base`, which resolves
 * once the backend answered `/api/health` and rejects with a string when it could not start. In a browser it reads
 * `VITE_API_BASE`, else the default. The URL is validated either way and a refused one is never used (fail closed).
 */
export async function initApiBase(): Promise<void> {
  let candidate: string;
  if (isTauri()) {
    try {
      candidate = await invoke<string>("get_api_base");
    } catch (error: unknown) {
      throw new Error(typeof error === "string" ? error : "The backend could not start.", { cause: error });
    }
  } else {
    const configured = import.meta.env.VITE_API_BASE;
    candidate = configured !== undefined && configured !== "" ? configured : DEFAULT_API_BASE;
  }
  base = validateApiBase(candidate);
}

/** The one place URLs come from (plan §6). Throws if called before `initApiBase()` resolved. */
export function apiBase(): string {
  if (base === null) throw new Error("apiBase() was called before initApiBase() finished.");
  return base;
}

/** Test hooks: set the base directly (validated) or forget it. */
export function setApiBase(value: string): void {
  base = validateApiBase(value);
}
export function resetApiBase(): void {
  base = null;
}
