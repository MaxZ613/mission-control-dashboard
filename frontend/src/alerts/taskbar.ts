import { isTauri } from "@tauri-apps/api/core";
import { Image } from "@tauri-apps/api/image";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { useEffect } from "react";
import { NO_SIGNALS, signalOf, windowTitle, type AttentionAnswer, type Signal } from "./attentionSignals";

/**
 * SS: the taskbar button's overlay dot and the window title, the two signals outside the page (they work with
 * notifications off). Windows draws an overlay at the lower right of the button; that place is the OS's.
 *
 * The dots are drawn here in code (RGBA pixels handed to Tauri's `Image.new`), not shipped as PNGs: no icon files, and no
 * `image-png` Cargo feature. The permissions: `core:window:allow-set-overlay-icon` and `core:window:allow-set-title`
 * (`core:image:allow-new` is already in `core:default`).
 */

/** The two dot colours as RGB: the app's amber "needs you" (the `--amber` token's dark value) and the "your turn" lavender. */
export const DOT_COLOURS = {
  needs: [0xfb, 0xbf, 0x24],
  turn: [0x7f, 0x77, 0xdd],
} as const satisfies Record<Exclude<Signal, null>, readonly [number, number, number]>;

/** The dot's size in pixels: Windows scales it to the overlay size (16 px at 100 %, 32 px at 200 %). */
export const DOT_SIZE = 32;

/** A dark ring around the dot, so it reads on a light taskbar and stands apart from the app icon under it. */
const RING: readonly [number, number, number] = [0x1a, 0x1a, 0x1f];
const RING_ALPHA = 0.9;

const clamp01 = (value: number): number => Math.min(1, Math.max(0, value));

/**
 * A round dot of `rgb` on a transparent square, `size` pixels wide, as RGBA bytes (row by row): a filled disc with a thin
 * dark ring, its edges smoothed by how much of each pixel the disc covers.
 */
export function dotPixels(rgb: readonly [number, number, number], size: number = DOT_SIZE): Uint8Array {
  const pixels = new Uint8Array(size * size * 4);
  const centre = size / 2;
  const outer = size / 2 - 0.5;
  const inner = outer - size / 16;
  for (let y = 0; y < size; y += 1)
    for (let x = 0; x < size; x += 1) {
      const distance = Math.hypot(x + 0.5 - centre, y + 0.5 - centre);
      const cover = clamp01(outer - distance + 0.5);
      const fill = clamp01(inner - distance + 0.5);
      const at = (y * size + x) * 4;
      for (let c = 0; c < 3; c += 1)
        pixels[at + c] = Math.round((rgb[c] as number) * fill + (RING[c] as number) * (1 - fill));
      pixels[at + 3] = Math.round(255 * cover * (fill + RING_ALPHA * (1 - fill)));
    }
  return pixels;
}

/** What this module needs of a Tauri window (a stub in the tests). */
export interface SignalWindow {
  setOverlayIcon(icon?: Image): Promise<void>;
  setTitle(title: string): Promise<void>;
}

export interface WindowSignalsDeps {
  /** Whether the app runs under Tauri (not in the browser demo or the tests). */
  tauri: () => boolean;
  /** The app's window (only asked under Tauri; it may throw). */
  window: () => SignalWindow;
  /** The dot's image for a signal (only asked under Tauri). */
  icon: (signal: Exclude<Signal, null>) => Promise<Image>;
  /** Where the page's own title goes (the browser tab, Alt-Tab in the browser). */
  document: () => Pick<Document, "title"> | undefined;
}

export interface WindowSignals {
  /** Shows `signal` on the taskbar button: does nothing when it is what is already shown. */
  overlay: (signal: Signal) => Promise<void>;
  /** Names the window `text`: does nothing when it already has that name. */
  title: (text: string) => Promise<void>;
}

/**
 * The taskbar dot and the window title. Each is set only when it changes (a poll that brings the same answer sets
 * nothing), the calls run one after another (a quick change and change back can never land out of order), and nothing
 * here throws: outside Tauri the dot does nothing, and a refused or failed call is dropped (the next call tries again, even
 * with the same answer).
 * Both start "unknown", so the first answer always sets both, even to nothing: after a webview reload (the crash screen's
 * Reload, F5, a hot reload) the window may still carry the last page's dot and title (review finding 1).
 */
export function createWindowSignals(deps: WindowSignalsDeps): WindowSignals {
  // "unknown" after a failed call (review finding 5): the next poll with the same answer tries again
  let shown: Signal | "unknown" = "unknown";
  let named: string | null = null; // null: unknown
  let queue: Promise<void> = Promise.resolve();
  const icons = new Map<Exclude<Signal, null>, Promise<Image>>();
  const iconFor = (signal: Exclude<Signal, null>): Promise<Image> => {
    let icon = icons.get(signal);
    if (icon === undefined) {
      icon = deps.icon(signal);
      icons.set(signal, icon);
      // a failed image is made again next time, not kept as a failure
      void icon.catch(() => icons.delete(signal));
    }
    return icon;
  };
  const enqueue = (step: () => Promise<void>): Promise<void> => {
    queue = queue.then(step).catch(() => undefined);
    return queue;
  };
  return {
    overlay: (signal) => {
      if (signal === shown) return queue;
      shown = signal;
      return enqueue(async () => {
        if (!deps.tauri()) return;
        try {
          const icon = signal === null ? undefined : await iconFor(signal);
          await deps.window().setOverlayIcon(icon);
        } catch (error: unknown) {
          if (shown === signal) shown = "unknown";
          throw error;
        }
      });
    },
    title: (text) => {
      if (text === named) return queue;
      named = text;
      const page = deps.document();
      if (page !== undefined) page.title = text;
      return enqueue(async () => {
        if (!deps.tauri()) return;
        try {
          await deps.window().setTitle(text);
        } catch (error: unknown) {
          if (named === text) named = null;
          throw error;
        }
      });
    },
  };
}

const tauriDeps: WindowSignalsDeps = {
  tauri: () => isTauri(),
  window: () => getCurrentWindow(),
  icon: (signal) => Image.new(dotPixels(DOT_COLOURS[signal]), DOT_SIZE, DOT_SIZE),
  document: () => (typeof document === "undefined" ? undefined : document),
};

let current: WindowSignals | undefined;

/** The app's window signals (one per page). */
export function getWindowSignals(): WindowSignals {
  current ??= createWindowSignals(tauriDeps);
  return current;
}

/** Tests: start again with a fresh set (undefined: back to the default one, made on next use). */
export function setWindowSignals(signals: WindowSignals | undefined): void {
  current = signals;
}

/** Puts the attention signals on the taskbar button and in the window title (the sidebar calls it once). */
export function useWindowSignals(answer: AttentionAnswer): void {
  // a stale answer while the backend is down shows nothing outside the page (review finding 7)
  const shown = answer.outdated ? NO_SIGNALS : answer;
  const signal = signalOf(shown);
  const title = windowTitle(shown);
  // Once per change and once per new answer (review finding 6): both calls do nothing when the window already shows
  // this, and a call that failed is tried again when the next poll answers, not on every render.
  useEffect(() => {
    void getWindowSignals().overlay(signal);
    void getWindowSignals().title(title);
  }, [signal, title, answer.receivedAt]);
}
