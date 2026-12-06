import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSettings } from "@/settings";
import { server } from "@/test/server";
import { FullscreenProvider } from "./fullscreen";
import { ConnectionPill, formatClock, formatDate, Header } from "./Header";
import { BASE, healthBody, mockApi, renderApp, resetStores, stubMedia, unstubMedia } from "./test-utils";

beforeEach(() => {
  resetStores();
  mockApi();
});
afterEach(() => {
  vi.useRealTimers();
  unstubMedia();
});

describe("the header", () => {
  it("shows the layout's name and hint", () => {
    renderApp(<Header name="Focus" hint="Deadlines and agents front and centre" />);
    expect(screen.getByRole("heading", { level: 1, name: "Focus" })).toBeInTheDocument();
    expect(screen.getByText("Deadlines and agents front and centre")).toBeInTheDocument();
  });

  it("formats the clock as HH:MM:SS and the date as 'Fri, Nov 13'", () => {
    expect(formatClock(new Date(2026, 10, 13, 9, 5, 7))).toBe("09:05:07");
    expect(formatClock(new Date(2026, 0, 1, 23, 59, 59))).toBe("23:59:59");
    expect(formatDate(new Date(2026, 10, 13))).toBe("Fri, Nov 13");
  });

  it("the clock ticks every second from the shared tick", () => {
    vi.useFakeTimers({ now: new Date(2026, 10, 13, 9, 5, 7) });
    renderApp(<Header name="Overview" hint="h" />);
    expect(screen.getByText("09:05:07")).toBeInTheDocument();
    expect(screen.getByText("Fri, Nov 13")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByText("09:05:08")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(55_000);
    });
    expect(screen.getByText("09:06:03")).toBeInTheDocument();
  });

  it("the clock rolls over midnight into the next date", () => {
    vi.useFakeTimers({ now: new Date(2026, 10, 13, 23, 59, 59) });
    renderApp(<Header name="Overview" hint="h" />);
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByText("00:00:00")).toBeInTheDocument();
    expect(screen.getByText("Sat, Nov 14")).toBeInTheDocument();
  });
});

describe("the privacy button", () => {
  it("cycles off → semi → full → off, says the level, and is pressed at semi and full", async () => {
    const user = userEvent.setup();
    renderApp(<Header name="Overview" hint="h" />);
    const button = () => screen.getByRole("button", { name: /^Privacy:/ });
    expect(button()).toHaveTextContent("Privacy: off");
    expect(button()).toHaveAttribute("aria-pressed", "false");
    await user.click(button());
    expect(button()).toHaveTextContent("Privacy: semi");
    expect(button()).toHaveAttribute("aria-pressed", "true");
    await user.click(button());
    expect(button()).toHaveTextContent("Privacy: full");
    expect(button()).toHaveAttribute("aria-pressed", "true");
    await user.click(button());
    expect(button()).toHaveTextContent("Privacy: off");
    expect(useSettings.getState().privacy).toBe("off");
  });

  it("starts at the privacy-at-launch level when the store was made with one", () => {
    useSettings.setState({ privacy: "full" });
    renderApp(<Header name="Overview" hint="h" />);
    expect(screen.getByRole("button", { name: "Privacy: full" })).toBeInTheDocument();
  });
});

describe("the theme button", () => {
  it("switches dark and light, labelled with where it goes", async () => {
    const user = userEvent.setup();
    renderApp(<Header name="Overview" hint="h" />);
    expect(document.documentElement.dataset["theme"]).toBe("dark");
    await user.click(screen.getByRole("button", { name: "Switch to light theme" }));
    expect(document.documentElement.dataset["theme"]).toBe("light");
    expect(useSettings.getState().theme).toBe("light");
    await user.click(screen.getByRole("button", { name: "Switch to dark theme" }));
    expect(document.documentElement.dataset["theme"]).toBe("dark");
  });

  it("with the System setting it switches away from whatever system resolves to", async () => {
    stubMedia(["(prefers-color-scheme: light)"]);
    useSettings.setState({ theme: "system" });
    const user = userEvent.setup();
    renderApp(<Header name="Overview" hint="h" />);
    expect(document.documentElement.dataset["theme"]).toBe("light");
    await user.click(screen.getByRole("button", { name: "Switch to dark theme" }));
    expect(useSettings.getState().theme).toBe("dark");
  });
});

describe("the connection pill", () => {
  const pill = () => screen.getByRole("status", { name: "Connection" });

  it("is muted 'Connecting…' until the first health answer", () => {
    renderApp(<ConnectionPill />);
    expect(pill()).toHaveTextContent("Connecting…");
    expect(pill()).toHaveAttribute("data-tone", "muted");
  });

  it("is green 'All sources live' when every source is ok and not stale", async () => {
    renderApp(<ConnectionPill />);
    expect(await screen.findByText("All sources live")).toHaveAttribute("data-tone", "ok");
  });

  it("is amber 'N sources stale' when sources are stale", async () => {
    mockApi("stale");
    renderApp(<ConnectionPill />);
    const text = await screen.findByText(/sources? stale$/);
    expect(text).toHaveAttribute("data-tone", "warn");
    expect(text.textContent).toMatch(/^[1-6] sources? stale$/);
  });

  it("counts one stale source in the singular", async () => {
    const body = structuredClone(healthBody("ok")) as { caches: Record<string, Record<string, unknown>> };
    body.caches["weather"] = { ...body.caches["weather"], stale: true, error: "timeout" };
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body)));
    renderApp(<ConnectionPill />);
    expect(await screen.findByText("1 source stale")).toHaveAttribute("data-tone", "warn");
  });

  it("a stale git source (listed in Settings) does not turn the pill amber (wi-c)", async () => {
    const body = structuredClone(healthBody("ok")) as { caches: Record<string, Record<string, unknown>> };
    body.caches["git"] = { has_data: true, fetched_at: null, stale: true, error: "timeout after 120s" };
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body)));
    renderApp(<ConnectionPill />);
    expect(await screen.findByText("All sources live")).toHaveAttribute("data-tone", "ok");
  });

  it("counts a source with no data and an error as unavailable", async () => {
    const body = structuredClone(healthBody("ok")) as { caches: Record<string, Record<string, unknown>> };
    body.caches["news"] = { has_data: false, fetched_at: null, stale: false, error: "feed down" };
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body)));
    renderApp(<ConnectionPill />);
    expect(await screen.findByText("1 source unavailable")).toHaveAttribute("data-tone", "warn");
  });

  it("waits (muted) while a source has not fetched yet", async () => {
    const body = structuredClone(healthBody("ok")) as {
      caches: Record<string, Record<string, unknown>>;
    };
    body.caches["system"] = { has_data: false, fetched_at: null, stale: false, error: null };
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body)));
    const waiting = renderApp(<ConnectionPill />);
    expect(await screen.findByText("Connecting…")).toBeInTheDocument();
    waiting.unmount();

    body.caches["system"] = { ...body.caches["system"], has_data: true, error: null, stale: false };
    renderApp(<ConnectionPill />);
    expect(await screen.findByText("All sources live")).toBeInTheDocument();
  });

  it("never counts a cache the source list does not name (an older backend's failing gcp, removed in W0)", async () => {
    const body = structuredClone(healthBody("ok")) as {
      caches: Record<string, Record<string, unknown>>;
    };
    body.caches["gcp"] = { has_data: false, fetched_at: null, stale: false, error: "denied" };
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.json(body)));
    renderApp(<ConnectionPill />);
    expect(await screen.findByText("All sources live")).toBeInTheDocument();
  });

  it("is red 'Backend unreachable' when health fails and the stream is down", async () => {
    server.use(http.get(`${BASE}/api/health`, () => HttpResponse.error()));
    const view = renderApp(<ConnectionPill />);
    act(() => {
      view.source().fail({ closed: true });
    });
    expect(await screen.findByText("Backend unreachable")).toHaveAttribute("data-tone", "bad");
  });

  it("is amber 'Health check failing' when only the health route fails and the stream is open", async () => {
    server.use(http.get(`${BASE}/api/health`, () => new HttpResponse(null, { status: 503 })));
    const view = renderApp(<ConnectionPill />);
    act(() => {
      view.source().open();
    });
    expect(await screen.findByText("Health check failing")).toHaveAttribute("data-tone", "warn");
  });

  it("is amber 'Live stream down' when health answers but the stream is cut", async () => {
    const view = renderApp(<ConnectionPill />);
    expect(await screen.findByText("All sources live")).toBeInTheDocument();
    act(() => {
      view.source().fail({ closed: true });
    });
    expect(await screen.findByText("Live stream down")).toHaveAttribute("data-tone", "warn");
  });
});

describe("the fullscreen button", () => {
  afterEach(() => {
    // @ts-expect-error jsdom has none of these, so deleting restores that
    delete document.fullscreenEnabled;
    // @ts-expect-error jsdom has none of these, so deleting restores that
    delete document.fullscreenElement;
    // @ts-expect-error jsdom has none of these, so deleting restores that
    delete document.documentElement.requestFullscreen;
    // @ts-expect-error jsdom has none of these, so deleting restores that
    delete document.exitFullscreen;
  });

  it("is absent where fullscreen is not available", () => {
    renderApp(
      <FullscreenProvider>
        <Header name="Overview" hint="h" />
      </FullscreenProvider>,
    );
    expect(screen.queryByRole("button", { name: /full screen/ })).not.toBeInTheDocument();
  });

  it("enters full screen and then offers to exit", async () => {
    let element: Element | null = null;
    Object.defineProperty(document, "fullscreenEnabled", { value: true, configurable: true });
    Object.defineProperty(document, "fullscreenElement", { get: () => element, configurable: true });
    const request = vi.fn(() => {
      element = document.documentElement;
      document.dispatchEvent(new Event("fullscreenchange"));
      return Promise.resolve();
    });
    document.documentElement.requestFullscreen = request;
    document.exitFullscreen = vi.fn(() => Promise.resolve());
    const user = userEvent.setup();
    renderApp(
      <FullscreenProvider>
        <Header name="Overview" hint="h" />
      </FullscreenProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Enter full screen" }));
    expect(request).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
  });
});
