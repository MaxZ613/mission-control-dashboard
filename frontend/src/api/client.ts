import type { z } from "zod";
import { apiBase } from "@/api/base";
import { errorBodySchema } from "@/api/schemas";

/** The one error every failed call becomes. `status` 0 means the request never got an answer. */
export class ApiError extends Error {
  readonly status: number;
  /** The backend's `detail.error` code, or `unreachable` / `timeout` / `unexpected response`; null when none. */
  readonly error: string | null;

  constructor(status: number, message: string, error: string | null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.error = error;
  }
}

/** Receives a path and a short, body-free description of why a body failed its schema. */
export type Reporter = (path: string, issue: string) => void;

/** Development only: a schema failure is a bug to see, but production must stay quiet. */
export const defaultReport: Reporter = (path, issue) => {
  if (import.meta.env.DEV) console.warn(`Unexpected response from ${path}: ${issue}`);
};

const reported = new Set<string>();

/** Calls `report` the first time `path` fails its schema, never again until `resetReported()`. */
export function reportOnce(path: string, issue: string, report: Reporter = defaultReport): void {
  if (reported.has(path)) return;
  reported.add(path);
  report(path, issue);
}

export function resetReported(): void {
  reported.clear();
}

/** Summarises zod issues by field path and code only: a body's values never reach a message or a log. */
export function describeIssues(error: z.ZodError): string {
  return error.issues
    .slice(0, 5)
    .map((issue) => `${issue.path.map(String).join(".") || "(root)"}: ${issue.code}`)
    .join("; ");
}

export interface RequestOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
  report?: Reporter;
  /** A JSON body (POST or PUT): sent as `application/json`. */
  body?: unknown;
}

const DEFAULT_TIMEOUT_MS = 10_000;

function unexpected(): ApiError {
  return new ApiError(200, "unexpected response", "unexpected response");
}

async function request<S extends z.ZodType>(
  method: "GET" | "POST" | "PUT" | "DELETE",
  path: string,
  schema: S,
  { signal, timeoutMs = DEFAULT_TIMEOUT_MS, report, body }: RequestOptions,
): Promise<z.infer<S>> {
  if (!path.startsWith("/")) throw new Error(`API paths must start with "/": ${path.slice(0, 40)}`);
  const url = `${apiBase()}${path}`; // outside the try: a missing init is a bug, not "unreachable"
  const controller = new AbortController();
  const state = { timedOut: false };
  const timer = setTimeout(() => {
    state.timedOut = true;
    controller.abort();
  }, timeoutMs);
  const onAbort = () => {
    controller.abort();
  };
  if (signal?.aborted === true) controller.abort();
  signal?.addEventListener("abort", onAbort);

  try {
    let response: Response;
    let text: string;
    try {
      response =
        body === undefined
          ? await fetch(url, { method, signal: controller.signal })
          : await fetch(url, {
              method,
              signal: controller.signal,
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
      text = await response.text();
    } catch (error: unknown) {
      // A caller's own abort (an unmounted query) is not a failure of the backend: let it through untouched.
      if (signal?.aborted === true) throw error;
      if (state.timedOut) throw new ApiError(0, "The backend did not answer in time.", "timeout");
      throw new ApiError(0, "The backend is unreachable.", "unreachable");
    }

    let json: unknown;
    try {
      json = JSON.parse(text);
    } catch {
      json = undefined;
    }

    if (!response.ok) {
      const parsed = errorBodySchema.safeParse(json);
      if (parsed.success)
        throw new ApiError(response.status, parsed.data.detail.message, parsed.data.detail.error);
      throw new ApiError(response.status, `HTTP ${String(response.status)}`, null);
    }

    const result = schema.safeParse(json);
    if (!result.success) {
      reportOnce(path, json === undefined ? "(root): not JSON" : describeIssues(result.error), report);
      throw unexpected();
    }
    return result.data;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

export function getJson<S extends z.ZodType>(
  path: string,
  schema: S,
  options: RequestOptions = {},
): Promise<z.infer<S>> {
  return request("GET", path, schema, options);
}

export function putJson<S extends z.ZodType>(
  path: string,
  schema: S,
  options: RequestOptions = {},
): Promise<z.infer<S>> {
  return request("PUT", path, schema, options);
}

export function postJson<S extends z.ZodType>(
  path: string,
  schema: S,
  options: RequestOptions = {},
): Promise<z.infer<S>> {
  return request("POST", path, schema, options);
}

/** `DELETE` (wi-b: removing a deadline). The answer is validated like any other. */
export function deleteJson<S extends z.ZodType>(
  path: string,
  schema: S,
  options: RequestOptions = {},
): Promise<z.infer<S>> {
  return request("DELETE", path, schema, options);
}
