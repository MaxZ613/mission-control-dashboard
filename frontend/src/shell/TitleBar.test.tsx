import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { takeConsoleCalls } from "@/test/console-guard";
import { WindowFrame } from "./WindowFrame";
import { TitleBar } from "./TitleBar";
import { mockApi, renderApp, resetStores } from "./test-utils";

const win = vi.hoisted(() => {
  const state = { maximized: false, fullscreen: false, broken: false, handlers: new Set<() => void>() };
  return {
    state,
    minimize: vi.fn(() => Promise.resolve()),
    toggleMaximize: vi.fn(() => Promise.resolve()),
    close: vi.fn(() => Promise.resolve()),
    isMaximized: vi.fn(() => Promise.resolve(state.maximized)),
    isFullscreen: vi.fn(() => Promise.resolve(state.fullscreen)),
    setFullscreen: vi.fn(() => Promise.resolve()),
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
    if (win.state.broken) throw new TypeError("no window handle <secret>");
    return win;
  },
}));

const setTauri = (value: boolean) => {
  Object.defineProperty(globalThis, "isTauri", { value, configurable: true, writable: true });
};

beforeEach(() => {
  win.state.maximized = false;
  win.state.fullscreen = false;
  win.state.broken = false;
  win.state.handlers.clear();
  for (const fn of [win.minimize, win.toggleMaximize, win.close, win.isMaximized, win.isFullscreen])
    fn.mockClear();
});
afterEach(() => {
  setTauri(false);
});

describe("the title bar", () => {
  it("has minimise, maximise and close buttons that call the window", async () => {
    const user = userEvent.setup();
    render(<TitleBar />);
    await user.click(screen.getByRole("button", { name: "Minimize" }));
    expect(win.minimize).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Maximize" }));
    expect(win.toggleMaximize).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(win.close).toHaveBeenCalledTimes(1);
  });

  it("shows the app name, and only the bar and brand are drag regions (not the buttons)", () => {
    render(<TitleBar />);
    const bar = screen.getByRole("banner");
    expect(bar).toHaveAttribute("data-tauri-drag-region");
    expect(screen.getByText("Mission Control").parentElement).toHaveAttribute("data-tauri-drag-region");
    for (const button of screen.getAllByRole("button")) {
      expect(button.closest("[data-tauri-drag-region]")).toBe(bar);
      expect(button).not.toHaveAttribute("data-tauri-drag-region");
    }
  });

  it("the buttons are reachable by keyboard, in order", async () => {
    const user = userEvent.setup();
    render(<TitleBar />);
    await user.tab();
    expect(screen.getByRole("button", { name: "Minimize" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Maximize" })).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
  });

  it("the maximise button becomes Restore when the window is maximised, and back", async () => {
    render(<TitleBar />);
    expect(await screen.findByRole("button", { name: "Maximize" })).toBeInTheDocument();
    win.state.maximized = true;
    act(() => {
      win.state.handlers.forEach((h) => {
        h();
      });
    });
    expect(await screen.findByRole("button", { name: "Restore" })).toBeInTheDocument();
    win.state.maximized = false;
    act(() => {
      win.state.handlers.forEach((h) => {
        h();
      });
    });
    expect(await screen.findByRole("button", { name: "Maximize" })).toBeInTheDocument();
  });

  it("stops listening when removed", async () => {
    const { unmount } = render(<TitleBar />);
    await waitFor(() => {
      expect(win.state.handlers.size).toBeGreaterThan(0);
    });
    unmount();
    await waitFor(() => {
      expect(win.state.handlers.size).toBe(0);
    });
  });
});

describe("the title bar in the window frame", () => {
  beforeEach(() => {
    resetStores();
    mockApi();
  });

  it("is absent in a browser", () => {
    renderApp(
      <WindowFrame>
        <div>content</div>
      </WindowFrame>,
    );
    expect(screen.queryByRole("button", { name: "Close" })).not.toBeInTheDocument();
  });

  it("is present in Tauri and hides in fullscreen", async () => {
    setTauri(true);
    renderApp(
      <WindowFrame>
        <div>content</div>
      </WindowFrame>,
    );
    expect(await screen.findByRole("button", { name: "Close" })).toBeInTheDocument();
    win.state.fullscreen = true;
    act(() => {
      win.state.handlers.forEach((h) => {
        h();
      });
    });
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Close" })).not.toBeInTheDocument();
    });
    win.state.fullscreen = false;
    act(() => {
      win.state.handlers.forEach((h) => {
        h();
      });
    });
    expect(await screen.findByRole("button", { name: "Close" })).toBeInTheDocument();
  });

  it("keeps the window controls and gives the scroll box the keyboard while the app content is not ready", async () => {
    setTauri(true);
    renderApp(
      <WindowFrame>
        <p>Starting backend…</p>
      </WindowFrame>,
    );
    expect(await screen.findByRole("button", { name: "Minimize" })).toBeInTheDocument();
    expect(screen.getByText("Starting backend…").parentElement).toHaveFocus();
  });

  it("a title bar that throws leaves the app usable, logs the error's name once and shows nothing of its message", async () => {
    setTauri(true);
    win.state.broken = true; // getCurrentWindow() throws, as with a bad Tauri fake
    renderApp(
      <WindowFrame>
        <button type="button">Content button</button>
      </WindowFrame>,
    );
    expect(await screen.findByRole("button", { name: "Content button" })).toBeInTheDocument();
    expect(screen.queryByRole("banner")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close" })).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("secret");
    // Everything logged: React's own report of the caught error (its default; main.tsx silences it in the app), the
    // fullscreen hook's line and the boundary's line, each with the name only from us.
    const logged = takeConsoleCalls();
    expect(logged).toContain("console.error: Title bar crashed: TypeError");
    expect(logged).toContain("console.error: Fullscreen state unavailable: TypeError");
    expect(logged.filter((line) => line.includes("crashed"))).toHaveLength(1);
    expect(logged.filter((line) => line.includes("Fullscreen state"))).toHaveLength(1);
  });
});
