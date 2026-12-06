import { isTauri } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { useCallback, useEffect, useState } from "react";

export interface Fullscreen {
  /** Whether this environment can go fullscreen at all (the Tauri window, or a browser with the Fullscreen API). */
  supported: boolean;
  isFullscreen: boolean;
  toggle: () => void;
  exit: () => void;
}

/** True when a plain browser can do fullscreen (Vite, Playwright, the demo). `fullscreenEnabled` is absent in jsdom. */
const domSupported = () =>
  typeof document !== "undefined" && "fullscreenEnabled" in document && document.fullscreenEnabled;

/** Whether the Tauri window object can be obtained (it throws in a broken environment). */
function canReachWindow(): boolean {
  try {
    getCurrentWindow();
    return true;
  } catch {
    return false;
  }
}

/**
 * Fullscreen for the app window. In Tauri it is the native window's fullscreen (kept in step with the window's
 * resize events, so the state is right however it changed); in a browser it is the Fullscreen API on the page.
 * Nothing here touches the Tauri window until it is needed, so importing this outside Tauri is safe.
 */
export function useFullscreen(): Fullscreen {
  const tauri = isTauri();
  const [isFullscreen, setIsFullscreen] = useState(false);
  // Whether the Tauri window can be reached at all, probed once; if not, fullscreen is unsupported (never a throw).
  const [unreachable] = useState(() => tauri && !canReachWindow());

  useEffect(() => {
    if (tauri) {
      let win: ReturnType<typeof getCurrentWindow>;
      try {
        win = getCurrentWindow();
      } catch (error) {
        // A window that cannot be reached must not take the app down: carry on as "not fullscreen" (the name only, no message).
        console.error(`Fullscreen state unavailable: ${error instanceof Error ? error.name : "Error"}`);
        return undefined;
      }
      let alive = true;
      const sync = () => {
        void win.isFullscreen().then((value) => {
          if (alive) setIsFullscreen(value);
        });
      };
      sync();
      const unlisten = win.onResized(sync);
      return () => {
        alive = false;
        void unlisten.then((off) => {
          off();
        });
      };
    }
    const sync = () => {
      setIsFullscreen(document.fullscreenElement !== null);
    };
    sync();
    document.addEventListener("fullscreenchange", sync);
    return () => {
      document.removeEventListener("fullscreenchange", sync);
    };
  }, [tauri]);

  const set = useCallback(
    (on: boolean) => {
      if (tauri) {
        void getCurrentWindow().setFullscreen(on);
      } else if (on) {
        void document.documentElement.requestFullscreen().catch(() => undefined);
      } else if (document.fullscreenElement !== null) {
        void document.exitFullscreen().catch(() => undefined);
      }
    },
    [tauri],
  );

  const toggle = useCallback(() => {
    if (tauri) {
      const win = getCurrentWindow();
      void win.isFullscreen().then((current) => win.setFullscreen(!current));
    } else {
      set(document.fullscreenElement === null);
    }
  }, [tauri, set]);

  const exit = useCallback(() => {
    set(false);
  }, [set]);

  return { supported: (tauri && !unreachable) || (!tauri && domSupported()), isFullscreen, toggle, exit };
}

/** Radix overlays that Escape must close before it may leave fullscreen (dialogs, menus, listboxes while open). */
const OPEN_LAYER = '[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"]';

/**
 * F11 toggles fullscreen; Escape leaves it, but only when nothing else wants the key: a Radix layer that handled it
 * has already called `preventDefault`, and one still in the DOM means the key belongs to it. Other keys are untouched.
 * (In a browser, Escape leaves fullscreen natively; this covers the Tauri window, which has no such default.)
 */
export function useFullscreenKeys({ supported, isFullscreen, toggle, exit }: Fullscreen): void {
  useEffect(() => {
    if (!supported) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "F11") {
        event.preventDefault();
        toggle();
      } else if (
        event.key === "Escape" &&
        isFullscreen &&
        !event.defaultPrevented &&
        document.querySelector(OPEN_LAYER) === null
      ) {
        exit();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [supported, isFullscreen, toggle, exit]);
}
