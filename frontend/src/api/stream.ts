import { defaultReport, describeIssues, reportOnce, type Reporter } from "@/api/client";
import {
  STREAM_KEYS,
  streamEnvelopeSchema,
  streamSchemas,
  type StreamBodies,
  type StreamKey,
} from "@/api/schemas";

export type StreamStatus = "connecting" | "open" | "down";

/** The latest value of one key: the event's `{version, available, body, error}` plus the client-side receive time. */
export interface StreamEntry<K extends StreamKey = StreamKey> {
  version: number;
  available: boolean;
  body: StreamBodies[K] | null;
  error: string | null;
  /** `now()` (ms since the epoch) when the event arrived. */
  receivedAt: number;
}

/** The slice of the DOM `EventSource` this store uses, so tests can hand in a fake. */
export interface EventSourceLike {
  readonly readyState: number;
  addEventListener(type: string, listener: (event: Event) => void): void;
  close(): void;
}
export type EventSourceConstructor = new (url: string) => EventSourceLike;

const EVENT_SOURCE_CLOSED = 2;
/** The browser's own retry is `retry: 5000`; after this long without an open connection the status is `down`. */
export const CONNECTING_GRACE_MS = 5000;

export interface StreamOptions {
  url: string;
  EventSource?: EventSourceConstructor;
  now?: () => number;
  report?: Reporter;
  /** Wait before this store opens a new connection after the browser gave up (readyState CLOSED). */
  reconnectDelayMs?: number;
}

type Entries = { [K in StreamKey]?: StreamEntry<K> };

export interface Stream {
  /** For `useSyncExternalStore`. */
  subscribe(listener: () => void): () => void;
  getStatus(): StreamStatus;
  /** A stable reference until this key changes. */
  getEntry<K extends StreamKey>(key: K): StreamEntry<K> | undefined;
  /** Applies a body fetched elsewhere (a refresh POST) at once; ignored when older than what is held. */
  applyBody<K extends StreamKey>(key: K, body: StreamBodies[K]): void;
  close(): void;
}

/**
 * The app's single `/api/stream` connection as an external store (plan §6). Versions only go up within a connection;
 * every `open` starts a new one, so a reconnect's snapshot is accepted whatever its versions are (the backend ignores
 * `Last-Event-ID`). When the browser gives up (the connection is CLOSED, which happens after an HTTP error such as the
 * 403 / 503 of a refused or shutting-down backend) the status is `down` and this store opens a new connection itself
 * after `reconnectDelayMs`; while the browser keeps retrying, the status is `connecting` for 5 s, then `down`.
 */
export function createStream(options: StreamOptions): Stream {
  const Ctor = options.EventSource ?? globalThis.EventSource;
  const now = options.now ?? Date.now;
  const report = options.report ?? defaultReport;
  const reconnectDelayMs = options.reconnectDelayMs ?? CONNECTING_GRACE_MS;

  let status: StreamStatus = "connecting";
  let entries: Entries = {};
  let versions: Partial<Record<StreamKey, number>> = {};
  let source: EventSourceLike | null = null;
  let closed = false;
  let graceTimer: ReturnType<typeof setTimeout> | undefined;
  let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
  const listeners = new Set<() => void>();

  const emit = () => {
    for (const listener of listeners) listener();
  };
  const setStatus = (next: StreamStatus) => {
    if (next === status) return;
    status = next;
    emit();
  };
  // One grace timer per stretch of connecting: the browser's retry errors must not keep restarting it.
  const startGrace = () => {
    if (graceTimer !== undefined) return;
    graceTimer = setTimeout(() => {
      graceTimer = undefined;
      setStatus("down");
    }, CONNECTING_GRACE_MS);
  };
  const clearGrace = () => {
    clearTimeout(graceTimer);
    graceTimer = undefined;
  };

  const store = <K extends StreamKey>(key: K, entry: StreamEntry<K>) => {
    entries = { ...entries, [key]: entry };
    emit();
  };

  function handleMessage(key: StreamKey, event: Event) {
    const data: unknown = (event as MessageEvent<unknown>).data;
    let json: unknown;
    try {
      json = typeof data === "string" ? JSON.parse(data) : undefined;
    } catch {
      json = undefined;
    }
    const envelope = streamEnvelopeSchema.safeParse(json);
    const previous = entries[key];
    const path = `/api/stream (${key})`;

    if (!envelope.success) {
      reportOnce(path, describeIssues(envelope.error), report);
      keepPreviousWithError(key, previous, previous?.version ?? 0);
      return;
    }
    const { version, available, error } = envelope.data;
    const last = versions[key];
    if (last !== undefined && version <= last) return;
    versions = { ...versions, [key]: version };

    if (!available || envelope.data.body === null) {
      store(key, { version, available: false, body: null, error, receivedAt: now() });
      return;
    }
    const body = streamSchemas[key].safeParse(envelope.data.body);
    if (!body.success) {
      reportOnce(path, describeIssues(body.error), report);
      keepPreviousWithError(key, previous, version);
      return;
    }
    store(key, { version, available: true, body: body.data, error, receivedAt: now() });
  }

  function keepPreviousWithError(key: StreamKey, previous: StreamEntry | undefined, version: number) {
    const unexpected = "unexpected response";
    store(
      key,
      previous === undefined
        ? { version, available: false, body: null, error: unexpected, receivedAt: now() }
        : { ...previous, version, error: unexpected },
    );
  }

  function connect() {
    if (closed) return;
    const next = new Ctor(options.url);
    source = next;
    next.addEventListener("open", () => {
      versions = {};
      clearGrace();
      setStatus("open");
    });
    next.addEventListener("error", () => {
      if (next.readyState === EVENT_SOURCE_CLOSED) {
        clearGrace();
        setStatus("down");
        next.close();
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(connect, reconnectDelayMs);
      } else {
        // The browser is retrying: `connecting`, and `down` if that takes longer than the grace period.
        if (status === "open") setStatus("connecting");
        if (status === "connecting") startGrace();
      }
    });
    for (const key of STREAM_KEYS) {
      next.addEventListener(key, (event) => {
        handleMessage(key, event);
      });
    }
    // A store-initiated reconnect stays `down` until an `open` arrives (no flicker on a persistent refusal).
    startGrace();
  }

  connect();

  return {
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getStatus: () => status,
    getEntry: <K extends StreamKey>(key: K) => entries[key],
    applyBody<K extends StreamKey>(key: K, body: StreamBodies[K]) {
      const previous = entries[key];
      if (previous?.body != null && Date.parse(body.fetched_at) < Date.parse(previous.body.fetched_at))
        return;
      store(key, { version: previous?.version ?? 0, available: true, body, error: null, receivedAt: now() });
    },
    close() {
      closed = true;
      clearGrace();
      clearTimeout(reconnectTimer);
      source?.close();
    },
  };
}
