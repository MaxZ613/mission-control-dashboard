import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { server } from "@/test/server";
import { createQueryClient } from "./DataProvider";
import { PROJECTS_KEY, PROJECTS_POLL_MS, projectsSchema, useProjects } from "./projects";

const BASE = "http://127.0.0.1:8000";
const wrapper = (client: QueryClient) =>
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };

const TWO = {
  projects: [
    { id: "h:d3a0c0ffee000001", name: "Mission Control (demo)" },
    { id: "h:d3a0c0ffee000002", name: "Website (demo)" },
  ],
  source: "launch-repos",
  available: true,
  reason: null,
};
const NONE = { projects: [], source: "launch-repos", available: false, reason: "no launch repos" };

afterEach(() => {
  vi.useRealTimers();
});

describe("projectsSchema", () => {
  it("accepts the answer with projects and each empty reason", () => {
    expect(projectsSchema.safeParse(TWO).success).toBe(true);
    for (const reason of ["agents off", "no launch repos", "unreadable", "unapproved", "unverified"])
      expect(projectsSchema.safeParse({ ...NONE, reason }).success).toBe(true);
  });

  it("refuses a project that carries a path (the backend never sends one), an unknown reason or source", () => {
    const leaked = { ...TWO, projects: [{ id: "h:1", name: "x", path: "C:\\work\\x" }] };
    expect(projectsSchema.safeParse(leaked).success).toBe(false);
    expect(projectsSchema.safeParse({ ...NONE, reason: "something else" }).success).toBe(false);
    expect(projectsSchema.safeParse({ ...TWO, source: "settings" }).success).toBe(false);
    expect(projectsSchema.safeParse({ ...TWO, projects: [{ id: "", name: "x" }] }).success).toBe(false);
  });
});

describe("useProjects", () => {
  it("is loading, then ok with the projects", async () => {
    server.use(http.get(`${BASE}/api/projects`, () => HttpResponse.json(TWO)));
    const { result } = renderHook(() => useProjects(), { wrapper: wrapper(createQueryClient()) });
    expect(result.current).toEqual({ status: "loading", data: null, stale: false, error: null });
    await waitFor(() => {
      expect(result.current.status).toBe("ok");
    });
    expect(result.current.data?.projects.map((p) => p.name)).toEqual([
      "Mission Control (demo)",
      "Website (demo)",
    ]);
    expect(result.current).toMatchObject({ stale: false, error: null });
  });

  it("an empty list is ok too, with the reason the backend gave", async () => {
    server.use(http.get(`${BASE}/api/projects`, () => HttpResponse.json(NONE)));
    const { result } = renderHook(() => useProjects(), { wrapper: wrapper(createQueryClient()) });
    await waitFor(() => {
      expect(result.current.status).toBe("ok");
    });
    expect(result.current.data).toMatchObject({ available: false, reason: "no launch repos", projects: [] });
  });

  it("is unavailable with the error code when the first answer fails, and unreachable without an answer", async () => {
    server.use(
      http.get(`${BASE}/api/projects`, () =>
        HttpResponse.json({ detail: { message: "internal error", error: "RuntimeError" } }, { status: 500 }),
      ),
    );
    const failing = renderHook(() => useProjects(), { wrapper: wrapper(createQueryClient()) });
    await waitFor(() => {
      expect(failing.result.current).toEqual({
        status: "unavailable",
        data: null,
        stale: false,
        error: "RuntimeError",
      });
    });
    server.use(http.get(`${BASE}/api/projects`, () => HttpResponse.error()));
    const down = renderHook(() => useProjects(), { wrapper: wrapper(createQueryClient()) });
    await waitFor(() => {
      expect(down.result.current).toMatchObject({ status: "unavailable", error: "unreachable" });
    });
  });

  it("keeps the last list, stale with the reason, when a later poll fails; a good poll clears it", async () => {
    let fail = false;
    server.use(
      http.get(`${BASE}/api/projects`, () => (fail ? HttpResponse.error() : HttpResponse.json(TWO))),
    );
    const client = createQueryClient();
    const { result } = renderHook(() => useProjects(), { wrapper: wrapper(client) });
    await waitFor(() => {
      expect(result.current.status).toBe("ok");
    });
    fail = true;
    await act(() => client.refetchQueries({ queryKey: PROJECTS_KEY }));
    await waitFor(() => {
      expect(result.current).toMatchObject({ status: "ok", stale: true, error: "unreachable" });
    });
    expect(result.current.data?.projects).toHaveLength(2);
    fail = false;
    await act(() => client.refetchQueries({ queryKey: PROJECTS_KEY }));
    await waitFor(() => {
      expect(result.current).toMatchObject({ status: "ok", stale: false, error: null });
    });
  });

  it("polls every 30 s", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let calls = 0;
    server.use(
      http.get(`${BASE}/api/projects`, () => {
        calls += 1;
        return HttpResponse.json(TWO);
      }),
    );
    const { result } = renderHook(() => useProjects(), { wrapper: wrapper(createQueryClient()) });
    await waitFor(() => {
      expect(result.current.status).toBe("ok");
    });
    expect(PROJECTS_POLL_MS).toBe(30_000);
    expect(calls).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(PROJECTS_POLL_MS - 1_000));
    expect(calls).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(1_500));
    await waitFor(() => {
      expect(calls).toBe(2);
    });
  });
});
