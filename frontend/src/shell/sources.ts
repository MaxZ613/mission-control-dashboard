import type { healthCacheSchema } from "@/api/schemas";
import type { z } from "zod";

export type CacheKey = "weather" | "finance" | "hn" | "news" | "system" | "git";
type HealthCache = z.infer<typeof healthCacheSchema>;

/** The sources the backend serves, as the settings view lists them (plan §2 and the mockup's source list). */
export const SOURCE_INFO: readonly {
  key: CacheKey;
  name: string;
  detail: string;
  interval: string;
  private?: boolean;
  /** false: listed here but not counted by the header's connection pill (a slow repo is not a feed problem). */
  pill?: boolean;
}[] = [
  { key: "weather", name: "Weather", detail: "Open-Meteo / KBOS", interval: "60 s" },
  { key: "finance", name: "Finance", detail: "VOO, SCHD", interval: "60 s", private: true },
  { key: "hn", name: "Hacker News", detail: "top 5 stories", interval: "60 s" },
  { key: "news", name: "World news", detail: "BBC World", interval: "15 min" },
  { key: "system", name: "System", detail: "CPU, memory, disk, network", interval: "1 s" },
  // wi-c (review R-C4): the git card's source
  {
    key: "git",
    name: "Git and projects",
    detail: "approved projects, GitHub CLI",
    interval: "30 s",
    pill: false,
  },
];

export type SourceHealth = "ok" | "stale" | "unavailable" | "unknown";

/** One cache's state from `/api/health`. */
export function cacheHealth(cache: HealthCache | undefined): SourceHealth {
  if (cache === undefined) return "unknown";
  if (!cache.has_data) return cache.error === null ? "unknown" : "unavailable";
  return cache.stale || cache.error !== null ? "stale" : "ok";
}
