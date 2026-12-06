import { describe, expect, it } from "vitest";
import okFixture from "@/api/__fixtures__/demo/ok.json";
import { parseOwnSettings } from "@/widgets/settings/values";
import { financeSchema, marketsSettingsSchema, weatherSchema, weatherSettingsSchema } from "./schemas";

const reading = {
  temperature: 50,
  windspeed: 5,
  condition_text: "CLEAR",
  weathercode: null,
  source: "OPEN_METEO",
  location_name: "Somewhere",
  fetched_at: "2026-11-15T12:00:00Z",
  stale: false,
  error: null,
};

describe("the weather payload (G5): a per-place map on top of the stage 1 shape", () => {
  it("still accepts the stage 1 shape (no map, no default, no errors, no capped)", () => {
    expect(weatherSchema.safeParse(reading).success).toBe(true); // `reading` has none of the G5 keys
  });

  it("accepts the map with a default key, per-place errors and the capped keys", () => {
    const parsed = weatherSchema.safeParse({
      ...reading,
      locations: { "4237_-7111": reading },
      default: "4237_-7111",
      errors: { "1_2": "HTTP 500" },
      capped: ["3_4"],
    });
    expect(parsed.success).toBe(true);
    expect(parsed.data?.locations?.["4237_-7111"]?.temperature).toBe(50);
  });

  it("rejects a place reading that is not a reading", () => {
    expect(
      weatherSchema.safeParse({ ...reading, locations: { "1_2": { temperature: "hot" } } }).success,
    ).toBe(false);
  });

  it("the captured demo payload (the contract fixture) carries the map", () => {
    const body = weatherSchema.parse(okFixture.routes["/api/weather"].body);
    expect(Object.keys(body.locations ?? {})).toHaveLength(1);
    expect(body.default).toBe(Object.keys(body.locations ?? {})[0]);
  });
});

describe("the finance payload (G5): capped", () => {
  const tickers = okFixture.routes["/api/finance"].body.tickers;

  it("capped is optional (a payload from before it existed is valid)", () => {
    expect(
      financeSchema.safeParse({ tickers, unavailable: {}, fetched_at: "x", stale: false, error: null })
        .success,
    ).toBe(true);
  });

  it("capped is a list of symbols", () => {
    const parsed = financeSchema.safeParse({
      tickers,
      unavailable: {},
      capped: ["A"],
      fetched_at: "x",
      stale: false,
      error: null,
    });
    expect(parsed.success && parsed.data.capped).toEqual(["A"]);
    expect(
      financeSchema.safeParse({
        tickers,
        unavailable: {},
        capped: "A",
        fetched_at: "x",
        stale: false,
        error: null,
      }).success,
    ).toBe(false);
  });

  it("the captured demo payload carries an empty capped list", () => {
    expect(financeSchema.parse(okFixture.routes["/api/finance"].body).capped).toEqual([]);
  });
});

describe("a card's own settings are read the way the backend reads them (no extra keys)", () => {
  it("a settings object with an extra key does not count as the card's own", () => {
    expect(parseOwnSettings(marketsSettingsSchema, { symbols: ["AAPL"] }).success).toBe(true);
    expect(parseOwnSettings(marketsSettingsSchema, { symbols: ["AAPL"], x: 1 }).success).toBe(false);
    const location = { name: "X", latitude: 1, longitude: 2 };
    expect(parseOwnSettings(weatherSettingsSchema, { location }).success).toBe(true);
    expect(parseOwnSettings(weatherSettingsSchema, { location, extra: true }).success).toBe(false);
    expect(parseOwnSettings(weatherSettingsSchema, { location: 5 }).success).toBe(false);
    expect(parseOwnSettings(weatherSettingsSchema, "x").success).toBe(false);
  });
});
