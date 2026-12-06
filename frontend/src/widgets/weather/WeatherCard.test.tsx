import * as RadixTooltip from "@radix-ui/react-tooltip";
import { render, screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import okFixture from "@/api/__fixtures__/demo/ok.json";
import { createQueryClient, DataProvider } from "@/api/DataProvider";
import type { Weather, WeatherReading } from "@/api/schemas";
import { createStream } from "@/api/stream";
import type { LayoutItem } from "@/layout/schema";
import { locationKey } from "@/lib/locationKey";
import { FakeEventSource } from "@/test/fake-event-source";
import { server } from "@/test/server";
import { CardContext } from "../card";
import { PanelView } from "../Panel";
import type { PrivacyLevel } from "../privacy";
import { makeSource, privateLeaks, TEST_NOW } from "../test-utils";
import definition from "./index";
import { pickReading } from "./Weather";

const BASE = "http://127.0.0.1:8000";
const captured = okFixture.routes["/api/weather"].body as unknown as Weather;
/** The stage 1 payload: the captured body without the per-place map and its bookkeeping. */
const old = Object.fromEntries(
  Object.entries(captured).filter(([name]) => !["locations", "default", "errors", "capped"].includes(name)),
) as unknown as Weather;
const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };
const PARIS = { name: "Paris, France", latitude: 48.85, longitude: 2.35, station: null };
const ROME = { name: "Rome, Italy", latitude: 41.9, longitude: 12.5, station: null };

const reading = (temperature: number, name: string, source = "OPEN_METEO"): WeatherReading => ({
  ...old,
  temperature,
  source,
  location_name: name,
});

/** The new payload: Boston (the top level) and Paris in the map. */
const mapped = (patch: Partial<Weather> = {}): Weather => ({
  ...reading(50, "Boston, MA", "KBOS_METAR"),
  locations: {
    [locationKey(BOSTON.latitude, BOSTON.longitude)]: reading(50, "Boston, MA", "KBOS_METAR"),
    [locationKey(PARIS.latitude, PARIS.longitude)]: reading(65, "Paris, France", "LFPG_METAR"),
  },
  default: locationKey(BOSTON.latitude, BOSTON.longitude),
  errors: {},
  capped: [],
  ...patch,
});

const item = (id: string, location?: Record<string, unknown>): LayoutItem => ({
  id,
  widget: "weather",
  x: 0,
  y: 0,
  w: 3,
  h: 4,
  ...(location === undefined ? {} : { settings: { location } }),
});

function mountCards(
  items: LayoutItem[],
  data: Weather,
  privacy: PrivacyLevel = "off",
  state: "ok" | "stale" = "ok",
  down = false,
) {
  const stream = createStream({
    url: `${BASE}/api/stream`,
    EventSource: FakeEventSource,
    now: () => TEST_NOW,
  });
  return render(
    <DataProvider stream={stream} queryClient={createQueryClient()}>
      <RadixTooltip.Provider>
        {items.map((card) => (
          <CardContext key={card.id} value={{ layoutId: "mine", item: card }}>
            <section aria-label={card.id}>
              <PanelView
                definition={definition}
                source={{
                  ...makeSource({ state, data, error: data.error ?? undefined }),
                  ...(down ? { down: true } : {}),
                }}
                privacy={privacy}
                size={definition.defaultSize}
                now={TEST_NOW}
              />
            </section>
          </CardContext>
        ))}
      </RadixTooltip.Provider>
    </DataProvider>,
  );
}

/** The big temperature of a card, as text ("50"). */
const temperature = (card: string): string | null | undefined =>
  within(screen.getByRole("region", { name: card })).getByText(
    (_, element) => element?.getAttribute("class")?.includes("temp-value") === true,
  ).textContent;

describe("pickReading", () => {
  it("an old payload (no map) is the reading for every card, whatever its place", () => {
    expect(pickReading(old, PARIS)).toEqual({ kind: "reading", reading: old });
    expect(pickReading(old, null)).toEqual({ kind: "reading", reading: old });
  });

  it("a card with no place of its own shows the top level (the default place)", () => {
    const data = mapped();
    expect(pickReading(data, null)).toEqual({ kind: "reading", reading: data });
  });

  it("a card finds its place by key", () => {
    const data = mapped();
    expect(pickReading(data, PARIS)).toEqual({
      kind: "reading",
      reading: data.locations?.[locationKey(PARIS.latitude, PARIS.longitude)],
    });
  });

  it("a place a few metres from the saved one is the same place", () => {
    const near = { ...PARIS, latitude: 48.8501, longitude: 2.3499 };
    expect(pickReading(mapped(), near).kind).toBe("reading");
  });

  it("a place over the cap is 'capped', and one that has no reading yet is 'pending' with its reason", () => {
    const key = locationKey(ROME.latitude, ROME.longitude);
    expect(pickReading(mapped({ capped: [key] }), ROME)).toEqual({ kind: "capped" });
    expect(pickReading(mapped({ errors: { [key]: "HTTP 500" } }), ROME)).toEqual({
      kind: "pending",
      reason: "HTTP 500",
    });
    expect(pickReading(mapped(), ROME)).toEqual({ kind: "pending", reason: null });
  });

  it("capped wins over a stale error entry", () => {
    const key = locationKey(ROME.latitude, ROME.longitude);
    expect(pickReading(mapped({ capped: [key], errors: { [key]: "x" } }), ROME)).toEqual({ kind: "capped" });
  });
});

describe("Weather on cards with their own places", () => {
  it("two cards show two places: each its own temperature and name", () => {
    mountCards([item("w1", BOSTON), item("w2", PARIS)], mapped());
    expect(temperature("w1")).toBe("50");
    expect(temperature("w2")).toBe("65");
    expect(within(screen.getByRole("region", { name: "w1" })).getByText(/Boston, MA/)).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "w2" })).getByText(/Paris, France/)).toBeInTheDocument();
  });

  it("each card's footer names its own station", () => {
    mountCards([item("w1", BOSTON), item("w2", PARIS)], mapped());
    expect(within(screen.getByRole("region", { name: "w1" })).getByText("KBOS")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "w2" })).getByText("LFPG")).toBeInTheDocument();
  });

  it("the header shows the name the card was configured with", () => {
    mountCards([item("w1", { ...PARIS, name: "My Paris" })], mapped());
    expect(within(screen.getByRole("region", { name: "w1" })).getByText(/My Paris/)).toBeInTheDocument();
  });

  it("a place over the backend's cap says 'Not tracked: too many places'", () => {
    const key = locationKey(ROME.latitude, ROME.longitude);
    mountCards([item("w1", BOSTON), item("w2", ROME)], mapped({ capped: [key] }));
    expect(
      within(screen.getByRole("region", { name: "w2" })).getByText("Not tracked: too many places"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("region", { name: "w1" })).queryByText(/Not tracked/),
    ).not.toBeInTheDocument();
  });

  it("a place that is not fetched yet says it is waiting, with the reason when there is one", () => {
    const key = locationKey(ROME.latitude, ROME.longitude);
    mountCards([item("w1", ROME)], mapped({ errors: { [key]: "METAR: HTTP 500; Open-Meteo: down" } }));
    expect(screen.getByText(/Waiting for data \(METAR: HTTP 500; Open-Meteo: down\)/)).toBeInTheDocument();
  });

  it("an old payload still renders for a card with a place of its own", () => {
    mountCards([item("w1", PARIS)], old);
    expect(temperature("w1")).toBe(String(Math.round(old.temperature)));
  });

  it("hides the place and the station at semi and full", () => {
    for (const privacy of ["semi", "full"] as const) {
      const { unmount } = mountCards([item("w1", BOSTON), item("w2", PARIS)], mapped(), privacy);
      expect(privateLeaks(["Boston, MA", "Paris, France", "KBOS", "LFPG"])).toEqual([]);
      unmount();
    }
  });
});

describe("the Stale pill follows the card's own place", () => {
  const stalePlace = (patch: Partial<WeatherReading>): Weather => {
    const base = mapped();
    const key = locationKey(PARIS.latitude, PARIS.longitude);
    const paris = base.locations?.[key];
    if (paris === undefined) throw new Error("fixture");
    // The payload's top level is the first problem of any place: here Paris's, as the backend does.
    return {
      ...base,
      stale: true,
      error: "paris down",
      locations: { ...base.locations, [key]: { ...paris, ...patch } },
    };
  };

  it("one failing place marks only its card Stale, with its own error", () => {
    mountCards(
      [item("w1", BOSTON), item("w2", PARIS)],
      stalePlace({ stale: true, error: "paris down" }),
      "off",
      "stale",
    );
    expect(
      within(screen.getByRole("region", { name: "w1" })).queryByRole("button", { name: /^Stale/ }),
    ).toBeNull();
    expect(
      within(screen.getByRole("region", { name: "w2" })).getByRole("button", {
        name: /^Stale: .*paris down/,
      }),
    ).toBeInTheDocument();
  });

  it("a card with no place of its own keeps the top-level flag (the stage 1 behaviour)", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({
          settings: { weather: { location: BOSTON } },
          defaults: { weather: { location: BOSTON } },
        }),
      ),
    );
    mountCards([item("w0")], stalePlace({ stale: true, error: "paris down" }), "off", "stale");
    expect(
      await within(screen.getByRole("region", { name: "w0" })).findByRole("button", { name: /^Stale/ }),
    ).toBeInTheDocument();
  });

  it("a source that is stale for a reason beyond the places (the stream is down) marks every card", () => {
    mountCards([item("w1", BOSTON), item("w2", PARIS)], { ...mapped(), error: null }, "off", "stale");
    for (const card of ["w1", "w2"])
      expect(
        within(screen.getByRole("region", { name: card })).getByRole("button", { name: /^Stale/ }),
      ).toBeInTheDocument();
  });

  it("a fetch that failed as a whole (no place carries the error) marks every card Stale", () => {
    mountCards(
      [item("w1", BOSTON), item("w2", PARIS)],
      { ...mapped(), stale: true, error: "timeout after 30s" },
      "off",
      "stale",
    );
    for (const card of ["w1", "w2"])
      expect(
        within(screen.getByRole("region", { name: card })).getByRole("button", { name: /^Stale: .*timeout/ }),
      ).toBeInTheDocument();
  });

  it("a dropped stream marks a healthy place Stale even while another place is failing", () => {
    mountCards(
      [item("w1", BOSTON), item("w2", PARIS)],
      stalePlace({ stale: true, error: "paris down" }),
      "off",
      "stale",
      true,
    );
    expect(
      within(screen.getByRole("region", { name: "w1" })).getByRole("button", { name: /^Stale/ }),
    ).toBeInTheDocument();
  });

  it("a place that has no reading yet shows its note and no pill", () => {
    const ROME_ITEM = item("w3", ROME);
    mountCards([ROME_ITEM], stalePlace({ stale: true, error: "paris down" }), "off", "stale");
    const card = within(screen.getByRole("region", { name: "w3" }));
    expect(card.getByText(/Waiting for data/)).toBeInTheDocument();
    expect(card.queryByRole("button", { name: /^Stale/ })).toBeNull();
  });
});

describe("Weather on a card without its own place", () => {
  it("shows the top level (the default place) once the type-level settings are known", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({
          settings: { weather: { location: PARIS } },
          defaults: { weather: { location: BOSTON } },
        }),
      ),
    );
    mountCards([item("w1")], mapped());
    expect(screen.queryByText(/mph/)).not.toBeInTheDocument(); // loading the type-level place: nothing yet
    await waitFor(() => {
      expect(temperature("w1")).toBe("65"); // the type-level place is Paris
    });
  });

  it("falls back to the top-level reading when the settings cannot be read", async () => {
    server.use(http.get(`${BASE}/api/widget-settings`, () => HttpResponse.json({}, { status: 500 })));
    mountCards([item("w1")], mapped());
    await waitFor(() => {
      expect(temperature("w1")).toBe("50");
    });
  });
});
