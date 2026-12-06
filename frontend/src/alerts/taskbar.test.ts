import type { Image } from "@tauri-apps/api/image";
import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { APP_TITLE, signalOf, windowTitle, type AttentionAnswer } from "./attentionSignals";
import {
  createWindowSignals,
  DOT_COLOURS,
  DOT_SIZE,
  dotPixels,
  getWindowSignals,
  setWindowSignals,
  useWindowSignals,
  type SignalWindow,
  type WindowSignalsDeps,
} from "./taskbar";

/** A stubbed Tauri window that records what it was asked, and the image each signal is drawn as. */
function harness(overrides: Partial<WindowSignalsDeps> = {}) {
  const calls: string[] = [];
  const win: SignalWindow = {
    setOverlayIcon: vi.fn((icon?: Image) => {
      calls.push(`overlay:${icon === undefined ? "none" : (icon as unknown as { signal: string }).signal}`);
      return Promise.resolve();
    }),
    setTitle: vi.fn((title: string) => {
      calls.push(`title:${title}`);
      return Promise.resolve();
    }),
  };
  const page = { title: APP_TITLE };
  const icon = vi.fn((signal: "needs" | "turn") => Promise.resolve({ signal } as unknown as Image));
  const signals = createWindowSignals({
    tauri: () => true,
    window: () => win,
    icon,
    document: () => page,
    ...overrides,
  });
  return { signals, calls, win, page, icon };
}

describe("the rules (one place for the sidebar, the title and the taskbar)", () => {
  it.each([
    [{ needs: 2, turn: 0 }, "needs", "(2) Mission Control"],
    [{ needs: 1, turn: 3 }, "needs", "(1) Mission Control"],
    [{ needs: 0, turn: 3 }, "turn", "Mission Control"],
    [{ needs: 0, turn: 0 }, null, "Mission Control"],
  ] as const)("%o is the %s dot and the title '%s'", (signals, dot, title) => {
    expect(signalOf(signals)).toBe(dot);
    expect(windowTitle(signals)).toBe(title);
  });
});

describe("the taskbar dot", () => {
  it("is amber for needs, lavender for a finished turn only, and cleared for neither", async () => {
    const { signals, calls } = harness();
    await signals.overlay("needs");
    await signals.overlay("turn");
    await signals.overlay(null);
    expect(calls).toEqual(["overlay:needs", "overlay:turn", "overlay:none"]);
  });

  it("is set once per change, not on every poll with the same answer", async () => {
    const { signals, calls, icon } = harness();
    for (let poll = 0; poll < 5; poll += 1) await signals.overlay("needs");
    await signals.overlay("turn");
    await signals.overlay("needs");
    expect(calls).toEqual(["overlay:needs", "overlay:turn", "overlay:needs"]);
    // each dot is drawn once and reused
    expect(icon.mock.calls.map(([signal]) => signal)).toEqual(["needs", "turn"]);
  });

  it("the first answer always sets the dot and the title, even to nothing (a reloaded page may have left the old ones)", async () => {
    const { signals, calls } = harness();
    await signals.overlay(null);
    await signals.title(APP_TITLE);
    await signals.overlay(null); // and then not again
    await signals.title(APP_TITLE);
    expect(calls).toEqual(["overlay:none", "title:Mission Control"]);
  });

  it("lands in the order the changes came, even when an image is slow", async () => {
    let release: () => void = () => undefined;
    const slow = new Promise<void>((resolve) => {
      release = resolve;
    });
    const { signals, calls } = harness({
      icon: async (signal) => {
        if (signal === "needs") await slow;
        return { signal } as unknown as Image;
      },
    });
    const first = signals.overlay("needs");
    const second = signals.overlay(null);
    release();
    await Promise.all([first, second]);
    expect(calls).toEqual(["overlay:needs", "overlay:none"]);
  });

  it("outside Tauri (the browser demo, the tests) does nothing and throws nothing", async () => {
    const window = vi.fn(() => {
      throw new Error("no Tauri window");
    });
    const icon = vi.fn(() => Promise.reject(new Error("no Tauri")));
    const { signals } = harness({ tauri: () => false, window, icon });
    await expect(signals.overlay("needs")).resolves.toBeUndefined();
    await expect(signals.title("(2) Mission Control")).resolves.toBeUndefined();
    expect(window).not.toHaveBeenCalled();
    expect(icon).not.toHaveBeenCalled();
  });

  it("the app's own signals in jsdom (no Tauri) do nothing and throw nothing", async () => {
    setWindowSignals(undefined);
    await expect(getWindowSignals().overlay("needs")).resolves.toBeUndefined();
    await expect(getWindowSignals().overlay(null)).resolves.toBeUndefined();
    setWindowSignals(undefined);
  });

  it("a refused call or a failed image is dropped quietly, and the next change tries again", async () => {
    let refuse = true;
    let failImage = true;
    const calls: string[] = [];
    const { signals } = harness({
      window: () => ({
        setOverlayIcon: (icon?: Image) => {
          if (refuse) return Promise.reject(new Error("not allowed"));
          calls.push(icon === undefined ? "none" : (icon as unknown as { signal: string }).signal);
          return Promise.resolve();
        },
        setTitle: () => Promise.resolve(),
      }),
      icon: (signal) => {
        if (failImage) return Promise.reject(new Error("no image"));
        return Promise.resolve({ signal } as unknown as Image);
      },
    });
    await expect(signals.overlay("turn")).resolves.toBeUndefined(); // the image fails
    failImage = false;
    await expect(signals.overlay("needs")).resolves.toBeUndefined(); // the window refuses
    refuse = false;
    await signals.overlay("turn"); // drawn again, not kept as a failure
    expect(calls).toEqual(["turn"]);
  });

  it("after a failed call the same answer is tried again (the dot never stays missing while the sidebar shows it)", async () => {
    let refuse = true;
    const calls: string[] = [];
    const { signals } = harness({
      window: () => ({
        setOverlayIcon: () => {
          if (refuse) return Promise.reject(new Error("no taskbar button yet"));
          calls.push("set");
          return Promise.resolve();
        },
        setTitle: (title) => {
          if (refuse) return Promise.reject(new Error("no window yet"));
          calls.push(`title:${title}`);
          return Promise.resolve();
        },
      }),
    });
    await signals.overlay("needs");
    await signals.title("(1) Mission Control");
    refuse = false;
    await signals.overlay("needs");
    await signals.title("(1) Mission Control");
    await signals.overlay("needs"); // and then once only
    await signals.title("(1) Mission Control");
    expect(calls).toEqual(["set", "title:(1) Mission Control"]);
  });
});

describe("the window title", () => {
  it("names the page and, under Tauri, the window, once per change", async () => {
    const { signals, calls, page } = harness();
    await signals.title("(2) Mission Control");
    await signals.title("(2) Mission Control");
    expect(page.title).toBe("(2) Mission Control");
    await signals.title(APP_TITLE);
    expect(page.title).toBe(APP_TITLE);
    expect(calls).toEqual(["title:(2) Mission Control", "title:Mission Control"]);
  });

  it("in the browser names the page only", async () => {
    const window = vi.fn();
    const { signals, page } = harness({ tauri: () => false, window });
    await signals.title("(1) Mission Control");
    expect(page.title).toBe("(1) Mission Control");
    expect(window).not.toHaveBeenCalled();
  });
});

describe("the dot's pixels", () => {
  const at = (pixels: Uint8Array, x: number, y: number) =>
    Array.from(pixels.slice((y * DOT_SIZE + x) * 4, (y * DOT_SIZE + x) * 4 + 4));

  it.each(["needs", "turn"] as const)(
    "%s: its colour in the middle, a dark ring at the edge, clear corners",
    (signal) => {
      const pixels = dotPixels(DOT_COLOURS[signal]);
      expect(pixels).toHaveLength(DOT_SIZE * DOT_SIZE * 4);
      const middle = DOT_SIZE / 2;
      expect(at(pixels, middle, middle)).toEqual([...DOT_COLOURS[signal], 255]);
      expect(at(pixels, 0, 0)[3]).toBe(0);
      expect(at(pixels, DOT_SIZE - 1, DOT_SIZE - 1)[3]).toBe(0);
      const edge = at(pixels, middle, 1); // inside the disc, in the ring
      expect(edge[3]).toBeGreaterThan(128);
      expect(Math.max(...edge.slice(0, 3))).toBeLessThan(80);
    },
  );

  it("amber and lavender are told apart", () => {
    expect(DOT_COLOURS.needs).toEqual([0xfb, 0xbf, 0x24]);
    expect(DOT_COLOURS.turn).toEqual([0x7f, 0x77, 0xdd]);
  });
});

describe("useWindowSignals (the sidebar's one call)", () => {
  afterEach(() => {
    setWindowSignals(undefined);
  });

  const answer = (over: Partial<AttentionAnswer> = {}): AttentionAnswer => ({
    needs: 1,
    turn: 0,
    receivedAt: 1000,
    outdated: false,
    ...over,
  });

  it("a failed call is tried again once per new poll answer, not on every render (review finding 6)", async () => {
    let refuse = true;
    let attempts = 0;
    setWindowSignals(
      createWindowSignals({
        tauri: () => true,
        window: () => ({
          setOverlayIcon: () => {
            attempts += 1;
            return refuse ? Promise.reject(new Error("no taskbar button yet")) : Promise.resolve();
          },
          setTitle: () => Promise.resolve(),
        }),
        icon: (signal) => Promise.resolve({ signal } as unknown as Image),
        document: () => ({ title: APP_TITLE }),
      }),
    );
    const { rerender } = renderHook(
      (props: AttentionAnswer) => {
        useWindowSignals(props);
      },
      { initialProps: answer() },
    );
    await waitFor(() => {
      expect(attempts).toBe(1);
    });
    // other renders with the same answer (a layout change, the launches poll): no new attempt
    for (let render = 0; render < 5; render += 1) rerender(answer());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(attempts).toBe(1);
    // the next poll's answer (the same counts, a new arrival time) tries again, once
    refuse = false;
    rerender(answer({ receivedAt: 2000 }));
    await waitFor(() => {
      expect(attempts).toBe(2);
    });
    rerender(answer({ receivedAt: 3000 }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(attempts).toBe(2); // shown now: nothing more to do
  });

  it("a stale answer while the backend is down shows nothing on the taskbar or in the title (review finding 7)", async () => {
    const { signals, calls } = harness();
    setWindowSignals(signals);
    const { rerender } = renderHook(
      (props: AttentionAnswer) => {
        useWindowSignals(props);
      },
      { initialProps: answer({ needs: 2 }) },
    );
    await waitFor(() => {
      expect(calls).toEqual(["overlay:needs", "title:(2) Mission Control"]);
    });
    rerender(answer({ needs: 2, outdated: true }));
    await waitFor(() => {
      expect(calls.slice(2)).toEqual(["overlay:none", "title:Mission Control"]);
    });
  });
});
