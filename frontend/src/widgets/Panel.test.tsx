import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { loadCapture } from "@/api/__fixtures__/load";
import type { Finance } from "@/api/schemas";
import { money } from "@/lib/format";
import { takeConsoleCalls } from "@/test/console-guard";
import { renderWithData } from "@/test/render";
import { server } from "@/test/server";
import example from "./__example__";
import { ExampleBody } from "./__example__/Example";
import { Panel, PanelView, UnknownWidgetPanel } from "./Panel";
import { Private, type PrivacyLevel } from "./privacy";
import { fetchedAtAgo, PANEL_MATRIX, privateLeaks, renderWidget, TEST_NOW } from "./test-utils";
import { useNow } from "./clock";
import { useSource } from "@/api/useSource";
import { defineWidget, type WidgetDefinition } from "./types";

const BASE = "http://127.0.0.1:8000";
const finance = loadCapture("ok").routes["/api/finance"]?.body as unknown as Finance;
const prices = Object.values(finance.tickers).map((t) => money(t.price));
const symbols = Object.keys(finance.tickers);

/** The example without a `meta`, so the Panel's own age text shows. */
const aged = defineWidget({
  id: "aged",
  title: "Example",
  category: "markets-news",
  sources: ["finance"],
  defaultSize: { w: 4, h: 2 },
  minSize: { w: 3, h: 1 },
  privacy: "names+amounts",
  Component: ExampleBody,
});

afterEach(() => {
  vi.useRealTimers();
});

describe("Panel states × privacy levels (the table every widget test uses)", () => {
  it.each(PANEL_MATRIX)("%s at privacy %s", (state, privacy) => {
    const { container } = renderWidget(
      example,
      {
        state,
        data: finance,
        error: state === "unavailable" || state === "stale" ? "VOO: last_price invalid" : undefined,
      },
      privacy,
    );
    const panel = screen.getByRole("region", { name: "Example" });
    expect(screen.getByRole("heading", { name: "Example" })).toBeInTheDocument();

    if (state === "loading") {
      expect(panel).toHaveAttribute("aria-busy", "true");
      expect(screen.getByText("Loading")).toBeInTheDocument();
      expect(screen.queryByRole("list")).not.toBeInTheDocument();
      return;
    }
    expect(panel).not.toHaveAttribute("aria-busy");

    if (state === "unavailable") {
      expect(screen.getByText("Not available yet")).toBeInTheDocument();
      // The example masks names and amounts: from semi up the raw reason (it names a symbol) is replaced.
      if (privacy === "off") expect(screen.getByText("VOO: last_price invalid")).toBeInTheDocument();
      else expect(screen.getByText("Data unavailable")).toBeInTheDocument();
      expect(privateLeaks(privacy === "off" ? [] : ["VOO"])).toEqual([]);
      expect(screen.queryByRole("list")).not.toBeInTheDocument();
      return;
    }

    // ok and stale: the widget is mounted, masked as the level says.
    expect(screen.getAllByRole("listitem")).toHaveLength(symbols.length);
    for (const symbol of symbols) {
      if (privacy === "off") expect(screen.getAllByText(symbol).length).toBeGreaterThan(0);
      else expect(privateLeaks([symbol])).toEqual([]);
    }
    for (const price of prices) {
      if (privacy === "full") expect(privateLeaks([price])).toEqual([]);
      else expect(container.textContent).toContain(price);
    }
    expect(screen.queryAllByRole("img", { name: "hidden" })).toHaveLength(
      privacy === "off" ? 0 : privacy === "semi" ? symbols.length : symbols.length * 2,
    );
    if (state === "stale") {
      expect(screen.getByRole("button", { name: /^Stale/ })).toBeInTheDocument();
      expect(privateLeaks(privacy === "off" ? [] : ["last_price"])).toEqual([]);
    } else expect(screen.queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
  });
});

describe("Panel header", () => {
  it("shows the definition's meta, or by default the age of the data", () => {
    renderWidget(example, { state: "ok", data: finance });
    expect(screen.getByText("2 symbols")).toBeInTheDocument();
    expect(screen.queryByText(/ago/)).not.toBeInTheDocument();
  });

  it("the default meta is the age from fetchedAt, in the shared format", () => {
    renderWidget(aged, { state: "ok", data: finance, ageSeconds: 58 });
    expect(screen.getByText("58 s ago")).toBeInTheDocument();
  });

  it("shows no meta while loading or unavailable", () => {
    const { unmount } = renderWidget(aged, { state: "loading" });
    expect(screen.queryByText(/ago/)).not.toBeInTheDocument();
    unmount();
    renderWidget(aged, { state: "unavailable" });
    expect(screen.queryByText(/ago/)).not.toBeInTheDocument();
  });

  it("an ok source without a backend time has no age (and no crash)", () => {
    render(
      <RadixTooltip.Provider>
        <PanelView
          definition={aged}
          source={{
            status: "ok",
            data: finance,
            stale: false,
            error: null,
            fetchedAt: null,
            receivedAt: TEST_NOW,
            version: null,
          }}
          privacy="off"
          size={{ w: 4, h: 2 }}
          now={TEST_NOW}
        />
      </RadixTooltip.Provider>,
    );
    expect(screen.getByRole("region", { name: "Example" })).toBeInTheDocument();
    expect(screen.queryByText(/ago/)).not.toBeInTheDocument();
  });
});

describe("the stale pill", () => {
  it("says Stale, and its tooltip (on keyboard focus) gives the age and the error", async () => {
    const user = userEvent.setup();
    renderWidget(example, {
      state: "stale",
      data: finance,
      error: "demo: source went down",
      ageSeconds: 125,
    });
    const pill = screen.getByRole("button", { name: "Stale: updated 2 min ago · demo: source went down" });
    expect(pill).toHaveTextContent("Stale");
    await user.tab();
    expect(pill).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "updated 2 min ago · demo: source went down",
    );
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("with no age and no error it still says the data is out of date", () => {
    render(
      <RadixTooltip.Provider>
        <PanelView
          definition={example}
          source={{
            status: "ok",
            data: finance,
            stale: true,
            error: null,
            fetchedAt: null,
            receivedAt: TEST_NOW,
            version: null,
          }}
          privacy="off"
          size={{ w: 4, h: 2 }}
          now={TEST_NOW}
        />
      </RadixTooltip.Provider>,
    );
    expect(screen.getByRole("button", { name: "Stale" })).toBeInTheDocument();
  });
});

describe("source errors are masked for a widget that has a privacy rule", () => {
  const RAW = "VOO: last_price invalid";
  const plain = defineWidget({ ...aged, id: "plain", privacy: "none" });
  const mapped = defineWidget({
    ...aged,
    id: "mapped",
    reason: (error) => (error === "no key file" ? "No key configured" : null),
  });
  const shown = (
    state: "unavailable" | "stale",
    definition: WidgetDefinition,
    level: PrivacyLevel,
    error = RAW,
  ) => renderWidget(definition, { state, data: finance, error }, level);

  it.each(["semi", "full"] as const)("unavailable at %s: generic text, no raw error anywhere", (level) => {
    shown("unavailable", aged, level);
    expect(screen.getByText("Data unavailable")).toBeInTheDocument();
    expect(privateLeaks(["VOO", "last_price"])).toEqual([]);
  });

  it.each(["semi", "full"] as const)("stale at %s: text, label and tooltip are generic", async (level) => {
    const user = userEvent.setup();
    shown("stale", aged, level);
    const pill = screen.getByRole("button", { name: "Stale: updated 58 s ago · Source error" });
    await user.tab();
    expect(pill).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("updated 58 s ago · Source error");
    expect(privateLeaks(["VOO", "last_price"])).toEqual([]);
  });

  it("at off both show the raw error, as before", () => {
    shown("stale", aged, "off");
    expect(screen.getByRole("button", { name: `Stale: updated 58 s ago · ${RAW}` })).toBeInTheDocument();
  });

  it.each(["off", "semi", "full"] as const)(
    "a widget with no privacy rule shows the raw error at %s",
    (level) => {
      shown("unavailable", plain, level);
      expect(screen.getByText(RAW)).toBeInTheDocument();
    },
  );

  it.each(["off", "semi", "full"] as const)(
    "a mapped reason shows at %s, and an unmapped one is still masked",
    (level) => {
      const { unmount } = shown("unavailable", mapped, level, "no key file");
      expect(screen.getByText("No key configured")).toBeInTheDocument();
      unmount();
      shown("unavailable", mapped, level);
      expect(screen.getByText(level === "off" ? RAW : "Data unavailable")).toBeInTheDocument();
    },
  );

  it("the meta renders inside the privacy provider, so it can mask", () => {
    const withMeta = defineWidget({
      ...aged,
      id: "withmeta",
      meta: () => (
        <>
          for <Private level="names">VOO</Private>
        </>
      ),
    });
    const { unmount } = renderWidget(withMeta, { state: "ok", data: finance }, "off");
    expect(screen.getByText(/for VOO/)).toBeInTheDocument();
    unmount();
    renderWidget(withMeta, { state: "ok", data: finance }, "semi");
    expect(screen.getByText(/^for/)).toBeInTheDocument();
    expect(privateLeaks(["VOO"])).toEqual([]);
  });
});

describe("the error boundary", () => {
  function crashing(state: { throws: boolean }): WidgetDefinition {
    return defineWidget({
      id: "boom",
      title: "Boom",
      category: "system",
      sources: ["finance"],
      defaultSize: { w: 4, h: 2 },
      minSize: { w: 3, h: 1 },
      privacy: "none",
      Component: () => {
        if (state.throws) throw new Error("kaput <secret>");
        return <p>all fine</p>;
      },
    });
  }

  it("shows 'This widget crashed' (no error text), keeps its siblings working, and Retry remounts it", async () => {
    const user = userEvent.setup();
    const state = { throws: true };
    render(
      <RadixTooltip.Provider>
        <PanelView
          definition={crashing(state)}
          source={{
            status: "ok",
            data: finance,
            stale: false,
            error: null,
            fetchedAt: fetchedAtAgo(5),
            receivedAt: TEST_NOW,
            version: null,
          }}
          privacy="off"
          size={{ w: 4, h: 2 }}
          now={TEST_NOW}
        />
        <UnknownWidgetPanel id="sibling" />
      </RadixTooltip.Provider>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("This widget crashed");
    expect(screen.getByRole("alert")).not.toHaveTextContent("kaput");
    expect(screen.getByRole("region", { name: "sibling" })).toBeInTheDocument(); // the rest of the app lives
    expect(screen.getByRole("heading", { name: "Boom" })).toBeInTheDocument();
    // React logs the caught error, and so does the boundary (naming the widget).
    expect(takeConsoleCalls().join("\n")).toContain('Widget "boom" crashed: kaput <secret>');

    state.throws = false;
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByText("all fine")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(takeConsoleCalls()).toEqual([]);
  });

  it("a widget that keeps throwing shows the crash again after Retry", async () => {
    const user = userEvent.setup();
    renderWidget(crashing({ throws: true }), { state: "ok", data: finance });
    takeConsoleCalls();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByRole("alert")).toHaveTextContent("This widget crashed");
    expect(takeConsoleCalls().join("\n")).toContain("crashed");
  });
});

describe("the placeholder for an unknown widget id", () => {
  it("is a panel titled with the id that says the widget is not available", () => {
    render(<UnknownWidgetPanel id="retired-widget" />);
    expect(screen.getByRole("region", { name: "retired-widget" })).toHaveTextContent("Widget not available");
  });
});

describe("<Panel> on live data", () => {
  const financeEvent = (fetchedAt: string, stale = false) => ({
    version: 1,
    available: true,
    body: { ...finance, fetched_at: fetchedAt, stale },
    error: null,
  });

  it("goes loading → ok when the stream delivers the widget's first source, and the age ticks with the shared clock", () => {
    vi.useFakeTimers({ now: TEST_NOW, shouldAdvanceTime: false });
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={aged} privacy="off" size={{ w: 4, h: 2 }} />
      </RadixTooltip.Provider>,
      () => Date.now(),
    );
    expect(screen.getByRole("region", { name: "Example" })).toHaveAttribute("aria-busy", "true");
    act(() => {
      harness.source.open();
      harness.source.send("finance", financeEvent(fetchedAtAgo(58)));
    });
    expect(screen.getByRole("list")).toBeInTheDocument();
    expect(screen.getByText("58 s ago")).toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(screen.getByText("59 s ago")).toBeInTheDocument();
  });

  it("an unavailable event shows 'Not available yet' with the reason", () => {
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={example} privacy="off" size={{ w: 4, h: 2 }} />
      </RadixTooltip.Provider>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("finance", { version: 1, available: false, body: null, error: "upstream down" });
    });
    expect(screen.getByText("Not available yet")).toBeInTheDocument();
    expect(screen.getByText("upstream down")).toBeInTheDocument();
  });

  it("a streamed value goes stale when the stream is cut", () => {
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={example} privacy="off" size={{ w: 4, h: 2 }} />
      </RadixTooltip.Provider>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("finance", financeEvent(new Date().toISOString()));
    });
    expect(screen.queryByRole("button", { name: /^Stale/ })).not.toBeInTheDocument();
    act(() => {
      harness.source.fail({ closed: true });
    });
    expect(screen.getByRole("button", { name: /^Stale.*stream down/ })).toBeInTheDocument();
  });

  it("offers a refresh for refreshable sources: it posts, disables itself while running, then shows the new data", async () => {
    const user = userEvent.setup();
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const posts = vi.fn();
    server.use(
      http.post(`${BASE}/api/finance/refresh`, async () => {
        posts();
        await gate;
        return HttpResponse.json({
          ...finance,
          fetched_at: new Date(TEST_NOW + 60_000).toISOString(),
          tickers: { VOO: { ...finance.tickers["VOO"], price: 700 } },
        });
      }),
    );
    const harness = renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={aged} privacy="off" size={{ w: 4, h: 2 }} />
      </RadixTooltip.Provider>,
    );
    act(() => {
      harness.source.open();
      harness.source.send("finance", financeEvent(fetchedAtAgo(300)));
    });
    const button = screen.getByRole("button", { name: "Refresh Example" });
    await user.click(button);
    await waitFor(() => {
      expect(button).toBeDisabled();
    });
    expect(posts).toHaveBeenCalledTimes(1);
    release();
    await waitFor(() => {
      expect(screen.getByText(/\$700\.00/)).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(button).toBeEnabled();
    });
  });

  it("has no refresh button when the source has no refresh route (system)", () => {
    const system = defineWidget({
      id: "system",
      title: "System",
      category: "system",
      sources: ["system"],
      defaultSize: { w: 5, h: 2 },
      minSize: { w: 3, h: 1 },
      privacy: "none",
      Component: () => <p>cpu</p>,
    });
    renderWithData(
      <RadixTooltip.Provider>
        <Panel definition={system} privacy="off" size={{ w: 5, h: 2 }} />
      </RadixTooltip.Provider>,
    );
    expect(screen.getByRole("heading", { name: "System" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Refresh/ })).not.toBeInTheDocument();
  });

  it("reads privacy through <Private> from the Panel's level (a widget never branches on it)", () => {
    const Name = () => (
      <p>
        <Private level="names">Demo Secret Task Alpha</Private>
      </p>
    );
    const widget = defineWidget({
      id: "names",
      title: "Names",
      category: "system",
      sources: ["finance"],
      defaultSize: { w: 4, h: 2 },
      minSize: { w: 3, h: 1 },
      privacy: "names",
      Component: Name,
    });
    renderWidget(widget, { state: "ok", data: finance }, "semi");
    expect(privateLeaks(["Secret"])).toEqual([]);
  });
});

describe("clock and second key inside a widget (renderWidget's harness)", () => {
  const twoKeys = defineWidget({
    id: "two",
    title: "Two",
    category: "system",
    sources: ["finance", "weather"],
    defaultSize: { w: 4, h: 2 },
    minSize: { w: 3, h: 1 },
    privacy: "none",
    Component: () => {
      const weather = useSource("weather");
      const age = Math.round((useNow() - TEST_NOW) / 1000);
      return <p>{`weather ${weather.status}; clock offset ${String(age)} s`}</p>;
    },
  });

  it("a widget that reads useNow() sees the pinned test clock, and one that reads a second key gets a DataProvider", () => {
    const harness = renderWidget(twoKeys, { state: "ok", data: finance });
    expect(screen.getByText("weather loading; clock offset 0 s")).toBeInTheDocument();
    act(() => {
      harness.source.open();
      harness.source.send("weather", { version: 1, available: false, body: null, error: "no key" });
    });
    expect(screen.getByText("weather unavailable; clock offset 0 s")).toBeInTheDocument();
  });
});
