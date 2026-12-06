import { QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { delay, http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/api/DataProvider";
import { server } from "@/test/server";
import { FIRST_PAINT_HOLD_MS, useLayoutsSync } from "./api";
import { PRESETS } from "./presets";
import { useLayoutStore } from "./store";

const BASE = "http://127.0.0.1:8000";
const render = () => {
  const client = createQueryClient();
  return renderHook(() => useLayoutsSync(), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
};

beforeEach(() => {
  useLayoutStore.setState({ layouts: [...PRESETS], activeId: "overview" });
});
afterEach(() => {
  vi.useRealTimers();
});

describe("useLayoutsSync: when the grid may be drawn (no jump on first paint)", () => {
  it("is false until the saved layouts have answered, then true", async () => {
    server.use(
      http.get(`${BASE}/api/layouts`, async () => {
        await delay(40);
        return HttpResponse.json({ version: 2, active: null, layouts: [] });
      }),
    );
    const { result } = render();
    expect(result.current).toBe(false);
    await waitFor(() => {
      expect(result.current).toBe(true);
    });
  });

  it("is true as soon as the request fails: the presets show at once", async () => {
    server.use(http.get(`${BASE}/api/layouts`, () => HttpResponse.json({ detail: "x" }, { status: 500 })));
    const { result } = render();
    await waitFor(() => {
      expect(result.current).toBe(true);
    });
  });

  it("gives up waiting after about a second, so a slow backend never leaves the dashboard empty", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    server.use(http.get(`${BASE}/api/layouts`, () => delay("infinite")));
    const { result } = render();
    expect(result.current).toBe(false);
    act(() => {
      vi.advanceTimersByTime(FIRST_PAINT_HOLD_MS - 1);
    });
    expect(result.current).toBe(false);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(result.current).toBe(true);
  });
});
