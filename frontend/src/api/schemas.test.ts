import { describe, expect, it } from "vitest";
import type { z } from "zod";
import { loadCapture, loadGolden } from "@/api/__fixtures__/load";
import {
  deadlinesArchiveSchema,
  deadlinesSchema,
  errorBodySchema,
  financeSchema,
  gitSchema,
  healthCacheSchema,
  healthSchema,
  hnSchema,
  newsSchema,
  pipelineLogSchema,
  STREAM_KEYS,
  streamEnvelopeSchema,
  streamSchemas,
  systemSchema,
  tickerSchema,
  weatherSchema,
} from "@/api/schemas";

const SCENARIOS = ["ok", "stale", "unavailable"] as const;

/** Route -> schema, for the routes that answer 200 with a body of their own. */
const ROUTE_SCHEMAS: Record<string, z.ZodType> = {
  "/api/health": healthSchema,
  "/api/weather": weatherSchema,
  "/api/finance": financeSchema,
  "/api/finance/VOO": tickerSchema,
  "/api/finance/SCHD": tickerSchema,
  "/api/hn": hnSchema,
  "/api/news": newsSchema,
  "/api/system": systemSchema,
  "/api/pipeline-log?limit=100": pipelineLogSchema,
  "/api/deadlines": deadlinesSchema,
  "/api/deadlines/archive": deadlinesArchiveSchema,
  "/api/git": gitSchema, // wi-c
};

describe("schemas parse the backend's real bodies", () => {
  for (const scenario of SCENARIOS) {
    describe(`demo scenario ${scenario}`, () => {
      const capture = loadCapture(scenario);

      it("every route body (and every error body) passes its schema", () => {
        for (const [route, response] of Object.entries(capture.routes)) {
          const schema = response.status === 200 ? ROUTE_SCHEMAS[route] : errorBodySchema;
          expect(schema, `no schema for ${route}`).toBeDefined();
          const result = schema?.safeParse(response.body);
          expect(result?.success, `${route}: ${JSON.stringify(result?.error?.issues)}`).toBe(true);
        }
        expect(Object.keys(capture.routes).length).toBeGreaterThanOrEqual(13);
      });

      it("every refresh answer passes its schema (200) or the error shape (503)", () => {
        for (const [route, response] of Object.entries(capture.refresh)) {
          const key = route.split("/")[2] as keyof typeof streamSchemas;
          const schema = response.status === 200 ? streamSchemas[key] : errorBodySchema;
          expect(schema.safeParse(response.body).success, route).toBe(true);
        }
      });

      it("every stream event passes the envelope and, when available, its key's schema", () => {
        const seen = new Set<string>();
        for (const { event, id, data } of capture.streamEvents) {
          const key = event as (typeof STREAM_KEYS)[number];
          seen.add(key);
          expect(streamEnvelopeSchema.safeParse(data).success).toBe(true);
          expect(String(data.version)).toBe(id);
          if (data.available) expect(streamSchemas[key].safeParse(data.body).success, event).toBe(true);
          else expect(data.body).toBeNull();
        }
        expect([...seen].sort()).toEqual([...STREAM_KEYS].sort());
      });
    });
  }

  it("the stale scenario really carries stale bodies, and unavailable really carries 503s", () => {
    expect(loadCapture("stale").routes["/api/weather"]?.body).toMatchObject({ stale: true });
    expect(loadCapture("unavailable").routes["/api/weather"]?.status).toBe(503);
  });

  it("the golden file's health entries, routes and stream events pass", () => {
    const golden = loadGolden();
    expect(golden.steps.map((step) => step.label)).toContain("round 1");
    for (const step of golden.steps) {
      for (const entry of Object.values(step.health))
        expect(healthCacheSchema.safeParse(entry).success).toBe(true);
      for (const [route, [status, body]] of Object.entries(step.routes)) {
        let schema: z.ZodType = errorBodySchema;
        if (status === 200) {
          schema =
            route === "/api/weather"
              ? weatherSchema
              : route === "/api/finance"
                ? financeSchema
                : tickerSchema;
        }
        expect(schema.safeParse(body).success, `${step.label} ${route}`).toBe(true);
      }
    }
    const events = golden.stream.filter((chunk) => chunk.startsWith("event:"));
    expect(events.length).toBeGreaterThan(0);
    for (const chunk of events) {
      const key = /^event: (\w+)/.exec(chunk)?.[1] as keyof typeof streamSchemas;
      const data = JSON.parse(/data: (.*)/.exec(chunk)?.[1] ?? "null") as {
        available: boolean;
        body: unknown;
      };
      expect(streamEnvelopeSchema.safeParse(data).success).toBe(true);
      if (data.available) expect(streamSchemas[key].safeParse(data.body).success, chunk).toBe(true);
    }
  });
});

describe("mutated copies: a removed or retyped field fails, an added field passes", () => {
  const ok = loadCapture("ok").routes;
  const cases = Object.entries(ROUTE_SCHEMAS).map(([route, schema]) => ({
    route,
    schema,
    body: ok[route]?.body as Record<string, unknown>,
  }));

  it("a removed top-level field fails (every route)", () => {
    for (const { route, schema, body } of cases) {
      const field = Object.keys(body)[0] as string;
      const rest = Object.fromEntries(Object.entries(body).filter(([name]) => name !== field));
      expect(schema.safeParse(rest).success, `${route} without ${field}`).toBe(false);
    }
  });

  it("a retyped field fails (every route)", () => {
    for (const { route, schema, body } of cases) {
      const field = Object.keys(body)[0] as string;
      expect(schema.safeParse({ ...body, [field]: { wrong: true } }).success, route).toBe(false);
    }
  });

  it("an added field passes (every route), so a backend that grows never breaks the app", () => {
    for (const { route, schema, body } of cases) {
      expect(schema.safeParse({ ...body, brand_new_field: [1, 2, 3] }).success, route).toBe(true);
    }
  });

  it("nullable fields accept null and nothing else; nested fields and enumerations are checked too", () => {
    const weather = ok["/api/weather"]?.body as Record<string, unknown>;
    expect(weatherSchema.safeParse({ ...weather, weathercode: null }).success).toBe(true);
    expect(weatherSchema.safeParse({ ...weather, weathercode: "2" }).success).toBe(false);
    expect(weatherSchema.safeParse({ ...weather, error: null }).success).toBe(true);
    const finance = ok["/api/finance"]?.body as { tickers: Record<string, Record<string, unknown>> };
    const voo = { ...finance.tickers["VOO"], history_period: "3d" };
    expect(financeSchema.safeParse({ ...finance, tickers: { VOO: voo } }).success).toBe(false);
    const news = ok["/api/news"]?.body as Record<string, unknown>;
    const headline = { title: "t", link: null, published_at: null };
    expect(newsSchema.safeParse({ ...news, headlines: [headline] }).success).toBe(true);
    expect(newsSchema.safeParse({ ...news, headlines: [{ title: "t" }] }).success).toBe(false);
    const deadlines = ok["/api/deadlines"]?.body as { tasks: Record<string, unknown>[] };
    const mystery = { ...deadlines.tasks[0], state: "mystery" };
    expect(deadlinesSchema.safeParse({ ...deadlines, tasks: [mystery] }).success).toBe(false);
  });

  it("an archive entry may be just {raw}", () => {
    expect(
      deadlinesArchiveSchema.safeParse({ entries: [{ raw: "free text" }], file_found: true }).success,
    ).toBe(true);
    expect(deadlinesArchiveSchema.safeParse({ entries: [{ nothing: 1 }], file_found: true }).success).toBe(
      false,
    );
  });
});
