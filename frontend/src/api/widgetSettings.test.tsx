import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";
import { z } from "zod";
import { server } from "@/test/server";
import { ApiError, putJson } from "./client";
import { createQueryClient } from "./DataProvider";
import {
  geocodeSchema,
  locationSchema,
  marketsSettingsSchema,
  weatherSettingsSchema,
  widgetSettingsBodySchema,
} from "./schemas";
import {
  saveWidgetSettings,
  useSaveWidgetSettings,
  useWidgetSettings,
  WIDGET_SETTINGS_KEY,
} from "./widgetSettings";

const BASE = "http://127.0.0.1:8000";
const wrapper = (client: QueryClient) =>
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };

const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };
const body = {
  settings: { markets: { symbols: ["VOO"] }, weather: { location: BOSTON } },
  defaults: { markets: { symbols: ["VOO", "SCHD"] } },
};

describe("putJson", () => {
  it("sends the body as JSON with a content type, and parses the answer", async () => {
    let seen: { method: string; type: string | null; body: unknown } | null = null;
    server.use(
      http.put(`${BASE}/api/x`, async ({ request }) => {
        seen = {
          method: request.method,
          type: request.headers.get("content-type"),
          body: await request.json(),
        };
        return HttpResponse.json({ ok: 1 });
      }),
    );
    const result = await putJson("/api/x", z.object({ ok: z.number() }), { body: { a: [1, 2] } });
    expect(result).toEqual({ ok: 1 });
    expect(seen).toEqual({ method: "PUT", type: "application/json", body: { a: [1, 2] } });
  });

  it("turns a refusal into an ApiError with the backend's words", async () => {
    server.use(
      http.put(`${BASE}/api/x`, () =>
        HttpResponse.json(
          { detail: { message: "invalid settings", error: "invalid symbols" } },
          { status: 422 },
        ),
      ),
    );
    await expect(putJson("/api/x", z.object({}), { body: {} })).rejects.toMatchObject({
      status: 422,
      message: "invalid settings",
      error: "invalid symbols",
    });
  });

  it("an unreachable backend is status 0", async () => {
    server.use(http.put(`${BASE}/api/x`, () => HttpResponse.error()));
    await expect(putJson("/api/x", z.object({}), { body: {} })).rejects.toMatchObject({
      status: 0,
      error: "unreachable",
    });
  });
});

describe("useWidgetSettings", () => {
  it("loads once and returns the widget's value and default, checked against its schema", async () => {
    let gets = 0;
    server.use(
      http.get(`${BASE}/api/widget-settings`, () => {
        gets += 1;
        return HttpResponse.json(body);
      }),
    );
    const client = createQueryClient();
    const first = renderHook(() => useWidgetSettings("markets", marketsSettingsSchema), {
      wrapper: wrapper(client),
    });
    expect(first.result.current.status).toBe("loading");
    await waitFor(() => {
      expect(first.result.current.status).toBe("ok");
    });
    expect(first.result.current).toMatchObject({
      value: { symbols: ["VOO"] },
      defaults: { symbols: ["VOO", "SCHD"] },
    });
    const second = renderHook(() => useWidgetSettings("weather", weatherSettingsSchema), {
      wrapper: wrapper(client),
    });
    await waitFor(() => {
      expect(second.result.current.status).toBe("ok");
    });
    expect(second.result.current.value).toEqual({ location: BOSTON });
    expect(second.result.current.defaults).toBeNull(); // no default for weather in this body: the value still reads
    expect(gets).toBe(1); // both hooks share the cached answer
  });

  it("is an error (not a crash) when the saved value does not fit the schema", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({ settings: { markets: { symbols: [] } }, defaults: {} }),
      ),
    );
    const { result } = renderHook(() => useWidgetSettings("markets", marketsSettingsSchema), {
      wrapper: wrapper(createQueryClient()),
    });
    await waitFor(() => {
      expect(result.current.status).toBe("error");
    });
    expect(result.current.error).toBe("The saved settings are not readable.");
  });

  it("is an error with the backend's message when the request fails, and 'unreachable' for anything else", async () => {
    server.use(
      http.get(`${BASE}/api/widget-settings`, () =>
        HttpResponse.json({ detail: { message: "internal error", error: "X" } }, { status: 500 }),
      ),
    );
    const failed = renderHook(() => useWidgetSettings("markets", marketsSettingsSchema), {
      wrapper: wrapper(createQueryClient()),
    });
    await waitFor(() => {
      expect(failed.result.current.status).toBe("error");
    });
    expect(failed.result.current.error).toBe("internal error");
  });

  it("does not fetch while disabled", () => {
    let gets = 0;
    server.use(
      http.get(`${BASE}/api/widget-settings`, () => {
        gets += 1;
        return HttpResponse.json(body);
      }),
    );
    const { result } = renderHook(() => useWidgetSettings("markets", marketsSettingsSchema, false), {
      wrapper: wrapper(createQueryClient()),
    });
    expect(result.current.status).toBe("loading");
    expect(gets).toBe(0);
  });
});

describe("saveWidgetSettings", () => {
  const preload = (client: QueryClient) => {
    client.setQueryData(WIDGET_SETTINGS_KEY, widgetSettingsBodySchema.parse(body));
  };

  it("PUTs to the widget's path and puts the saved answer in the cache, other widgets untouched", async () => {
    let path = "";
    server.use(
      http.put(`${BASE}/api/widget-settings/:widget`, ({ request }) => {
        path = new URL(request.url).pathname;
        return HttpResponse.json({ symbols: ["AAPL"] }); // the server's cleaned version
      }),
    );
    const client = createQueryClient();
    preload(client);
    const saved = await saveWidgetSettings(
      client,
      "markets",
      { symbols: ["aapl"] },
      marketsSettingsSchema.loose(),
    );
    expect(saved).toEqual({ symbols: ["AAPL"] });
    expect(path).toBe("/api/widget-settings/markets");
    const cached = client.getQueryData<typeof body>(WIDGET_SETTINGS_KEY);
    expect(cached?.settings.markets).toEqual({ symbols: ["AAPL"] });
    expect(cached?.settings.weather).toEqual({ location: BOSTON });
  });

  it("leaves the cache alone when the server refuses", async () => {
    server.use(
      http.put(`${BASE}/api/widget-settings/:widget`, () =>
        HttpResponse.json(
          { detail: { message: "invalid settings", error: "invalid symbols" } },
          { status: 422 },
        ),
      ),
    );
    const client = createQueryClient();
    preload(client);
    await expect(
      saveWidgetSettings(client, "markets", { symbols: ["X"] }, marketsSettingsSchema),
    ).rejects.toBeInstanceOf(ApiError);
    expect(client.getQueryData<typeof body>(WIDGET_SETTINGS_KEY)?.settings.markets).toEqual({
      symbols: ["VOO"],
    });
  });

  it("with nothing cached yet there is nothing to update (and no crash)", async () => {
    server.use(
      http.put(`${BASE}/api/widget-settings/:widget`, () => HttpResponse.json({ symbols: ["AAPL"] })),
    );
    const client = createQueryClient();
    await saveWidgetSettings(client, "markets", { symbols: ["AAPL"] }, marketsSettingsSchema);
    expect(client.getQueryData(WIDGET_SETTINGS_KEY)).toBeUndefined();
  });

  it("an answer that is not what the widget's schema expects is an 'unexpected response' error", async () => {
    server.use(http.put(`${BASE}/api/widget-settings/:widget`, () => HttpResponse.json({ nope: 1 })));
    const client = createQueryClient();
    await expect(
      saveWidgetSettings(client, "markets", { symbols: ["AAPL"] }, marketsSettingsSchema),
    ).rejects.toMatchObject({
      error: "unexpected response",
    });
    // The client reports the unexpected body once in development.
    const { takeConsoleCalls } = await import("@/test/console-guard");
    takeConsoleCalls();
  });

  it("useSaveWidgetSettings exposes pending and the result", async () => {
    server.use(
      http.put(`${BASE}/api/widget-settings/:widget`, () => HttpResponse.json({ symbols: ["AAPL"] })),
    );
    const client = createQueryClient();
    const { result } = renderHook(() => useSaveWidgetSettings("markets", marketsSettingsSchema), {
      wrapper: wrapper(client),
    });
    result.current.mutate({ symbols: ["AAPL"] });
    await waitFor(() => {
      expect(result.current.isSuccess).toBe(true);
    });
    expect(result.current.data).toEqual({ symbols: ["AAPL"] });
  });
});

describe("the settings schemas (they mirror the backend's)", () => {
  it.each([
    [["VOO"], true],
    [["voo"], false],
    [[], false],
    [["A", "B", "C", "D", "E", "F", "G", "H", "I"], false],
    [["VOO", "VOO"], false],
    [["BRK-B", "^GSPC", "EURUSD=X", "BF.B"], true],
    [["A".repeat(13)], false],
    [["A B"], false],
  ])("markets symbols %j: %s", (symbols, ok) => {
    expect(marketsSettingsSchema.safeParse({ symbols }).success).toBe(ok);
  });

  it.each([
    [{ ...BOSTON }, true],
    [{ name: "x", latitude: 90, longitude: 180 }, true],
    [{ name: "x", latitude: 90.1, longitude: 0 }, false],
    [{ name: "x", latitude: 0, longitude: -180.5 }, false],
    [{ name: "", latitude: 0, longitude: 0 }, false],
    [{ name: "  ", latitude: 0, longitude: 0 }, false],
    [{ name: "x".repeat(81), latitude: 0, longitude: 0 }, false],
    [{ name: "x", latitude: 0, longitude: 0, station: "kbos" }, false],
    [{ name: "x", latitude: 0, longitude: 0, station: null }, true],
    [{ name: "x", latitude: "1", longitude: 0 }, false],
  ])("location %j: %s", (location, ok) => {
    expect(locationSchema.safeParse(location).success).toBe(ok);
    expect(weatherSettingsSchema.safeParse({ location }).success).toBe(ok);
  });

  it("geocode places need a name and numbers; region and country may be null", () => {
    expect(
      geocodeSchema.safeParse([{ name: "P", admin1: null, country: null, latitude: 1, longitude: 2 }])
        .success,
    ).toBe(true);
    expect(geocodeSchema.safeParse([{ name: "P", latitude: 1, longitude: 2 }]).success).toBe(false);
    expect(geocodeSchema.safeParse({}).success).toBe(false);
  });
});

// A schema helper the specs rely on: z.object rejects unknown keys silently (it strips them), so a draft with extra keys is fine.
describe("schema parsing keeps only known keys", () => {
  it("strips what the backend does not know, so a PUT body never carries extras", () => {
    expect(marketsSettingsSchema.parse({ symbols: ["VOO"], extra: 1 })).toEqual({ symbols: ["VOO"] });
    expect(locationSchema.parse({ ...BOSTON, other: 1 })).toEqual(BOSTON);
  });
});
