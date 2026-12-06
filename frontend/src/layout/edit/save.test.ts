import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { createQueryClient } from "@/api/DataProvider";
import { server } from "@/test/server";
import { layoutActionsFor } from "../actions";
import { LAYOUTS_KEY } from "../api";
import { OVERVIEW, PRESETS } from "../presets";
import { toWireLayout, type Layout, type LayoutItem } from "../schema";
import { useLayoutStore } from "../store";
import { cachedDocument, presetItems, unreadableSavedCount } from "./save";

const BASE = "http://127.0.0.1:8000";
const mine: Layout = {
  id: "mine",
  name: "Mine",
  hint: "My own",
  version: 2,
  items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }],
};
const moved = (items: readonly LayoutItem[]) => items.filter((i) => i.id !== "news-1");
const EMPTY = { version: 2 as const, active: null, layouts: [] };

beforeEach(() => {
  useLayoutStore.setState({ layouts: [...PRESETS], activeId: "overview" });
});
afterEach(() => {
  useLayoutStore.setState({ layouts: [...PRESETS], activeId: "overview" });
});

describe("presetItems", () => {
  it("is the shipped cards of a preset, and null for a layout of your own", () => {
    expect(presetItems(OVERVIEW)).toBe(OVERVIEW.items);
    expect(presetItems(mine)).toBeNull();
  });
});

describe("unreadableSavedCount", () => {
  it("counts the unreadable saved entries of one layout id, and ignores a missing document", () => {
    expect(unreadableSavedCount(undefined, "bad")).toBe(0);
    const good = toWireLayout(mine);
    const overlapping = {
      ...toWireLayout(mine),
      id: "bad",
      items: [
        { id: "a-1", widget: "system", x: 0, y: 0, w: 6, h: 4 },
        { id: "b-1", widget: "weather", x: 3, y: 0, w: 6, h: 4 },
      ],
    };
    const document = { version: 2 as const, active: null, layouts: [good, overlapping, 5, null] };
    expect(unreadableSavedCount(document, "mine")).toBe(0);
    expect(unreadableSavedCount(document, "bad")).toBe(1);
    expect(unreadableSavedCount(document, "other")).toBe(0);
  });
});

describe("cachedDocument", () => {
  it("is what the query cache holds", () => {
    const client = createQueryClient();
    expect(cachedDocument(client)).toBeUndefined();
    client.setQueryData(LAYOUTS_KEY, EMPTY);
    expect(cachedDocument(client)).toBe(EMPTY);
  });
});

describe("Done saves through the layout queue (commit)", () => {
  const echo = () =>
    http.put(`${BASE}/api/layouts`, async ({ request }) => HttpResponse.json(await request.json()));

  it("PUTs the document with the draft and the store shows it", async () => {
    const sent: { body: { layouts: { id: string; items: unknown[] }[] } | null } = { body: null };
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        sent.body = (await request.json()) as typeof sent.body;
        return HttpResponse.json(sent.body);
      }),
    );
    const client = createQueryClient();
    client.setQueryData(LAYOUTS_KEY, EMPTY);
    const result = await layoutActionsFor(client).commit({ ...OVERVIEW, items: moved(OVERVIEW.items) });
    expect(result).toEqual({ ok: true });
    expect(sent.body?.layouts).toHaveLength(1);
    expect(sent.body?.layouts[0]?.items).toHaveLength(OVERVIEW.items.length - 1);
    const overview = useLayoutStore.getState().layouts.find((l) => l.id === "overview");
    expect(overview?.items).toHaveLength(OVERVIEW.items.length - 1);
    expect(client.getQueryData(LAYOUTS_KEY)).toMatchObject({ version: 2 });
  });

  it("saving the shipped cards again drops the preset's override from the document", async () => {
    const edited = { ...OVERVIEW, items: moved(OVERVIEW.items) };
    useLayoutStore.setState({ layouts: [edited, ...PRESETS.slice(1)] });
    const sent: { body: { layouts: unknown[] } | null } = { body: null };
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        sent.body = (await request.json()) as typeof sent.body;
        return HttpResponse.json(sent.body);
      }),
    );
    const client = createQueryClient();
    client.setQueryData(LAYOUTS_KEY, EMPTY);
    expect(await layoutActionsFor(client).commit(OVERVIEW)).toEqual({ ok: true });
    expect(sent.body?.layouts).toEqual([]);
    expect(useLayoutStore.getState().layouts.find((l) => l.id === "overview")).toEqual(OVERVIEW);
  });

  it("a refused save reports the failure and puts the store back", async () => {
    server.use(
      http.put(`${BASE}/api/layouts`, () =>
        HttpResponse.json({ detail: { message: "invalid layouts", error: "x" } }, { status: 422 }),
      ),
      http.get(`${BASE}/api/layouts`, () => HttpResponse.json(EMPTY)),
    );
    const client = createQueryClient();
    client.setQueryData(LAYOUTS_KEY, EMPTY);
    const before = useLayoutStore.getState().layouts;
    const result = await layoutActionsFor(client).commit({ ...OVERVIEW, items: moved(OVERVIEW.items) });
    expect(result.ok).toBe(false);
    expect(useLayoutStore.getState().layouts).toEqual(before);
  });

  it("is refused while the saved layouts have not loaded (nothing is sent)", async () => {
    server.use(echo());
    const result = await layoutActionsFor(createQueryClient()).commit({
      ...OVERVIEW,
      items: moved(OVERVIEW.items),
    });
    expect(result.ok).toBe(false);
  });

  it("a later failing operation rolls back only itself, not the saved edit", async () => {
    let puts = 0;
    server.use(
      http.put(`${BASE}/api/layouts`, async ({ request }) => {
        puts += 1;
        return puts === 1
          ? HttpResponse.json(await request.json())
          : HttpResponse.json({ detail: { message: "no", error: "x" } }, { status: 422 });
      }),
      http.get(`${BASE}/api/layouts`, () => HttpResponse.json(EMPTY)),
    );
    useLayoutStore.setState({ layouts: [...PRESETS, mine] });
    const client = createQueryClient();
    client.setQueryData(LAYOUTS_KEY, EMPTY);
    const actions = layoutActionsFor(client);
    const edited = [{ ...mine.items[0], w: 5 } as LayoutItem];
    expect((await actions.commit({ ...mine, items: edited })).ok).toBe(true);
    expect(actions.rename("mine", "Renamed").ok).toBe(true);
    await actions.settled();
    const held = useLayoutStore.getState().layouts.find((l) => l.id === "mine");
    expect(held?.name).toBe("Mine");
    expect(held?.items[0]?.w).toBe(5);
  });
});
