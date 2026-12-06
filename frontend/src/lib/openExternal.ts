import { isTauri } from "@tauri-apps/api/core";
import { openUrl } from "@tauri-apps/plugin-opener";
import { reportOnce, type Reporter } from "@/api/client";

/** The schemes a link may open. The Tauri capability allows exactly these two as well (defence in depth). */
const ALLOWED = new Set(["http:", "https:"]);

/** Schemes named in a refusal report; any other scheme is reported as "other" (the feed controls the string). */
const KNOWN_REFUSED = new Set([
  "javascript",
  "vbscript",
  "data",
  "file",
  "blob",
  "about",
  "ftp",
  "mailto",
  "tauri",
]);

/** The parsed absolute URL if it is http(s), else null. Relative strings, `javascript:`, `file:` etc. give null. */
export function parseHttpUrl(url: string): URL | null {
  try {
    const parsed = new URL(url);
    return ALLOWED.has(parsed.protocol) ? parsed : null;
  } catch {
    return null;
  }
}

/** Whether `url` is an absolute http(s) URL (what `openExternal` will open). */
export const isHttpUrl = (url: string): boolean => parseHttpUrl(url) !== null;

/**
 * Opens `url` in the system browser, only if it is an absolute http(s) URL. Anything else is ignored and reported once
 * per scheme (the report never contains the URL itself, which may be private). In Tauri it goes through the opener
 * plugin; in a browser through `window.open` with `noopener,noreferrer`. The parsed, normalised URL is what is opened.
 */
export async function openExternal(url: string, report?: Reporter): Promise<void> {
  const parsed = parseHttpUrl(url);
  if (parsed === null) {
    const raw = /^([a-z][a-z0-9+.-]*):/i.exec(url.trim())?.[1]?.toLowerCase();
    const scheme = raw === undefined ? "none" : KNOWN_REFUSED.has(raw) ? raw : "other";
    reportOnce(
      `openExternal:${scheme}`,
      `a link was not opened because it is not http(s) (scheme: ${scheme})`,
      report,
    );
    return;
  }
  if (isTauri()) {
    try {
      await openUrl(parsed.href);
    } catch {
      reportOnce("openExternal:failed", "the system browser could not be opened", report);
    }
    return;
  }
  window.open(parsed.href, "_blank", "noopener,noreferrer");
}

/**
 * Props for an `<a>` that opens `url` through `openExternal`: a real `href` (so the link can be seen, copied and
 * middle-clicked) and a click handler that prevents the default navigation. Null if `url` is not http(s); the caller
 * then renders plain text, so a bad link is never even an `href`.
 */
export function externalLinkProps(url: string | null): {
  href: string;
  onClick: (event: { preventDefault: () => void }) => void;
  onAuxClick: (event: { preventDefault: () => void; button: number }) => void;
} | null {
  if (url === null) return null;
  const parsed = parseHttpUrl(url);
  if (parsed === null) return null;
  return {
    href: parsed.href,
    onClick: (event) => {
      event.preventDefault();
      void openExternal(parsed.href);
    },
    // A middle click would otherwise navigate the webview itself.
    onAuxClick: (event) => {
      if (event.button !== 1) return;
      event.preventDefault();
      void openExternal(parsed.href);
    },
  };
}
