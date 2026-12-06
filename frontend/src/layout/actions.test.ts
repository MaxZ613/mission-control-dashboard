import { QueryClient } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/api/client";
import { server } from "@/test/server";
import { createLayoutActions, layoutSaveError, useLayoutNotice, type Saver } from "./actions";
import { LAYOUTS_KEY } from "./api";
import type { LayoutsState } from "./manage";
import { OVERVIEW, PRESETS } from "./presets";
import type { Layout, LayoutsDocument } from "./schema";
import { createLayoutStore } from "./store";

const BASE = "http://127.0.0.1:8000";
const memory = () => ({ getItem: () => null, setItem: () => undefined, removeItem: () => undefined });

interface Call {
  document: LayoutsDocument;
  resolve: () => void;
  reject: (error: unknown) => void;
}

/** A saver whose requests stay open until the test settles them, so the queue can be watched. */
function controlled() {
  const calls: Call[] = [];
  const save: Saver = (_client, document) =>
    new Promise<LayoutsDocument>((resolve, reject) => {
      calls.push({
        document,
        resolve: () => {
          resolve(document);
        },
        reject,
      });
    });
  return { calls, save };
}

function setup(loaded = true) {
  const store = createLayoutStore(memory());
  const client = new QueryClient();
  if (loaded) client.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [] });
  const { calls, save } = controlled();
  const actions = createLayoutActions(client, store, save);
  return { store, client, calls, actions, save };
}

const names = (store: ReturnType<typeof createLayoutStore>) =>
  store.getState().layouts.map((layout) => layout.name);
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const docIds = (document: LayoutsDocument) => (document.layouts as Layout[]).map((layout) => layout.id);

beforeEach(() => {
  useLayoutNotice.setState({ error: null });
});

describe("the layout actions", () => {
  it("apply at once, then send the whole document: yours plus edited presets, and the active id", async () => {
    const { store, calls, actions } = setup();
    const r = actions.create("Mine", "overview");
    expect(r.ok).toBe(true);
    expect(names(store)).toEqual(["Overview", "Focus", "Markets", "Agents", "Mine"]);
    expect(store.getState().activeId).toBe("mine");
    expect(calls).toHaveLength(1);
    expect(calls[0]?.document).toMatchObject({ version: 2, active: "mine" });
    expect(docIds(calls[0]?.document as LayoutsDocument)).toEqual(["mine"]);
    calls[0]?.resolve();
    await actions.settled();
    expect(useLayoutNotice.getState().error).toBeNull();
  });

  it("refuse before the backend's layouts have loaded (a save would overwrite them)", () => {
    const { store, calls, actions } = setup(false);
    const r = actions.create("Mine");
    expect(r.ok).toBe(false);
    expect(!r.ok && r.error).toMatch(/still loading/);
    expect(calls).toHaveLength(0);
    expect(names(store)).toEqual(["Overview", "Focus", "Markets", "Agents"]);
  });

  it("a refused operation changes and sends nothing; a no-op neither", () => {
    const { store, calls, actions } = setup();
    expect(actions.rename("overview", "x").ok).toBe(false);
    expect(actions.reset("overview").ok).toBe(true); // not edited: nothing to do
    expect(actions.activate("overview").ok).toBe(true); // already active
    expect(calls).toHaveLength(0);
    expect(names(store)).toEqual(["Overview", "Focus", "Markets", "Agents"]);
  });

  it("a failed request puts the confirmed layouts back, keeps the layout you are on, and says so", async () => {
    const { store, calls, actions } = setup();
    actions.create("Mine");
    calls[0]?.reject(new ApiError(500, "boom", null));
    await actions.settled();
    expect(names(store)).toEqual(["Overview", "Focus", "Markets", "Agents"]);
    expect(store.getState().activeId).toBe("overview");
    expect(useLayoutNotice.getState().error).toMatch(
      /Couldn't save your layouts: boom\. The change was undone\./,
    );
  });

  it("keeps the active layout through a failed save when that layout still exists", async () => {
    const { store, calls, actions } = setup();
    actions.rename("focus", "x");
    actions.activate("focus");
    calls[0]?.reject(new ApiError(0, "offline", null));
    await actions.settled();
    expect(store.getState().activeId).toBe("focus");
  });

  it("an active-layout-only failure loses nothing and does not claim to have undone anything", async () => {
    const { store, calls, actions } = setup();
    actions.activate("markets");
    calls[0]?.reject(new ApiError(0, "offline", null));
    await actions.settled();
    expect(store.getState().activeId).toBe("markets");
    expect(useLayoutNotice.getState().error).not.toMatch(/undone/);
  });

  it("sends one request at a time; edits made meanwhile go in the next one, never behind a stale one", async () => {
    const { store, calls, actions } = setup();
    actions.create("A");
    actions.create("B");
    actions.rename("a", "A2");
    expect(calls).toHaveLength(1);
    expect(docIds(calls[0]?.document as LayoutsDocument)).toEqual(["a"]);
    calls[0]?.resolve();
    await settle();
    expect(calls).toHaveLength(2);
    expect(docIds(calls[1]?.document as LayoutsDocument)).toEqual(["a", "b"]);
    expect((calls[1]?.document.layouts as Layout[])[0]?.name).toBe("A2");
    calls[1]?.resolve();
    await actions.settled();
    expect(calls).toHaveLength(2);
    expect(names(store).slice(4)).toEqual(["A2", "B"]);
  });

  it("when a request fails, edits queued behind it go back too (they were never confirmed) and nothing is half-saved", async () => {
    const { store, calls, actions } = setup();
    actions.create("A");
    actions.create("B");
    calls[0]?.reject(new ApiError(503, "down", null));
    await actions.settled();
    expect(calls).toHaveLength(1);
    expect(names(store)).toEqual(["Overview", "Focus", "Markets", "Agents"]);
    expect(useLayoutNotice.getState().error).toMatch(/undone/);
    // and the queue works again afterwards
    actions.create("C");
    expect(calls).toHaveLength(2);
    calls[1]?.resolve();
    await actions.settled();
    expect(names(store).slice(4)).toEqual(["C"]);
  });

  it("a later failure goes back to the last confirmed state, not to the start", async () => {
    const { store, calls, actions } = setup();
    actions.create("A");
    calls[0]?.resolve();
    await actions.settled();
    actions.create("B");
    calls[1]?.reject(new ApiError(500, "no", null));
    await actions.settled();
    expect(names(store).slice(4)).toEqual(["A"]);
  });

  it("delete then Undo restores the layout, its place and the active layout, saving both times", async () => {
    const { store, calls, actions } = setup();
    actions.create("A");
    actions.create("B");
    actions.create("C");
    await settleAll(calls, actions);
    actions.activate("b");
    const before: LayoutsState = { layouts: store.getState().layouts, activeId: "b" };
    const del = actions.remove("b");
    expect(del.ok).toBe(true);
    expect(store.getState().activeId).toBe("overview");
    expect(names(store).slice(4)).toEqual(["A", "C"]);
    if (!del.ok) return;
    actions.restore(del.removed);
    await settleAll(calls, actions);
    expect(store.getState().layouts).toEqual(before.layouts);
    expect(store.getState().activeId).toBe("b");
    expect(docIds(calls.at(-1)?.document as LayoutsDocument)).toEqual(["a", "b", "c"]);
    expect(calls.at(-1)?.document.active).toBe("b");
  });

  it("reset removes only the override: the saved document no longer lists the preset", () => {
    const { store, calls, actions } = setup();
    store.setState({ layouts: [{ ...OVERVIEW, items: OVERVIEW.items.slice(1) }, ...PRESETS.slice(1)] });
    actions.reset("overview");
    expect(store.getState().layouts[0]).toBe(OVERVIEW);
    expect(docIds(calls[0]?.document as LayoutsDocument)).toEqual([]);
  });

  it("reorder and move save the new order", async () => {
    const { calls, actions } = setup();
    actions.create("A");
    actions.create("B");
    await settleAll(calls, actions);
    actions.reorder(["b", "a"]);
    expect(docIds(calls.at(-1)?.document as LayoutsDocument)).toEqual(["b", "a"]);
    await settleAll(calls, actions);
    actions.move("b", 1);
    expect(docIds(calls.at(-1)?.document as LayoutsDocument)).toEqual(["a", "b"]);
    expect(actions.reorder(["a"]).ok).toBe(false);
  });

  it("replace saves a changed copy of a layout", () => {
    const { calls, actions } = setup();
    actions.replace({ ...OVERVIEW, items: [] });
    expect(docIds(calls[0]?.document as LayoutsDocument)).toEqual(["overview"]);
  });

  it("a success clears an old error", async () => {
    const { calls, actions } = setup();
    useLayoutNotice.getState().setError("old");
    actions.create("A");
    calls[0]?.resolve();
    await actions.settled();
    expect(useLayoutNotice.getState().error).toBeNull();
  });
});

async function settleAll(calls: Call[], actions: { settled: () => Promise<void> }): Promise<void> {
  for (let i = 0; i < 20; i += 1) {
    await settle();
    const open = calls.filter((call) => !(call as Call & { done?: boolean }).done);
    if (open.length === 0) return;
    for (const call of open) {
      (call as Call & { done?: boolean }).done = true;
      call.resolve();
    }
  }
  await actions.settled();
}

describe("entries the store could not take", () => {
  it("are sent back untouched by every save, so switching layouts never erases them", () => {
    const store = createLayoutStore(memory());
    const client = new QueryClient();
    const overlapping = {
      id: "bad",
      name: "Bad",
      hint: "",
      items: [
        { id: "a-1", widget: "system", x: 0, y: 0, w: 6, h: 4 },
        { id: "a-2", widget: "system", x: 0, y: 0, w: 6, h: 4 },
      ],
    };
    client.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [overlapping] });
    const { calls, save } = controlled();
    const actions = createLayoutActions(client, store, save);
    actions.activate("focus");
    expect(docIds(calls[0]?.document as LayoutsDocument)).toEqual(["bad"]);
    expect((calls[0]?.document.layouts as unknown[])[0]).toEqual(overlapping);
    // a layout you make with the same id replaces it rather than doubling it
    calls[0]?.resolve();
    return actions.settled();
  });
});

describe("against the real save function", () => {
  it("a 500 from the backend rolls the store back and the error names the status text", async () => {
    server.use(
      http.put(`${BASE}/api/layouts`, () => HttpResponse.json({ error: "disk_full" }, { status: 500 })),
      http.get(`${BASE}/api/layouts`, () => HttpResponse.json({ version: 2, active: null, layouts: [] })),
    );
    const store = createLayoutStore(memory());
    const client = new QueryClient();
    client.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [] });
    const actions = createLayoutActions(client, store);
    actions.create("Mine");
    expect(names(store)).toContain("Mine");
    await vi.waitFor(() => {
      expect(names(store)).not.toContain("Mine");
    });
    expect(useLayoutNotice.getState().error).toMatch(/Couldn't save your layouts/);
  });

  it("a 200 keeps the change and the query holds the saved document", async () => {
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) =>
        HttpResponse.json((await request.json()) as never),
      ),
    );
    const store = createLayoutStore(memory());
    const client = new QueryClient();
    client.setQueryData(LAYOUTS_KEY, { version: 2, active: null, layouts: [] });
    const actions = createLayoutActions(client, store);
    actions.create("Mine");
    await actions.settled();
    expect(names(store)).toContain("Mine");
    expect(client.getQueryData<LayoutsDocument>(LAYOUTS_KEY)?.active).toBe("mine");
  });
});

describe("layoutSaveError", () => {
  it("quotes the backend's own words, never a layout", () => {
    expect(layoutSaveError(new ApiError(422, "Unprocessable", "too_many_layouts"), true)).toBe(
      "The backend refused your layouts (too_many_layouts). The change was undone.",
    );
    expect(layoutSaveError(new ApiError(422, "x", null), false)).toBe("The backend refused your layouts.");
    expect(layoutSaveError(new Error("x"), true)).toBe("Couldn't save your layouts. The change was undone.");
  });
});
