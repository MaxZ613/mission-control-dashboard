import * as RadixTooltip from "@radix-ui/react-tooltip";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { z } from "zod";
import { loadCapture } from "@/api/__fixtures__/load";
import type { Finance, Weather } from "@/api/schemas";
import { WIDGET_SETTINGS_KEY } from "@/api/widgetSettings";
import { renderWithData, type DataHarness } from "@/test/render";
import { server } from "@/test/server";
import marketsDef from "../markets";
import { Panel } from "../Panel";
import { PRIVACY_LEVELS, type PrivacyLevel } from "../privacy";
import { defineWidget, type WidgetDefinition } from "../types";
import weatherDef from "../weather";
import { saveErrorText } from "./WidgetSettingsDialog";
import { ApiError } from "@/api/client";

const BASE = "http://127.0.0.1:8000";
const finance = loadCapture("ok").routes["/api/finance"]?.body as unknown as Finance;
const weather = loadCapture("ok").routes["/api/weather"]?.body as unknown as Weather;

const MARKETS = { symbols: ["VOO", "SCHD"] };
const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };

interface Backend {
  puts: { widget: string; body: unknown }[];
  gets: number;
}

/** An MSW backend for the settings routes: the saved values, the defaults, and every PUT recorded. */
function backend(
  options: { put?: () => Response | Promise<Response>; saved?: Record<string, unknown> } = {},
): Backend {
  const calls: Backend = { puts: [], gets: 0 };
  const settings: Record<string, unknown> = {
    markets: MARKETS,
    weather: { location: BOSTON },
    ...options.saved,
  };
  server.use(
    http.get(`${BASE}/api/widget-settings`, () => {
      calls.gets += 1;
      return HttpResponse.json({
        settings,
        defaults: { markets: { symbols: ["VOO", "SCHD"] }, weather: { location: BOSTON } },
      });
    }),
    http.put(`${BASE}/api/widget-settings/:widget`, async ({ request, params }) => {
      const body = (await request.json()) as Record<string, unknown>;
      calls.puts.push({ widget: String(params["widget"]), body });
      return options.put?.() ?? HttpResponse.json(body);
    }),
    http.get(`${BASE}/api/finance/:symbol`, ({ params }) =>
      String(params["symbol"]) === "NOPE"
        ? HttpResponse.json({ detail: { message: "unknown symbol: NOPE", error: null } }, { status: 404 })
        : HttpResponse.json({ ...Object.values(finance.tickers)[0], symbol: String(params["symbol"]) }),
    ),
  );
  return calls;
}

function mount(
  definition: WidgetDefinition,
  body: unknown,
  privacy: PrivacyLevel = "off",
  key = "finance",
): DataHarness {
  const harness = renderWithData(
    <RadixTooltip.Provider>
      <Panel definition={definition} privacy={privacy} size={definition.defaultSize} />
    </RadixTooltip.Provider>,
  );
  act(() => {
    harness.source.open();
    harness.source.send(key, { version: 1, available: true, body, error: null });
  });
  return harness;
}
const mountMarkets = (privacy: PrivacyLevel = "off") => mount(marketsDef, finance, privacy);
const mountWeather = (privacy: PrivacyLevel = "off") => mount(weatherDef, weather, privacy, "weather");

const gear = (title: string) => screen.getByRole("button", { name: `${title} settings` });
const dialog = () => screen.getByRole("dialog", { name: /settings$/ });
const saveButton = () => screen.getByRole("button", { name: /^Sav/ });

async function openMarkets() {
  const user = userEvent.setup();
  mountMarkets();
  await user.click(gear("Markets"));
  await screen.findByRole("list", { name: "Symbols" });
  return user;
}

describe("the gear on the Panel", () => {
  it("is there for widgets with a settings spec, named '<Title> settings'", () => {
    backend();
    mountMarkets();
    expect(gear("Markets")).toBeInTheDocument();
  });

  it("is not there for a widget without settings", () => {
    const plain = defineWidget({ ...marketsDef, id: "plain", settings: undefined as never, title: "Plain" });
    mount(plain, finance);
    expect(screen.queryByRole("button", { name: /settings$/ })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh Plain" })).toBeInTheDocument();
  });

  it("is there with no refresh button for a widget with settings and a source that has no refresh", () => {
    const quiet = defineWidget({
      ...marketsDef,
      id: "quiet",
      title: "Quiet",
      sources: ["system"],
      meta: undefined as never,
      cardSource: undefined as never,
      Component: () => <p>quiet body</p>,
      settings: {
        schema: z.object({ on: z.boolean() }),
        fields: [{ kind: "toggle", key: "on", label: "On" }],
      },
    });
    mount(quiet, loadCapture("ok").routes["/api/system"]?.body, "off", "system");
    expect(gear("Quiet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Refresh/ })).not.toBeInTheDocument();
  });

  it("exists on exactly Markets, Weather and C8's three among the real widgets", async () => {
    const { allWidgets } = await import("../registry");
    expect(
      allWidgets()
        .filter((definition) => definition.settings !== undefined)
        .map((definition) => definition.id)
        .sort(),
    ).toEqual(["ai-spend", "markets", "overnight-report", "quick-launch", "weather"]);
  });
});

describe("the settings dialog", () => {
  it("opens as a named dialog with the saved symbols, and has Save (disabled) and Cancel", async () => {
    const calls = backend();
    await openMarkets();
    expect(dialog()).toHaveAccessibleName("Markets settings");
    expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(2);
    expect(saveButton()).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(calls.gets).toBe(1);
  });

  it("Save sends a PUT with the new list, closes the dialog and gives the focus back to the gear", async () => {
    const calls = backend();
    const user = await openMarkets();
    await user.type(screen.getByRole("textbox", { name: "Add a symbol" }), "aapl{Enter}");
    await waitFor(() => {
      expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(3);
    });
    await user.click(saveButton());
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.puts).toEqual([{ widget: "markets", body: { symbols: ["VOO", "SCHD", "AAPL"] } }]);
    expect(gear("Markets")).toHaveFocus();
  });

  it("the saved value is in the cache after a save, so a reopened dialog shows it without asking again", async () => {
    const calls = backend();
    const user = await openMarkets();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(saveButton());
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    await user.click(gear("Markets"));
    const list = await screen.findByRole("list", { name: "Symbols" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(1);
    expect(calls.gets).toBe(1);
  });

  it("Cancel discards the draft: reopening shows the saved list and nothing was sent", async () => {
    const calls = backend();
    const user = await openMarkets();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(gear("Markets")).toHaveFocus();
    await user.click(gear("Markets"));
    expect(
      within(await screen.findByRole("list", { name: "Symbols" })).getAllByRole("listitem"),
    ).toHaveLength(2);
    expect(calls.puts).toEqual([]);
  });

  it("Esc discards the draft and returns the focus to the gear", async () => {
    const calls = backend();
    const user = await openMarkets();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(gear("Markets")).toHaveFocus();
    expect(calls.puts).toEqual([]);
  });

  it("traps the focus: Tab never leaves the dialog", async () => {
    backend();
    const user = await openMarkets();
    for (let n = 0; n < 14; n += 1) {
      await user.tab();
      expect(dialog().contains(document.activeElement)).toBe(true);
    }
    for (let n = 0; n < 14; n += 1) {
      await user.tab({ shift: true });
      expect(dialog().contains(document.activeElement)).toBe(true);
    }
  });

  it("a refused save shows the server's words inline, keeps the draft and the dialog, and changes no cache", async () => {
    const calls = backend({
      put: () =>
        HttpResponse.json(
          { detail: { message: "invalid settings", error: "invalid symbols" } },
          { status: 422 },
        ),
    });
    const harness = mountMarkets();
    const user = userEvent.setup();
    await user.click(gear("Markets"));
    await screen.findByRole("list", { name: "Symbols" });
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(saveButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The settings were refused (invalid symbols).",
    );
    expect(dialog()).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Symbols" })).getAllByRole("listitem")).toHaveLength(1); // the draft stays
    expect(saveButton()).toBeEnabled(); // and can be retried
    expect(calls.puts).toHaveLength(1);
    const cached = harness.queryClient.getQueryData<{ settings: Record<string, unknown> }>(
      WIDGET_SETTINGS_KEY,
    );
    expect(cached?.settings["markets"]).toEqual(MARKETS); // the cache still holds what is saved
  });

  it("an unreachable backend says so inline", async () => {
    backend({ put: () => HttpResponse.error() });
    const user = await openMarkets();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(saveButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't save the settings: The backend is unreachable.",
    );
  });

  it("shows Saving… while the PUT is in flight and nothing can close the dialog meanwhile", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    backend({
      put: async () => {
        await gate;
        return HttpResponse.json({ symbols: ["VOO"] });
      },
    });
    const user = await openMarkets();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(saveButton());
    expect(await screen.findByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await user.keyboard("{Escape}");
    expect(dialog()).toBeInTheDocument(); // Esc is ignored while saving
    release();
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("a failed save followed by Cancel and a reopen shows no old error", async () => {
    backend({
      put: () =>
        HttpResponse.json(
          { detail: { message: "settings not writable", error: "OSError" } },
          { status: 503 },
        ),
    });
    const user = await openMarkets();
    await user.click(screen.getByRole("button", { name: "Remove SCHD" }));
    await user.click(saveButton());
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't save the settings: settings not writable (OSError).",
    );
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(gear("Markets"));
    await screen.findByRole("list", { name: "Symbols" });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says so when the saved settings cannot be loaded, with a Close button", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({ detail: { message: "internal error", error: "RuntimeError" } }, { status: 500 }),
      ),
    );
    mountMarkets();
    const user = userEvent.setup();
    await user.click(gear("Markets"));
    expect(await screen.findByRole("alert")).toHaveTextContent("internal error");
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says so when the saved settings are not in the shape the widget expects", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({ settings: { markets: { symbols: "VOO" } }, defaults: {} }),
      ),
    );
    mountMarkets();
    const user = userEvent.setup();
    await user.click(gear("Markets"));
    expect(await screen.findByRole("alert")).toHaveTextContent("The saved settings are not readable.");
  });

  it("shows Loading… until the settings arrive", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(`${BASE}/api/widget-settings`, async () => {
        await gate;
        return HttpResponse.json({ settings: { markets: MARKETS }, defaults: {} });
      }),
    );
    mountMarkets();
    const user = userEvent.setup();
    await user.click(gear("Markets"));
    expect(await screen.findByText("Loading…")).toBeInTheDocument();
    release();
    expect(await screen.findByRole("list", { name: "Symbols" })).toBeInTheDocument();
  });
});

describe("the weather location dialog", () => {
  it("picks a place and saves it with the PUT body the backend expects (no station: the server finds it)", async () => {
    const calls = backend();
    server.use(
      http.get(`${BASE}/api/geocode`, () =>
        HttpResponse.json([
          { name: "Paris", admin1: "Île-de-France", country: "France", latitude: 48.85, longitude: 2.35 },
        ]),
      ),
    );
    mountWeather();
    const user = userEvent.setup();
    await user.click(gear("Weather"));
    expect(await screen.findByText("Boston, MA", { selector: "p *, p" })).toBeInTheDocument();
    await user.type(screen.getByRole("combobox", { name: "Location" }), "paris");
    await user.click(await screen.findByRole("option", { name: /Paris/ }));
    await user.click(saveButton());
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(calls.puts).toEqual([
      {
        widget: "weather",
        body: {
          location: { name: "Paris, Île-de-France, France", latitude: 48.85, longitude: 2.35, station: null },
        },
      },
    ]);
  });
});

describe("the dialog: privacy (the location and the symbols are personal)", () => {
  it.each<PrivacyLevel>(["semi", "full"])(
    "at %s the current symbols are hidden until Show values, and the gear name does not leak",
    async (level) => {
      backend();
      mountMarkets(level);
      const user = userEvent.setup();
      await user.click(gear("Markets"));
      const list = await screen.findByRole("list", { name: "Symbols" });
      expect(list.textContent).not.toContain("VOO");
      expect(screen.getByRole("button", { name: "Remove item 1" })).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Show values" }));
      expect(screen.getByRole("button", { name: "Remove VOO" })).toBeInTheDocument();
    },
  );

  it.each<PrivacyLevel>(["semi", "full"])(
    "at %s the current location is hidden until Show values",
    async (level) => {
      backend();
      mountWeather(level);
      const user = userEvent.setup();
      await user.click(gear("Weather"));
      await screen.findByText(/Current location:/);
      expect(dialog().textContent).not.toContain("Boston");
      await user.click(screen.getByRole("button", { name: "Show values" }));
      expect(dialog().textContent).toContain("Boston, MA");
    },
  );

  it("at off nothing is hidden", async () => {
    backend();
    mountWeather("off");
    const user = userEvent.setup();
    await user.click(gear("Weather"));
    await screen.findByText(/Current location:/);
    expect(dialog().textContent).toContain("Boston, MA");
    expect(screen.queryByRole("button", { name: "Show values" })).not.toBeInTheDocument();
  });

  it("the Show state does not outlive the dialog: it is hidden again on the next opening", async () => {
    backend();
    mountWeather("semi");
    const user = userEvent.setup();
    await user.click(gear("Weather"));
    await user.click(await screen.findByRole("button", { name: "Show values" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(gear("Weather"));
    await screen.findByText(/Current location:/);
    expect(dialog().textContent).not.toContain("Boston");
  });

  it("the dialog can be opened at every level", async () => {
    backend();
    for (const level of PRIVACY_LEVELS) {
      mountMarkets(level);
      const user = userEvent.setup();
      await user.click(gear("Markets"));
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
      await user.keyboard("{Escape}");
      await waitFor(() => {
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      });
      document.body.innerHTML = "";
    }
  });
});

describe("saveErrorText", () => {
  it.each([
    [
      new ApiError(422, "invalid settings", "invalid symbols"),
      "The settings were refused (invalid symbols).",
    ],
    [new ApiError(422, "invalid settings", null), "The settings were refused."],
    [
      new ApiError(0, "The backend is unreachable.", "unreachable"),
      "Couldn't save the settings: The backend is unreachable.",
    ],
    [
      new ApiError(503, "settings not writable", "OSError"),
      "Couldn't save the settings: settings not writable (OSError).",
    ],
    [new ApiError(500, "HTTP 500", null), "Couldn't save the settings: HTTP 500."],
    [new Error("boom"), "Couldn't save the settings."],
    ["text", "Couldn't save the settings."],
  ])("%j", (error, text) => {
    expect(saveErrorText(error)).toBe(text);
  });
});
