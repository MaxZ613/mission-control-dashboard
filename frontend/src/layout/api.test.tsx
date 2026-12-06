import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/api/DataProvider";
import { server } from "@/test/server";
import { buildDocument, LAYOUTS_KEY, saveLayouts, useLayoutsSync } from "./api";
import { OVERVIEW, PRESETS } from "./presets";
import { toWireLayout, type Layout } from "./schema";
import { useLayoutStore } from "./store";

const BASE = "http://127.0.0.1:8000";
const wrapper = (client: QueryClient) =>
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };

const mine: Layout = {
  id: "mine",
  name: "Mine",
  hint: "My own",
  version: 2,
  items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }],
};
const doc = (active: string | null, ...layouts: Layout[]) => ({
  version: 2,
  active,
  layouts: layouts.map(toWireLayout),
});

beforeEach(() => {
  useLayoutStore.setState({ layouts: [...PRESETS], activeId: "overview" });
});
afterEach(() => {
  useLayoutStore.setState({ layouts: [...PRESETS], activeId: "overview" });
});

describe("useLayoutsSync", () => {
  it("loads the saved layouts into the store: they override presets and add new ids, and active picks the layout", async () => {
    const edited: Layout = { ...OVERVIEW, name: "My overview" };
    server.use(http.get(`${BASE}/api/layouts`, () => HttpResponse.json(doc("mine", edited, mine))));
    renderHook(
      () => {
        useLayoutsSync();
      },
      { wrapper: wrapper(createQueryClient()) },
    );
    await waitFor(() => {
      expect(useLayoutStore.getState().activeId).toBe("mine");
    });
    const layouts = useLayoutStore.getState().layouts;
    expect(layouts.map((l) => l.id)).toEqual(["overview", "focus", "markets", "agents", "mine"]);
    expect(layouts[0]?.name).toBe("My overview");
  });

  it("with nothing saved the presets show as today", async () => {
    let calls = 0;
    server.use(
      http.get(`${BASE}/api/layouts`, () => {
        calls += 1;
        return HttpResponse.json({ version: 2, active: null, layouts: [] });
      }),
    );
    renderHook(
      () => {
        useLayoutsSync();
      },
      { wrapper: wrapper(createQueryClient()) },
    );
    await waitFor(() => {
      expect(calls).toBe(1);
    });
    expect(useLayoutStore.getState().layouts).toEqual(PRESETS);
    expect(useLayoutStore.getState().activeId).toBe("overview");
  });

  it("drops a saved gcp card (W0) on load without saving: the file changes only with the next normal save", async () => {
    const withGcp = {
      ...mine,
      items: [...mine.items, { id: "gcp-1", widget: "gcp", x: 6, y: 0, w: 6, h: 4 }],
    };
    const writes: unknown[] = [];
    server.use(
      http.get(`${BASE}/api/layouts`, () => HttpResponse.json(doc("mine", withGcp))),
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        const body = await request.json();
        writes.push(body);
        return HttpResponse.json(body as Record<string, unknown>);
      }),
    );
    const client = createQueryClient();
    renderHook(
      () => {
        useLayoutsSync();
      },
      { wrapper: wrapper(client) },
    );
    await waitFor(() => {
      expect(useLayoutStore.getState().activeId).toBe("mine");
    });
    const loaded = useLayoutStore.getState().layouts.find((l) => l.id === "mine");
    expect(loaded?.items).toEqual(mine.items); // the system card kept its place; the gcp card is gone
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(writes).toEqual([]); // nothing was saved at startup
    // The next normal save writes the document without it.
    const next = buildDocument(useLayoutStore.getState().layouts, "mine");
    expect(JSON.stringify(next)).not.toContain('"gcp"');
    await saveLayouts(client, next);
    expect(JSON.stringify(writes)).not.toContain('"gcp"');
    expect(writes).toHaveLength(1);
  });

  it("keeps the presets when the backend cannot answer, or answers something else", async () => {
    server.use(http.get(`${BASE}/api/layouts`, () => HttpResponse.json({ detail: "x" }, { status: 500 })));
    const client = createQueryClient();
    renderHook(
      () => {
        useLayoutsSync();
      },
      { wrapper: wrapper(client) },
    );
    await waitFor(() => {
      expect(client.getQueryState(LAYOUTS_KEY)?.status).toBe("error");
    });
    expect(useLayoutStore.getState().layouts).toEqual(PRESETS);

    server.use(http.get(`${BASE}/api/layouts`, () => HttpResponse.json({ version: 1, layouts: "nope" })));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined); // the schema failure is reported once (dev only)
    const other = createQueryClient();
    renderHook(
      () => {
        useLayoutsSync();
      },
      { wrapper: wrapper(other) },
    );
    await waitFor(() => {
      expect(other.getQueryState(LAYOUTS_KEY)?.status).toBe("error");
    });
    expect(useLayoutStore.getState().layouts).toEqual(PRESETS);
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("an invalid saved layout falls back to the preset (and the console stays quiet in production)", async () => {
    const broken = {
      ...toWireLayout(OVERVIEW),
      items: [{ id: "a-1", widget: "system", x: 0, y: 0, w: 99, h: 4 }],
    };
    server.use(
      http.get(`${BASE}/api/layouts`, () =>
        HttpResponse.json({ version: 2, active: "overview", layouts: [broken] }),
      ),
    );
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    renderHook(
      () => {
        useLayoutsSync();
      },
      { wrapper: wrapper(createQueryClient()) },
    );
    await waitFor(() => {
      expect(warn).toHaveBeenCalledTimes(1);
    });
    expect(useLayoutStore.getState().layouts[0]).toEqual(OVERVIEW);
    expect(String(warn.mock.calls[0]?.[0])).toContain("/api/layouts overview");
    warn.mockRestore();
  });
});

describe("buildDocument", () => {
  it("is a version 2 document of the layouts without their version, and the active id", () => {
    const built = buildDocument([OVERVIEW, mine], "mine");
    expect(built).toEqual(doc("mine", OVERVIEW, mine));
    expect(built.layouts.every((l) => !("version" in (l as object)))).toBe(true);
    expect(buildDocument([], null)).toEqual({ version: 2, active: null, layouts: [] });
  });
});

describe("saveLayouts", () => {
  it("PUTs the document and puts the answer into the cache", async () => {
    let seen: unknown = null;
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        seen = await request.json();
        return HttpResponse.json(doc("mine", mine));
      }),
    );
    const client = createQueryClient();
    const saved = await saveLayouts(client, buildDocument([mine], "mine"));
    expect(seen).toEqual(doc("mine", mine));
    expect(saved).toEqual(doc("mine", mine));
    expect(client.getQueryData(LAYOUTS_KEY)).toEqual(doc("mine", mine));
  });

  it("rejects with the backend's words, leaves the cache alone and marks it stale", async () => {
    server.use(
      http.put(`${BASE}/api/layouts`, () =>
        HttpResponse.json(
          { detail: { message: "invalid layouts", error: "invalid layouts.items.w" } },
          { status: 422 },
        ),
      ),
      http.get(`${BASE}/api/layouts`, () => HttpResponse.json(doc(null))),
    );
    const client = createQueryClient();
    client.setQueryData(LAYOUTS_KEY, doc("overview"));
    await expect(saveLayouts(client, buildDocument([mine], "mine"))).rejects.toMatchObject({
      status: 422,
      error: "invalid layouts.items.w",
    });
    expect(client.getQueryData(LAYOUTS_KEY)).toEqual(doc("overview"));
    expect(client.getQueryState(LAYOUTS_KEY)?.isInvalidated).toBe(true);
  });

  it("an unreachable backend is status 0 and the cache is marked stale too", async () => {
    server.use(http.put(`${BASE}/api/layouts`, () => HttpResponse.error()));
    const client = createQueryClient();
    client.setQueryData(LAYOUTS_KEY, doc(null));
    await expect(saveLayouts(client, buildDocument([], null))).rejects.toMatchObject({ status: 0 });
    expect(client.getQueryState(LAYOUTS_KEY)?.isInvalidated).toBe(true);
  });

  it("an answer that is not a layouts document is an error and is not cached", async () => {
    server.use(http.put(`${BASE}/api/layouts`, () => HttpResponse.json({ nope: true })));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const client = createQueryClient();
    await expect(saveLayouts(client, buildDocument([], null))).rejects.toMatchObject({
      error: "unexpected response",
    });
    expect(client.getQueryData(LAYOUTS_KEY)).toBeUndefined();
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });
});
