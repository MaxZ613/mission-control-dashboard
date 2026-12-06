import { useBackend, useSource, useStreamStatus } from "@/api/useSource";
import type { StatusTone } from "@/ui";
import { cacheHealth, SOURCE_INFO } from "./sources";

export interface Connection {
  tone: StatusTone;
  label: string;
}

/**
 * The header's connection pill, from the backend state, the stream and `/api/health`'s per-key caches (most severe
 * first): red when the backend is unreachable; amber when the health check itself fails, when the live stream is down,
 * or when sources are stale or unavailable; muted while the first answer is awaited; green when every source is live.
 * Only the sources the settings list names are counted (a cache key it does not know is ignored).
 */
export function useConnection(): Connection {
  const backend = useBackend();
  const health = useSource("health");
  const stream = useStreamStatus();

  if (backend.state === "down") return { tone: "bad", label: "Backend unreachable" };
  if (health.status === "unavailable" || (health.status === "ok" && health.stale))
    return { tone: "warn", label: "Health check failing" };
  if (health.status === "loading" || health.data === null) return { tone: "muted", label: "Connecting…" };
  if (stream === "down") return { tone: "warn", label: "Live stream down" };

  const { caches } = health.data;
  const states = SOURCE_INFO.filter((info) => info.pill !== false).map((info) =>
    cacheHealth(caches[info.key]),
  );
  const stale = states.filter((state) => state === "stale").length;
  const unavailable = states.filter((state) => state === "unavailable").length;
  const waiting = states.filter((state) => state === "unknown").length;
  if (stale + unavailable > 0) {
    const n = stale + unavailable;
    return {
      tone: "warn",
      label: `${String(n)} source${n === 1 ? "" : "s"} ${stale > 0 ? "stale" : "unavailable"}`,
    };
  }
  if (waiting > 0) return { tone: "muted", label: "Connecting…" };
  return { tone: "ok", label: "All sources live" };
}
