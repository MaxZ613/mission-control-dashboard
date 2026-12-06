import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));

export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };

export interface CapturedResponse {
  status: number;
  body: Json;
}
export interface CapturedEvent {
  event: string;
  id: string;
  data: { version: number; available: boolean; body: Json; error: string | null };
}
export interface Capture {
  scenario: string;
  routes: Record<string, CapturedResponse>;
  refresh: Record<string, CapturedResponse>;
  streamEvents: CapturedEvent[];
}

/** What `capture.mjs` recorded from the demo server for `scenario` (`ok`, `stale` or `unavailable`). */
export function loadCapture(scenario: "ok" | "stale" | "unavailable"): Capture {
  return JSON.parse(readFileSync(path.join(here, "demo", `${scenario}.json`), "utf8")) as Capture;
}

export interface Golden {
  steps: { label: string; health: Record<string, unknown>; routes: Record<string, [number, unknown]> }[];
  stream: string[];
}

/** The backend test suite's golden file: weather and finance across an empty cache and four rounds. */
export function loadGolden(): Golden {
  const file = path.resolve(here, "..", "..", "..", "..", "tests", "fixtures", "golden_weather_finance.json");
  return JSON.parse(readFileSync(file, "utf8")) as Golden;
}
