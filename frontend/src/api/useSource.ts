import {
  skipToken,
  useMutation,
  useQuery,
  useQueryClient,
  type Query,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { z } from "zod";
import {
  AGENTS_KEYS,
  AGENTS_ROUTES,
  AGENTS_RUN_KEY,
  agentsPath,
  fetchAgents,
  LAUNCHES_KEY,
  openAgentsNotices,
  signedRequest,
  type AgentsAttention,
  type AgentsBodies,
  type AgentsKey,
  type AgentsLive,
} from "@/api/agents";
import { holdSteady } from "@/api/steadyLive";
import { countDiag } from "@/api/agentsDiag";
import { useRebase } from "@/api/AppData";
import { restartBackend } from "@/api/backend";
import { ApiError, getJson, postJson } from "@/api/client";
import { useStream } from "@/api/DataProvider";
import { codeRestarter, type CodeRestarter } from "@/api/rebase";
import {
  deadlinesSchema,
  healthSchema,
  pipelineLogSchema,
  stageProgressSchema,
  streamSchemas,
  testHealthSchema,
  type Deadlines,
  type Health,
  type PipelineLog,
  type StageProgress,
  type TestHealth,
  type StreamBodies,
  type StreamKey,
} from "@/api/schemas";
import type { StreamEntry, StreamStatus } from "@/api/stream";
import { useSettings } from "@/settings";
import type { PrivacyLevel } from "@/widgets/privacy";

/** The polled routes (plan §6): computed per request from files, so not cached or streamed by the backend. */
export const POLLED = {
  deadlines: {
    path: "/api/deadlines",
    schema: deadlinesSchema,
    intervalMs: 1000,
    time: (body: Deadlines): string | null => body.generated_at,
    error: (): string | null => null,
  },
  "pipeline-log": {
    path: "/api/pipeline-log?limit=100",
    schema: pipelineLogSchema,
    intervalMs: 1000,
    time: (body: PipelineLog): string | null => body.read_at,
    error: (body: PipelineLog): string | null => body.error,
  },
  health: {
    path: "/api/health",
    schema: healthSchema,
    intervalMs: 5000,
    time: (): string | null => null,
    error: (): string | null => null,
  },
  // wi-e (W4): the backend caches it for 60 s, so a faster poll would only repeat it
  "stage-progress": {
    path: "/api/stage-progress",
    schema: stageProgressSchema,
    intervalMs: 60_000,
    time: (body: StageProgress): string | null => body.generated_at,
    error: (): string | null => null,
  },
  // wi-d: each project's test-run record (the backend caches it 15 s)
  "test-health": {
    path: "/api/test-health",
    schema: testHealthSchema,
    intervalMs: 15_000,
    time: (body: TestHealth): string | null => body.generated_at,
    error: (): string | null => null,
  },
} as const;

export type PolledKey = keyof typeof POLLED;
export type SourceKey = StreamKey | PolledKey | AgentsKey;

export interface SourceBodies extends StreamBodies, AgentsBodies {
  deadlines: Deadlines;
  "pipeline-log": PipelineLog;
  health: Health;
  "stage-progress": StageProgress; // wi-e
  "test-health": TestHealth; // wi-d
}

export interface Source<T> {
  /** `loading`: no answer yet. `unavailable`: no data and an error. `ok`: there is data (maybe stale). */
  status: "loading" | "unavailable" | "ok";
  data: T | null;
  /** The data is older than the backend wanted: the last attempt failed. */
  stale: boolean;
  /** Why: the backend's `detail.error`, `unreachable`, `timeout`, `unexpected response` or the body's own `error`. */
  error: string | null;
  /** The backend's time for the data (`fetched_at`, `generated_at`, `read_at`); null when the body has none. */
  fetchedAt: string | null;
  /** The client's clock (ms since the epoch) when the data arrived: the base for countdowns. */
  receivedAt: number | null;
  /** The stream's per-key version; null for polled keys. Handy for debugging. */
  version: number | null;
  /** True while the stream is cut and this value is only the last one held (set for streamed keys). */
  down?: boolean;
  /** wi-m: an agents answer's warm-up when it is not "ready": "loading" (status loading, no data: the server has not
   * read its store to the head yet) or "late" (data, with the "still catching up" note). Absent otherwise. */
  warmup?: "loading" | "late";
}

/** wi-m (second review R-M-2): marks an agents answer kept across a server's re-warm (see the agents queryFn). Not a
 * field any server sends (a body is parsed by its schema before this is added). */
const HELD = "__wiMHeld";

/** wi-m: an agents answer's warm-up field (undefined for an answer that has none). */
const warmupOf = (body: unknown): unknown =>
  typeof body === "object" && body !== null ? (body as { warmup?: unknown }).warmup : undefined;

/** 5.2 CR: the health answer with its `server_code` ("stale": the collector restarted on newer code than the backend
 * loaded). Read here rather than in agents.ts's schema (another step owns it); the extra field rides on the same poll. */
const healthWithCodeSchema = AGENTS_ROUTES["agents-health"].schema.extend({
  server_code: z.enum(["current", "stale"]).optional(),
});

/**
 * 5.2 CR: one agents answer. The health answer is read with its `server_code`, and "stale" asks `restarter` to restart
 * the sidecar and move the app to it (`deps`); every other key is `fetchAgents` as before. No extra request either way.
 */
export async function fetchAgentsAnswer(
  key: AgentsKey,
  privacy: PrivacyLevel,
  signal: AbortSignal | undefined,
  restart: {
    restarter: Pick<CodeRestarter, "request">;
    rebase: (url: string) => void;
    restartBackend: () => Promise<string>;
  },
): Promise<unknown> {
  if (key !== "agents-health") return fetchAgents(key, privacy, signal);
  const body = await signedRequest(
    "GET",
    agentsPath(key, privacy),
    healthWithCodeSchema,
    signal === undefined ? {} : { signal },
  );
  if (body.server_code === "stale")
    void restart.restarter.request({ restart: restart.restartBackend, rebase: restart.rebase });
  return body;
}

const isPolled = (key: SourceKey): key is PolledKey => key in POLLED;
const isAgents = (key: SourceKey): key is AgentsKey => (AGENTS_KEYS as readonly string[]).includes(key);

/* The agents change notices: one connection while any agents source is mounted (ref-counted per query client); a notice
 * refetches the agents queries at once instead of waiting for their polls (noticeRefetcher). */
const notices = new WeakMap<QueryClient, { users: number; stop: () => void }>();

function useAgentsNotices(enabled: boolean): void {
  const client = useQueryClient();
  useEffect(() => {
    if (!enabled) return undefined;
    let entry = notices.get(client);
    if (entry === undefined) {
      const refetcher = noticeRefetcher(client);
      const stopNotices = openAgentsNotices({ onNotice: refetcher.notice });
      const stop = () => {
        stopNotices();
        refetcher.stop();
      };
      entry = { users: 0, stop };
      notices.set(client, entry);
    }
    entry.users += 1;
    const held = entry;
    return () => {
      held.users -= 1;
      if (held.users === 0) {
        held.stop();
        notices.delete(client);
      }
    };
  }, [client, enabled]);
}

function isAgentsQuery(head: unknown): boolean {
  // B6a: a run's detail (the Agents page) is agents data too; B7: so are the launched runs
  return (
    typeof head === "string" &&
    ((AGENTS_KEYS as readonly string[]).includes(head) || head === AGENTS_RUN_KEY || head === LAUNCHES_KEY)
  );
}

/** S4-perf F3: the agents query a notice never refetches (it keeps its own poll). */
export const NOTICE_SKIPPED = "agents-health";
/** S4-perf F3: the agents queries a notice refetches at most once per NOTICE_THROTTLE_MS (with a trailing one). */
export const NOTICE_THROTTLED = ["agents-usage", "agents-projects"] as const;
export const NOTICE_THROTTLE_MS = 10_000;

/**
 * HC-lag: what a change notice does. Every agents query is refetched (S4-perf: except health, and usage and projects at
 * most once per NOTICE_THROTTLE_MS), but a fetch already on its way is never cancelled:
 * that query is refetched once more as soon as it ends (however many notices came meanwhile). `invalidateQueries`
 * cancels a running fetch and starts again, so while the store changed every second (a working agent) and a fetch took
 * longer than a second, each notice aborted the fetch before it, and no answer arrived until the writes stopped: the run
 * showed only when it was over, and only the 15 s polls that fell into a quiet moment got through. Here an answer comes
 * at least once per fetch time, and every notice is followed by a fetch that started after it.
 */
export function noticeRefetcher(client: QueryClient): { notice: () => void; stop: () => void } {
  const cache = client.getQueryCache();
  const behind = new Set<string>(); // the hashes of queries owed one more fetch when the running one ends
  const lastAt = new Map<string, number>(); // S4-perf: a throttled query's last notice refetch (ms)
  const trailing = new Map<string, ReturnType<typeof setTimeout>>(); // its owed refetch at the end of the window
  const refetch = (queryKey: QueryKey, active: boolean) => {
    if (active) countDiag("refetches"); // an inactive query is only marked stale: no request to count
    void client.invalidateQueries({ queryKey, exact: true }, { cancelRefetch: false });
  };
  const kick = (query: Query) => {
    if (query.state.fetchStatus === "idle") {
      refetch(query.queryKey, query.isActive());
    } else if (!behind.has(query.queryHash)) {
      countDiag("deferred");
      behind.add(query.queryHash);
    }
  };
  // S4-perf F3: what one notice does to one query. Health keeps its own 10 s poll: nothing a notice signals changes it.
  // Usage and projects (the grid's widget, Settings) are heavy on the backend and change slowly: at most one notice
  // refetch per NOTICE_THROTTLE_MS each, and a notice inside the window owes one at its end, so the last change lands.
  const onNotice = (query: Query) => {
    const head = query.queryKey[0];
    if (head === NOTICE_SKIPPED) return;
    if (!(NOTICE_THROTTLED as readonly unknown[]).includes(head) || !query.isActive()) {
      kick(query);
      return;
    }
    const hash = query.queryHash;
    if (trailing.has(hash)) return; // already owed at the end of this window
    const wait = (lastAt.get(hash) ?? -Infinity) + NOTICE_THROTTLE_MS - Date.now();
    if (wait <= 0) {
      lastAt.set(hash, Date.now());
      kick(query);
      return;
    }
    trailing.set(
      hash,
      setTimeout(() => {
        trailing.delete(hash);
        lastAt.set(hash, Date.now());
        const current = cache.get(hash);
        if (current !== undefined) kick(current);
      }, wait),
    );
  };
  const unsubscribe = cache.subscribe((event) => {
    const { query } = event;
    if (event.type === "removed") {
      clearTimeout(trailing.get(query.queryHash));
      trailing.delete(query.queryHash);
      lastAt.delete(query.queryHash);
    }
    if (!behind.has(query.queryHash)) return;
    if (event.type === "removed") {
      behind.delete(query.queryHash);
    } else if (query.state.fetchStatus === "idle") {
      behind.delete(query.queryHash);
      refetch(query.queryKey as QueryKey, query.isActive());
    }
  });
  return {
    notice: () => {
      for (const query of cache.findAll({ predicate: (q) => isAgentsQuery(q.queryKey[0]) })) onNotice(query);
    },
    stop: () => {
      unsubscribe();
      behind.clear();
      for (const timer of trailing.values()) clearTimeout(timer);
      trailing.clear();
    },
  };
}

/** Refetches every agents query (after a change notice, a wipe, a settings change). The one place that knows the keys. */
export function invalidateAgentsQueries(client: QueryClient): Promise<void> {
  return client.invalidateQueries({ predicate: (query) => isAgentsQuery(query.queryKey[0]) });
}
const isStreamed = (key: SourceKey): key is StreamKey => key in streamSchemas;

function errorText(error: unknown): string {
  return error instanceof ApiError ? (error.error ?? error.message) : "unreachable";
}

const LOADING: Source<never> = {
  status: "loading",
  data: null,
  stale: false,
  error: null,
  fetchedAt: null,
  receivedAt: null,
  version: null,
};

/** `down`: the stream is cut, so a held value is frozen: stale, with the reason `stream down` unless it has its own. */
function fromStream(entry: StreamEntry | undefined, down: boolean): Source<unknown> {
  if (entry === undefined) return LOADING;
  const { body } = entry;
  if (!entry.available || body === null) {
    return {
      ...LOADING,
      status: "unavailable",
      error: entry.error ?? "unavailable",
      receivedAt: entry.receivedAt,
      version: entry.version,
    };
  }
  return {
    status: "ok",
    data: body,
    down,
    stale: body.stale || entry.error !== null || down,
    error: entry.error ?? body.error ?? (down ? "stream down" : null),
    fetchedAt: body.fetched_at,
    receivedAt: entry.receivedAt,
    version: entry.version,
  };
}

/**
 * The one hook a widget uses for data, whatever carries it (plan §6): a streamed key reads the shared stream store; a
 * polled key is a TanStack query (1 s deadlines and pipeline log, 5 s health; paused while the document is hidden); an
 * agents key is a signed TanStack query (A3: `api/agents.ts`), refetched on the agents change notices. A
 * component re-renders only when its own key changes. Streamed keys are never fetched over HTTP.
 */
export function useSource<K extends SourceKey>(key: K, options?: SourceOptions): Source<SourceBodies[K]> {
  const stream = useStream();
  const streamEntry = useSyncExternalStore(
    (listener) => stream.subscribe(listener),
    () => (isStreamed(key) ? stream.getEntry(key) : undefined),
  );
  const streamStatus = useSyncExternalStore(
    (listener) => stream.subscribe(listener),
    () => (isStreamed(key) ? stream.getStatus() : "open"), // polled keys do not care about the stream
  );
  const polled = isPolled(key) ? POLLED[key] : undefined;
  const agents = isAgents(key) ? key : undefined;
  // The agents routes take the privacy level (it is part of the signed path, so the server masks too); a level change is
  // a new query, never the previous level's data.
  const privacy = useSettings((state) => state.privacy);
  useAgentsNotices(agents !== undefined);
  const client = useQueryClient();
  // 5.2 CR: the Restart button's move (a no-op outside an AppDataProvider), for a health answer that says stale code
  const rebaseNow = useRebase();
  const rebaseRef = useRef(rebaseNow);
  useEffect(() => {
    rebaseRef.current = rebaseNow;
  }, [rebaseNow]);
  // `unknown`: one hook serves every key's body (the result is narrowed back by key at the end).
  const query = useQuery({
    queryKey: agents === undefined ? [key] : [key, privacy],
    queryFn: polled
      ? ({ signal }) => getJson(polled.path, polled.schema, { signal })
      : agents
        ? async ({ signal, queryKey }): Promise<unknown> => {
            const body: unknown = await fetchAgentsAnswer(agents, privacy, signal, {
              restarter: codeRestarter,
              rebase: (url) => {
                rebaseRef.current(url);
              },
              restartBackend,
            });
            // wi-m (review R2): a server that was ready and is reading its store again from the start (a prune or a
            // wipe reset it) answers "loading": keep the answer already shown (same level: the level is in the key),
            // so a warm page never drops back to skeletons, loses its open folds or jumps. Only a first warm-up (no
            // answer yet) shows Loading; "late" and "ready" replace it as usual.
            // Second review R-M-2: the answer kept is marked held, so it is shown stale (the Stale pill, aged by its
            // own `generated_at`), never as fresh data.
            if (warmupOf(body) === "loading") {
              const held: unknown = client.getQueryData(queryKey);
              if (typeof held === "object" && held !== null && warmupOf(held) !== "loading")
                return { ...held, [HELD]: true };
            }
            return body;
          }
        : skipToken,
    refetchInterval: polled?.intervalMs ?? (agents ? AGENTS_ROUTES[agents].intervalMs : false),
    refetchIntervalInBackground: agents !== undefined && "background" in AGENTS_ROUTES[agents],
  });

  const { data, error, dataUpdatedAt } = query;
  const result = useMemo((): Source<unknown> => {
    if (agents !== undefined) {
      if (data === undefined) {
        return error === null ? LOADING : { ...LOADING, status: "unavailable", error: errorText(error) };
      }
      // wi-m: a "loading" answer holds nothing yet (the server is still reading its store after a start or a reset):
      // it is shown as loading, never as data (no rows, no zero counts, no badge), in every place that reads it
      const warmup = warmupOf(data);
      if (warmup === "loading") {
        return error === null
          ? { ...LOADING, warmup }
          : { ...LOADING, status: "unavailable", error: errorText(error) };
      }
      return {
        status: "ok",
        data,
        stale: error !== null || (data as { [HELD]?: unknown })[HELD] === true,
        error: error === null ? null : errorText(error),
        fetchedAt: (data as { generated_at: string }).generated_at,
        receivedAt: dataUpdatedAt,
        version: null,
        ...(warmup === "late" ? { warmup } : {}),
      };
    }
    if (polled === undefined) return fromStream(streamEntry, streamStatus === "down");
    if (data === undefined) {
      return error === null ? LOADING : { ...LOADING, status: "unavailable", error: errorText(error) };
    }
    // `data` is the schema-validated body of this key's route: the casts only restore the union TanStack erased.
    const reader = polled as unknown as {
      time: (body: unknown) => string | null;
      error: (body: unknown) => string | null;
    };
    return {
      status: "ok",
      data,
      stale: error !== null,
      error: error === null ? reader.error(data) : errorText(error),
      fetchedAt: reader.time(data),
      receivedAt: dataUpdatedAt,
      version: null,
    };
  }, [agents, polled, streamEntry, streamStatus, data, error, dataUpdatedAt]);
  // 5.2 RW (WU's hold, moved here): the live board and the attention answer hold steady through a warm-up for every
  // reader (steadyLive.ts), so Running now, the Needs you card, its count and the sidebar badge agree. `raw` reads the
  // newest answer as served: the reply card, the toasts, the desk and the quiet state, which must see a new marker,
  // alert, desk request or snooze at once.
  const raw = options?.raw === true;
  const steady = useMemo(
    () =>
      agents !== undefined && !raw && STEADY_KEYS.includes(agents)
        ? holdSteady(client, agents, result as Source<AgentsLive | AgentsAttention>, privacy).source
        : result,
    [agents, raw, client, result, privacy],
  );
  return steady as Source<SourceBodies[K]>;
}

/** 5.2 RW: the agents keys held steady through a warm-up (unless a reader asks for `raw`). */
const STEADY_KEYS: readonly string[] = ["agents-live", "agents-attention"];

export interface SourceOptions {
  /** 5.2 RW: the newest answer as served, never the one held through a warm-up (agents-live, agents-attention). */
  raw?: boolean;
}

/** The stream's connection status (`connecting | open | down`) for the connection pill. */
export function useStreamStatus(): StreamStatus {
  const stream = useStream();
  return useSyncExternalStore(
    (listener) => stream.subscribe(listener),
    () => stream.getStatus(),
  );
}

export type RefreshKey = "weather" | "finance" | "hn" | "news" | "git"; // wi-c: git

/** `POST /api/<key>/refresh`: resolves to the new body and puts it into the key's value at once. System has no
 * refresh route (backend plan §9.3), so those keys are a type error. */
export function useRefresh<K extends RefreshKey>(key: K) {
  const stream = useStream();
  return useMutation({
    mutationFn: () => postJson(`/api/${key}/refresh`, streamSchemas[key]) as Promise<StreamBodies[K]>,
    onSuccess: (body) => {
      stream.applyBody(key, body);
    },
  });
}

export type BackendState = "starting" | "up" | "down";

/**
 * Whether the backend is alive: `up` once `/api/health` answered 200 or the stream is open, `down` when the health
 * poll fails and the stream is down too, `starting` otherwise (nothing has answered yet, or only one signal failed).
 */
export function useBackend(): { state: BackendState; error: string | null } {
  const health = useSource("health");
  const streamStatus = useStreamStatus();
  const healthFailing = health.status === "unavailable" || (health.status === "ok" && health.stale);
  if ((health.status === "ok" && !health.stale) || streamStatus === "open")
    return { state: "up", error: null };
  if (healthFailing && streamStatus === "down") return { state: "down", error: health.error };
  return { state: "starting", error: null };
}
