import { describe, expect, it } from "vitest";
import { AGENTS_VIEW_KEY, createAgentsViewStore } from "./agentsView";

function memory(initial: Record<string, string> = {}) {
  const data = new Map(Object.entries(initial));
  return {
    data,
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => {
      data.set(key, value);
    },
    removeItem: (key: string) => {
      data.delete(key);
    },
  };
}

describe("the remembered Agents view (mc.agents-view.v1)", () => {
  it("starts on the page, not open, and saves each change", () => {
    const storage = memory();
    const store = createAgentsViewStore(storage);
    expect(store.getState()).toMatchObject({ mode: "page", onPage: false });
    store.getState().setMode("grid");
    store.getState().setOnPage(true);
    expect(JSON.parse(storage.data.get(AGENTS_VIEW_KEY) ?? "{}")).toEqual({
      state: { mode: "grid", onPage: true },
      version: 1,
    });
    expect(createAgentsViewStore(storage).getState()).toMatchObject({ mode: "grid", onPage: true });
  });

  it.each([
    ["not JSON", "{oops"],
    ["empty", ""],
    ["plain text", "grid"],
    ["JSON null", "null"],
    ["a JSON array", "[]"],
    ["a JSON string", JSON.stringify("grid")],
    ["a null state", JSON.stringify({ state: null, version: 1 })],
    ["a wrong shape", JSON.stringify({ state: 7, version: 1 })],
    ["unknown values", JSON.stringify({ state: { mode: "tiles", onPage: "yes" }, version: 1 })],
  ])("%s gives the defaults", (_name, raw) => {
    const store = createAgentsViewStore(memory({ [AGENTS_VIEW_KEY]: raw }));
    expect(store.getState()).toMatchObject({ mode: "page", onPage: false });
  });

  it("non-JSON saved data is replaced by the next choice", () => {
    const storage = memory({ [AGENTS_VIEW_KEY]: "{oops" });
    const store = createAgentsViewStore(storage);
    store.getState().setMode("grid");
    expect(JSON.parse(storage.data.get(AGENTS_VIEW_KEY) ?? "{}")).toEqual({
      state: { mode: "grid", onPage: false },
      version: 1,
    });
  });

  it("a bad field falls back alone", () => {
    const raw = JSON.stringify({ state: { mode: "grid", onPage: 1 }, version: 1 });
    expect(createAgentsViewStore(memory({ [AGENTS_VIEW_KEY]: raw })).getState()).toMatchObject({
      mode: "grid",
      onPage: false,
    });
  });

  it("blocked storage (every call throws) still works in memory, never throws", () => {
    const boom = () => {
      throw new Error("blocked");
    };
    const store = createAgentsViewStore({ getItem: boom, setItem: boom, removeItem: boom });
    store.getState().setMode("grid");
    expect(store.getState().mode).toBe("grid");
  });
});
