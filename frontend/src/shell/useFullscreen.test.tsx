import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import * as Dialog from "@radix-ui/react-dialog";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { takeConsoleCalls } from "@/test/console-guard";
import { useFullscreen, useFullscreenKeys } from "./useFullscreen";

/** A fake Tauri window: fullscreen state, and the resize listener the hook registers. */
const win = vi.hoisted(() => {
  const state = { fullscreen: false, broken: false, handlers: new Set<() => void>() };
  return {
    state,
    isFullscreen: vi.fn(() => Promise.resolve(state.fullscreen)),
    setFullscreen: vi.fn((on: boolean) => {
      state.fullscreen = on;
      state.handlers.forEach((h) => {
        h();
      });
      return Promise.resolve();
    }),
    onResized: vi.fn((handler: () => void) => {
      state.handlers.add(handler);
      return Promise.resolve(() => {
        state.handlers.delete(handler);
      });
    }),
  };
});
vi.mock("@tauri-apps/api/window", () => ({
  getCurrentWindow: () => {
    if (win.state.broken) throw new TypeError("no window <secret>");
    return win;
  },
}));

const setTauri = (value: boolean) => {
  Object.defineProperty(globalThis, "isTauri", { value, configurable: true, writable: true });
};

function setDomFullscreen(enabled: boolean) {
  Object.defineProperty(document, "fullscreenEnabled", { value: enabled, configurable: true });
}
let fullscreenElement: Element | null = null;
const dom = { request: vi.fn(() => Promise.resolve()), exit: vi.fn(() => Promise.resolve()) };
function installDomApi() {
  setDomFullscreen(true);
  fullscreenElement = null;
  Object.defineProperty(document, "fullscreenElement", { get: () => fullscreenElement, configurable: true });
  dom.request = vi.fn(() => {
    fullscreenElement = document.documentElement;
    document.dispatchEvent(new Event("fullscreenchange"));
    return Promise.resolve();
  });
  dom.exit = vi.fn(() => {
    fullscreenElement = null;
    document.dispatchEvent(new Event("fullscreenchange"));
    return Promise.resolve();
  });
  document.documentElement.requestFullscreen = dom.request;
  document.exitFullscreen = dom.exit;
}
function removeDomApi() {
  // @ts-expect-error jsdom has none of these, so deleting restores that
  delete document.fullscreenEnabled;
  // @ts-expect-error jsdom has none of these, so deleting restores that
  delete document.fullscreenElement;
  // @ts-expect-error jsdom has none of these, so deleting restores that
  delete document.exitFullscreen;
  // @ts-expect-error jsdom has none of these, so deleting restores that
  delete document.documentElement.requestFullscreen;
}

beforeEach(() => {
  win.state.broken = false;
  win.state.fullscreen = false;
  win.state.handlers.clear();
  win.isFullscreen.mockClear();
  win.setFullscreen.mockClear();
});
afterEach(() => {
  setTauri(false);
  removeDomApi();
});

describe("useFullscreen in a plain browser", () => {
  it("is unsupported where the Fullscreen API is missing", () => {
    const { result } = renderHook(() => useFullscreen());
    expect(result.current.supported).toBe(false);
  });

  it("toggles through the Fullscreen API and follows fullscreenchange", async () => {
    installDomApi();
    const { result } = renderHook(() => useFullscreen());
    expect(result.current.supported).toBe(true);
    expect(result.current.isFullscreen).toBe(false);
    act(() => {
      result.current.toggle();
    });
    await waitFor(() => {
      expect(result.current.isFullscreen).toBe(true);
    });
    expect(dom.request).toHaveBeenCalledTimes(1);
    act(() => {
      result.current.toggle();
    });
    await waitFor(() => {
      expect(result.current.isFullscreen).toBe(false);
    });
    expect(dom.exit).toHaveBeenCalledTimes(1);
  });

  it("exit does nothing when the page is not fullscreen", () => {
    installDomApi();
    const { result } = renderHook(() => useFullscreen());
    act(() => {
      result.current.exit();
    });
    expect(dom.exit).not.toHaveBeenCalled();
  });

  it("notices a fullscreen change it did not start (the browser's own F11 or Esc)", async () => {
    installDomApi();
    const { result } = renderHook(() => useFullscreen());
    act(() => {
      fullscreenElement = document.documentElement;
      document.dispatchEvent(new Event("fullscreenchange"));
    });
    await waitFor(() => {
      expect(result.current.isFullscreen).toBe(true);
    });
  });
});

describe("useFullscreen in Tauri", () => {
  beforeEach(() => {
    setTauri(true);
  });

  it("a window that cannot be reached does not throw: not fullscreen, one log line with the error's name only", () => {
    win.state.broken = true;
    const { result } = renderHook(() => useFullscreen());
    expect(result.current.isFullscreen).toBe(false);
    expect(result.current.supported).toBe(false); // F11 and the button then do nothing instead of throwing
    expect(takeConsoleCalls()).toEqual(["console.error: Fullscreen state unavailable: TypeError"]);
  });

  it("is supported, reads the window's state and sets it on toggle", async () => {
    const { result } = renderHook(() => useFullscreen());
    expect(result.current.supported).toBe(true);
    await waitFor(() => {
      expect(win.isFullscreen).toHaveBeenCalled();
    });
    act(() => {
      result.current.toggle();
    });
    await waitFor(() => {
      expect(win.setFullscreen).toHaveBeenCalledWith(true);
    });
    // The window's resize event is what updates the state.
    await waitFor(() => {
      expect(result.current.isFullscreen).toBe(true);
    });
    act(() => {
      result.current.exit();
    });
    await waitFor(() => {
      expect(win.setFullscreen).toHaveBeenLastCalledWith(false);
    });
    await waitFor(() => {
      expect(result.current.isFullscreen).toBe(false);
    });
  });

  it("stops listening when unmounted", async () => {
    const { unmount } = renderHook(() => useFullscreen());
    await waitFor(() => {
      expect(win.state.handlers.size).toBeGreaterThan(0);
    });
    unmount();
    await waitFor(() => {
      expect(win.state.handlers.size).toBe(0);
    });
  });
});

function Keys({ onProbe }: { onProbe: (fs: ReturnType<typeof useFullscreen>) => void }) {
  const fs = useFullscreen();
  useFullscreenKeys(fs);
  onProbe(fs);
  return (
    <Dialog.Root>
      <Dialog.Trigger>open</Dialog.Trigger>
      <Dialog.Portal>
        <Dialog.Content>
          <Dialog.Title>Dialog</Dialog.Title>
          <Dialog.Description>d</Dialog.Description>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

describe("fullscreen keys", () => {
  beforeEach(() => {
    setTauri(true);
  });

  it("F11 toggles fullscreen and is not left to the browser", async () => {
    render(<Keys onProbe={() => undefined} />);
    const event = new KeyboardEvent("keydown", { key: "F11", cancelable: true, bubbles: true });
    act(() => {
      window.dispatchEvent(event);
    });
    expect(event.defaultPrevented).toBe(true);
    await waitFor(() => {
      expect(win.setFullscreen).toHaveBeenCalledWith(true);
    });
  });

  it("Escape leaves fullscreen, and other keys are left alone", async () => {
    render(<Keys onProbe={() => undefined} />);
    await act(async () => {
      await win.setFullscreen(true);
    });
    win.setFullscreen.mockClear();
    const other = new KeyboardEvent("keydown", { key: "a", cancelable: true, bubbles: true });
    act(() => {
      window.dispatchEvent(other);
    });
    expect(other.defaultPrevented).toBe(false);
    expect(win.setFullscreen).not.toHaveBeenCalled();
    await waitFor(() => {
      fireEvent.keyDown(window, { key: "Escape" });
      expect(win.setFullscreen).toHaveBeenCalledWith(false);
    });
  });

  it("Escape does nothing when the window is not fullscreen", async () => {
    render(<Keys onProbe={() => undefined} />);
    await waitFor(() => {
      expect(win.isFullscreen).toHaveBeenCalled();
    });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(win.setFullscreen).not.toHaveBeenCalled();
  });

  it("Escape closes an open dialog first and stays in fullscreen; the next Escape leaves it", async () => {
    const user = userEvent.setup();
    render(<Keys onProbe={() => undefined} />);
    await act(async () => {
      await win.setFullscreen(true);
    });
    win.setFullscreen.mockClear();
    await user.click(screen.getByRole("button", { name: "open" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(win.setFullscreen).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(win.setFullscreen).toHaveBeenCalledWith(false);
    });
  });

  it("does nothing where fullscreen is unsupported", () => {
    setTauri(false);
    render(<Keys onProbe={() => undefined} />);
    const event = new KeyboardEvent("keydown", { key: "F11", cancelable: true, bubbles: true });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
  });
});
