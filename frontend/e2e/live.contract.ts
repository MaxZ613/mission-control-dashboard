import http from "node:http";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { pidAlive, startDemo, type DemoProcess } from "@/api/__fixtures__/demo-process.mjs";
import { projectsSchema } from "@/api/projects";
import {
  deadlinesArchiveSchema,
  deadlinesSchema,
  errorBodySchema,
  financeSchema,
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
import type { z } from "zod";

/**
 * Live contract test: the real demo server (tools/demo_server.py, scenario ok) on a free port. Run with
 * `pnpm contract`; it is not in `verify` because it starts a process.
 */
const ROUTES: [string, z.ZodType][] = [
  ["/api/health", healthSchema],
  ["/api/weather", weatherSchema],
  ["/api/finance", financeSchema],
  ["/api/finance/VOO", tickerSchema],
  ["/api/finance/SCHD", tickerSchema],
  ["/api/hn", hnSchema],
  ["/api/news", newsSchema],
  ["/api/system", systemSchema],
  ["/api/pipeline-log?limit=100", pipelineLogSchema],
  ["/api/deadlines", deadlinesSchema],
  ["/api/deadlines/archive", deadlinesArchiveSchema],
  ["/api/projects", projectsSchema], // P0: the demo's two temp repos (made at start)
];

let demo: DemoProcess;
let devPort: number;
let pid: number;

beforeAll(async () => {
  devPort = 5999; // any port: it only has to be the one the demo server is told to allow
  demo = await startDemo({ scenario: "ok", devPort });
  pid = demo.pid;
  // The refreshers run at t=0, but give the first round a moment so every cached route has data.
  for (let attempt = 0; attempt < 50; attempt += 1) {
    const health = (await (await fetch(`${demo.base}/api/health`)).json()) as {
      caches: Record<string, { has_data: boolean }>;
    };
    if (Object.values(health.caches).every((cache) => cache.has_data)) return;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error("the demo server never filled its caches");
});

afterAll(async () => {
  const graceful = await demo.stop();
  expect(graceful, "the demo server should exit by itself when its stdin closes").toBe(true);
  expect(pidAlive(pid), "no process of the demo server may be left").toBe(false);
});

describe("live contract against the demo server", () => {
  it("every route answers 200 with a body that passes its schema", async () => {
    for (const [route, schema] of ROUTES) {
      const response = await fetch(`${demo.base}${route}`);
      expect(response.status, route).toBe(200);
      const result = schema.safeParse(await response.json());
      expect(result.success, `${route}: ${JSON.stringify(result.error?.issues)}`).toBe(true);
    }
  });

  it("the projects list (P0) names the demo's two repos, ids and names only", async () => {
    const body = projectsSchema.parse(await (await fetch(`${demo.base}/api/projects`)).json());
    expect(body).toMatchObject({ source: "launch-repos", available: true, reason: null });
    expect(body.projects.map((project) => project.name)).toEqual([
      "Mission Control (demo)",
      "Website (demo)",
    ]);
  });

  it("the error shapes (404 and 422) pass the error schema", async () => {
    for (const route of ["/api/finance/ZZNOPE", "/api/pipeline-log?limit=x", "/api/nothing-here"]) {
      const response = await fetch(`${demo.base}${route}`);
      expect(response.status).toBeGreaterThanOrEqual(400);
      expect(errorBodySchema.safeParse(await response.json()).success, route).toBe(true);
    }
  });

  it("every refresh route answers with its key's schema", async () => {
    for (const key of ["weather", "finance", "hn", "news"] as const) {
      const response = await fetch(`${demo.base}/api/${key}/refresh`, { method: "POST" });
      expect(response.status, key).toBe(200);
      expect(streamSchemas[key].safeParse(await response.json()).success, key).toBe(true);
    }
  });

  it("/api/stream delivers one valid event per key (parsed by hand from the event text)", async () => {
    const controller = new AbortController();
    const response = await fetch(`${demo.base}/api/stream`, { signal: controller.signal });
    expect(response.headers.get("content-type")).toContain("text/event-stream");
    const decoder = new TextDecoder();
    const seen = new Map<string, { id: string; data: unknown }>();
    let buffer = "";
    let sawRetry = false;
    const reader = response.body?.getReader();
    expect(reader).toBeDefined();
    while (reader !== undefined && seen.size < STREAM_KEYS.length) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let split: number;
      while ((split = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, split);
        buffer = buffer.slice(split + 2);
        if (block.startsWith("retry:")) sawRetry = true;
        const fields = new Map<string, string>();
        for (const line of block.split("\n")) {
          const colon = line.indexOf(":");
          if (colon > 0) fields.set(line.slice(0, colon), line.slice(colon + 1).trim());
        }
        const name = fields.get("event");
        if (name !== undefined)
          seen.set(name, { id: fields.get("id") ?? "", data: JSON.parse(fields.get("data") ?? "null") });
      }
    }
    controller.abort();
    expect(sawRetry).toBe(true);
    expect([...seen.keys()].sort()).toEqual([...STREAM_KEYS].sort());
    for (const key of STREAM_KEYS) {
      const { id, data } = seen.get(key) ?? { id: "", data: null };
      const envelope = streamEnvelopeSchema.parse(data);
      expect(String(envelope.version), key).toBe(id);
      expect(envelope.available, key).toBe(true);
      expect(streamSchemas[key].safeParse(envelope.body).success, key).toBe(true);
    }
  });

  it("an Origin on the dev-origin list passes with CORS headers; an unlisted one is refused", async () => {
    const request = (origin: string) =>
      new Promise<http.IncomingMessage>((resolve, reject) => {
        http
          .get(`${demo.base}/api/health`, { headers: { Origin: origin } }, (response) => {
            response.resume();
            resolve(response);
          })
          .on("error", reject);
      });
    const allowed = await request(`http://localhost:${String(devPort)}`);
    expect(allowed.statusCode).toBe(200);
    expect(allowed.headers["access-control-allow-origin"]).toBe(`http://localhost:${String(devPort)}`);
    const refused = await request("http://evil.example");
    expect(refused.statusCode).toBe(403);
  });
});
