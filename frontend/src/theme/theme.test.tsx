import { act, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, useResolvedTheme } from "./theme";

type Listener = () => void;

/** A controllable prefers-color-scheme: light media query. */
function mockScheme(initialLight: boolean) {
  let light = initialLight;
  const listeners = new Set<Listener>();
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({
      get matches() {
        return light;
      },
      addEventListener: (_: string, fn: Listener) => listeners.add(fn),
      removeEventListener: (_: string, fn: Listener) => listeners.delete(fn),
    })),
  );
  return {
    set(next: boolean) {
      light = next;
      act(() => {
        listeners.forEach((fn) => {
          fn();
        });
      });
    },
    listenerCount: () => listeners.size,
  };
}

const root = document.documentElement;

function Probe() {
  return <p>resolved: {useResolvedTheme()}</p>;
}

describe("ThemeProvider", () => {
  beforeEach(() => {
    mockScheme(false);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    delete root.dataset["theme"];
    delete root.dataset["accent"];
    delete root.dataset["density"];
  });

  it("sets the three data attributes and follows prop changes", () => {
    const view = render(
      <ThemeProvider theme="light" accent="violet" density="compact">
        <Probe />
      </ThemeProvider>,
    );
    expect(root.dataset["theme"]).toBe("light");
    expect(root.dataset["accent"]).toBe("violet");
    expect(root.dataset["density"]).toBe("compact");
    expect(screen.getByText("resolved: light")).toBeInTheDocument();

    view.rerender(
      <ThemeProvider theme="dark" accent="amber" density="comfortable">
        <Probe />
      </ThemeProvider>,
    );
    expect(root.dataset["theme"]).toBe("dark");
    expect(root.dataset["accent"]).toBe("amber");
    expect(root.dataset["density"]).toBe("comfortable");
  });

  it("resolves system from the OS and keeps following it, then unsubscribes", () => {
    vi.unstubAllGlobals();
    const scheme = mockScheme(true);
    const view = render(
      <ThemeProvider theme="system" accent="cyan" density="comfortable">
        <Probe />
      </ThemeProvider>,
    );
    expect(root.dataset["theme"]).toBe("light");
    scheme.set(false);
    expect(root.dataset["theme"]).toBe("dark");
    expect(screen.getByText("resolved: dark")).toBeInTheDocument();
    scheme.set(true);
    expect(root.dataset["theme"]).toBe("light");
    view.unmount();
    expect(scheme.listenerCount()).toBe(0);
  });

  it("ignores the OS when the theme is explicit", () => {
    vi.unstubAllGlobals();
    const scheme = mockScheme(true);
    render(
      <ThemeProvider theme="dark" accent="cyan" density="comfortable">
        <Probe />
      </ThemeProvider>,
    );
    scheme.set(false);
    scheme.set(true);
    expect(root.dataset["theme"]).toBe("dark");
  });

  it("falls back to dark when matchMedia does not exist", () => {
    vi.unstubAllGlobals();
    vi.stubGlobal("matchMedia", undefined);
    render(
      <ThemeProvider theme="system" accent="cyan" density="comfortable">
        <Probe />
      </ThemeProvider>,
    );
    expect(root.dataset["theme"]).toBe("dark");
  });

  it("useResolvedTheme defaults to dark outside a provider", () => {
    const { result } = renderHook(() => useResolvedTheme());
    expect(result.current).toBe("dark");
  });
});
