import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MAX_REMEMBERED,
  NO_CHOICES,
  readChoices,
  readValue,
  rememberChoice,
  rememberValue,
  useRemembered,
} from "./remembered";

const KEY = "mc.test.remembered.v1";

beforeEach(() => {
  globalThis.localStorage.clear();
});
afterEach(() => {
  vi.restoreAllMocks();
});

describe("remembered choices (s4-ui M4: RunTree's storage, parameterised by key)", () => {
  it("nothing stored is no choices; a choice is stored as JSON under its key", () => {
    expect(readChoices(KEY)).toBe(NO_CHOICES);
    rememberChoice(KEY, "tools", true);
    expect(globalThis.localStorage.getItem(KEY)).toBe('{"tools":true}');
    expect(readChoices(KEY)).toEqual({ tools: true });
    rememberChoice(KEY, "tools", false);
    expect(readChoices(KEY)).toEqual({ tools: false });
  });

  it("a planted or broken value is ignored, entry by entry", () => {
    globalThis.localStorage.setItem(KEY, '{"ok":true,"bad":"yes","<img>":true}');
    expect(readChoices(KEY)).toEqual({ ok: true });
    globalThis.localStorage.setItem(KEY, "{not json");
    expect(readChoices(KEY)).toEqual({});
    globalThis.localStorage.setItem(KEY, "[true]");
    expect(readChoices(KEY)).toEqual({});
  });

  it("keeps the newest choices only (the oldest go first; a changed choice counts as new)", () => {
    for (let i = 0; i < 4; i++) rememberChoice(KEY, `id${String(i)}`, true, 3);
    expect(Object.keys(readChoices(KEY))).toEqual(["id1", "id2", "id3"]);
    rememberChoice(KEY, "id1", false, 3);
    expect(Object.keys(readChoices(KEY))).toEqual(["id2", "id3", "id1"]);
    expect(MAX_REMEMBERED).toBe(300);
  });

  it("blocked storage: nothing remembered on reading, and a choice still holds for the session", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(readChoices(KEY)).toEqual({});
    rememberChoice(KEY, "tools", true);
    expect(readChoices(KEY)).toEqual({ tools: true });
  });

  it("useRemembered: the fallback until a choice, then the choice, shared by every user of the key", () => {
    const a = renderHook(() => useRemembered(KEY, "history", false));
    const b = renderHook(() => useRemembered(KEY, "history", false));
    expect(a.result.current[0]).toBe(false);
    act(() => {
      a.result.current[1](true);
    });
    expect(a.result.current[0]).toBe(true);
    expect(b.result.current[0]).toBe(true);
  });
});

describe("one remembered word (the Settings tab)", () => {
  const TABS = ["general", "launch"] as const;

  it("reads back a word it wrote; anything else is null", () => {
    expect(readValue(KEY, TABS)).toBeNull();
    rememberValue(KEY, "launch");
    expect(globalThis.localStorage.getItem(KEY)).toBe('"launch"');
    expect(readValue(KEY, TABS)).toBe("launch");
    globalThis.localStorage.setItem(KEY, '"elsewhere"');
    expect(readValue(KEY, TABS)).toBeNull();
    globalThis.localStorage.setItem(KEY, "{broken");
    expect(readValue(KEY, TABS)).toBeNull();
    globalThis.localStorage.setItem(KEY, "7");
    expect(readValue(KEY, TABS)).toBeNull();
  });

  it("blocked storage keeps the word for the session; a later successful write wins", () => {
    const set = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    rememberValue(KEY, "launch");
    expect(readValue(KEY, TABS)).toBe("launch");
    set.mockRestore();
    rememberValue(KEY, "general");
    expect(readValue(KEY, TABS)).toBe("general");
  });
});
