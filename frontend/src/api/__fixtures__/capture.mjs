/* global fetch, AbortController, TextDecoder */
// Captures the demo server's real bodies for the schema tests: `node src/api/__fixtures__/capture.mjs [ok stale unavailable]`.
// For each scenario it starts tools/demo_server.py on a free port, fetches every route (the error bodies too) and three
// stream snapshots, and writes demo/<scenario>.json. The unit tests parse those files offline. Takes about 40 s.
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { startDemo } from "./demo-process.mjs";

const outDir = path.join(path.dirname(fileURLToPath(import.meta.url)), "demo");
const GETS = [
  "/api/health",
  "/api/weather",
  "/api/finance",
  "/api/finance/VOO",
  "/api/finance/SCHD",
  "/api/hn",
  "/api/news",
  "/api/system",
  "/api/git", // wi-c
  "/api/pipeline-log?limit=100",
  "/api/deadlines",
  "/api/deadlines/archive",
  "/api/finance/NOPE", // 404 in the error shape
  "/api/pipeline-log?limit=x", // 422 in the error shape
];
const REFRESH = ["weather", "finance", "hn", "news", "git"]; // wi-c: git
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function fetchRoute(base, route, method = "GET") {
  const response = await fetch(base + route, { method });
  return { status: response.status, body: await response.json() };
}

/** Reads /api/stream until `until(events)` holds; returns the parsed events `{event, id, data}`. */
async function readStream(base, until, timeoutMs = 20_000) {
  const controller = new AbortController();
  const timer = setTimeout(() => {
    controller.abort();
  }, timeoutMs);
  const events = [];
  try {
    const response = await fetch(`${base}/api/stream`, { signal: controller.signal });
    const decoder = new TextDecoder();
    let buffer = "";
    for await (const chunk of response.body) {
      buffer += decoder.decode(chunk, { stream: true });
      let split;
      while ((split = buffer.indexOf("\n\n")) !== -1) {
        const block = buffer.slice(0, split);
        buffer = buffer.slice(split + 2);
        const fields = Object.fromEntries(
          block.split("\n").flatMap((line) => {
            const colon = line.indexOf(":");
            return colon > 0 ? [[line.slice(0, colon), line.slice(colon + 1).trim()]] : [];
          }),
        );
        if (fields.event !== undefined)
          events.push({ event: fields.event, id: fields.id, data: JSON.parse(fields.data) });
      }
      if (until(events)) break;
    }
  } finally {
    clearTimeout(timer);
    controller.abort();
  }
  return events;
}

const KEYS = ["weather", "finance", "hn", "news", "system", "git"]; // wi-c: git

async function capture(scenario) {
  const demo = await startDemo({ scenario });
  try {
    const routes = {};
    const refresh = {};
    if (scenario === "stale") {
      // Every source succeeds once, then fails: force the failure of the four refreshable keys and wait for the others.
      for (let i = 0; i < 40; i += 1) {
        for (const key of REFRESH) await fetchRoute(demo.base, `/api/${key}/refresh`, "POST");
        const { body } = await fetchRoute(demo.base, "/api/health");
        if (KEYS.every((key) => body.caches[key].stale)) break;
        await sleep(1000);
      }
    } else {
      await sleep(scenario === "unavailable" ? 1500 : 2500);
    }
    for (const route of GETS) routes[route] = await fetchRoute(demo.base, route);
    for (const key of REFRESH)
      refresh[`/api/${key}/refresh`] = await fetchRoute(demo.base, `/api/${key}/refresh`, "POST");

    const streamEvents = [];
    for (let snapshot = 0; snapshot < 3; snapshot += 1) {
      if (snapshot > 0) await sleep(5500);
      streamEvents.push(
        ...(await readStream(demo.base, (events) => KEYS.every((k) => events.some((e) => e.event === k)))),
      );
    }
    return { scenario, routes, refresh, streamEvents };
  } finally {
    await demo.stop();
  }
}

const wanted = process.argv.slice(2);
const scenarios = wanted.length > 0 ? wanted : ["ok", "stale", "unavailable"];
mkdirSync(outDir, { recursive: true });
try {
  const results = await Promise.all(scenarios.map(capture));
  for (const result of results) {
    const file = path.join(outDir, `${result.scenario}.json`);
    writeFileSync(file, JSON.stringify(result, null, 2) + "\n", "utf8");
    console.log(
      `${result.scenario}: ${String(Object.keys(result.routes).length)} routes, ${String(result.streamEvents.length)} events -> ${file}`,
    );
  }
} catch (error) {
  console.error(error);
  process.exitCode = 1;
}
