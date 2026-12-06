import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { resetApiBase } from "@/api/base";
import { ApiError, defaultReport, getJson, postJson } from "@/api/client";
import { weatherSchema } from "@/api/schemas";
import { takeConsoleCalls } from "@/test/console-guard";
import { server } from "@/test/server";
import { loadCapture } from "@/api/__fixtures__/load";

const BASE = "http://127.0.0.1:8000";
const weather = loadCapture("ok").routes["/api/weather"]?.body;

async function failure(promise: Promise<unknown>): Promise<ApiError> {
  const error = await promise.then(
    () => undefined,
    (caught: unknown) => caught,
  );
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
}

describe("getJson / postJson", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("returns the parsed body of a 200, and POST works the same way", async () => {
    server.use(
      http.get(`${BASE}/api/weather`, () => HttpResponse.json(weather)),
      http.post(`${BASE}/api/weather/refresh`, () => HttpResponse.json(weather)),
    );
    expect((await getJson("/api/weather", weatherSchema)).condition_text).toBeTypeOf("string");
    expect((await postJson("/api/weather/refresh", weatherSchema)).source).toBeTypeOf("string");
  });

  it("turns the backend's error shape into an ApiError (404 and 503 alike)", async () => {
    server.use(
      http.get(`${BASE}/api/a`, () =>
        HttpResponse.json({ detail: { message: "Not Found", error: "not found" } }, { status: 404 }),
      ),
      http.get(`${BASE}/api/b`, () =>
        HttpResponse.json({ detail: { message: "weather not available yet", error: null } }, { status: 503 }),
      ),
    );
    const notFound = await failure(getJson("/api/a", weatherSchema));
    expect([notFound.status, notFound.message, notFound.error]).toEqual([404, "Not Found", "not found"]);
    const unavailable = await failure(getJson("/api/b", weatherSchema));
    expect([unavailable.status, unavailable.message, unavailable.error]).toEqual([
      503,
      "weather not available yet",
      null,
    ]);
  });

  it("gives a 500 with an odd body, or a non-JSON body, the message HTTP <status>", async () => {
    server.use(
      http.get(`${BASE}/api/odd`, () => HttpResponse.json({ surprise: true }, { status: 500 })),
      http.get(`${BASE}/api/html`, () => new HttpResponse("<h1>oops</h1>", { status: 502 })),
    );
    const odd = await failure(getJson("/api/odd", weatherSchema));
    expect([odd.status, odd.message, odd.error]).toEqual([500, "HTTP 500", null]);
    const html = await failure(getJson("/api/html", weatherSchema));
    expect([html.status, html.message]).toEqual([502, "HTTP 502"]);
  });

  it("turns a network failure into status 0 / unreachable", async () => {
    server.use(http.get(`${BASE}/api/down`, () => HttpResponse.error()));
    const error = await failure(getJson("/api/down", weatherSchema));
    expect([error.status, error.error]).toEqual([0, "unreachable"]);
  });

  it("times out after timeoutMs (fake timers) as status 0 / timeout", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      (_url: string, init: RequestInit) =>
        new Promise((_resolve, reject) => {
          init.signal?.addEventListener("abort", () => {
            reject(new DOMException("aborted", "AbortError"));
          });
        }),
    );
    const pending = failure(getJson("/api/slow", weatherSchema, { timeoutMs: 2000 }));
    await vi.advanceTimersByTimeAsync(2000);
    const error = await pending;
    expect([error.status, error.error]).toEqual([0, "timeout"]);
  });

  it("lets a caller's own abort through untouched (an unmounted query is not a backend failure)", async () => {
    server.use(http.get(`${BASE}/api/weather`, () => HttpResponse.json(weather)));
    const controller = new AbortController();
    controller.abort();
    const error = await getJson("/api/weather", weatherSchema, { signal: controller.signal }).then(
      () => undefined,
      (caught: unknown) => caught,
    );
    expect(error).not.toBeInstanceOf(ApiError);
    expect(error).toBeInstanceOf(Error);

    const later = new AbortController();
    server.use(http.get(`${BASE}/api/hang`, () => new Promise(() => undefined)));
    const pending = getJson("/api/hang", weatherSchema, { signal: later.signal }).then(
      () => undefined,
      (caught: unknown) => caught,
    );
    later.abort();
    expect(await pending).not.toBeInstanceOf(ApiError);
  });

  it("a body that fails its schema is ApiError(200, unexpected response), reported once per path, without the body", async () => {
    const secret = "TOP-SECRET-VALUE";
    server.use(
      http.get(`${BASE}/api/weather`, () => HttpResponse.json({ temperature: secret })),
      http.get(`${BASE}/api/notjson`, () => new HttpResponse(secret, { status: 200 })),
    );
    const report = vi.fn();
    const first = await failure(getJson("/api/weather", weatherSchema, { report }));
    await failure(getJson("/api/weather", weatherSchema, { report }));
    expect([first.status, first.message, first.error]).toEqual([
      200,
      "unexpected response",
      "unexpected response",
    ]);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report.mock.calls[0]?.[0]).toBe("/api/weather");

    const text = await failure(getJson("/api/notjson", weatherSchema, { report }));
    expect(text.error).toBe("unexpected response");
    expect(report).toHaveBeenCalledTimes(2); // another path is reported on its own

    const everything = JSON.stringify([first, report.mock.calls]) + first.message + text.message;
    expect(everything).not.toContain(secret);
  });

  it("refuses a path that does not start with a slash, and a missing init is not reported as unreachable", async () => {
    await expect(getJson("@evil.example/x", weatherSchema)).rejects.toThrow(/start with/);
    resetApiBase();
    await expect(getJson("/api/weather", weatherSchema)).rejects.toThrow(/before initApiBase/);
  });

  it("the default reporter warns in development and names the path", async () => {
    server.use(http.get(`${BASE}/api/weather`, () => HttpResponse.json({})));
    await failure(getJson("/api/weather", weatherSchema));
    expect(takeConsoleCalls()).toEqual([expect.stringContaining("/api/weather")]);
    expect(defaultReport).toBeTypeOf("function");
  });
});
