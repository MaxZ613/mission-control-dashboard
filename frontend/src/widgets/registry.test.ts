import { describe, expect, it, vi } from "vitest";
import { Fragment, createElement } from "react";
import { allWidgets, collectWidgets, getWidget, validateDefinition } from "./registry";
import { CATEGORY_NAMES, defineWidget, WIDGET_CATEGORIES, type WidgetDefinition } from "./types";
import example from "./__example__";

const valid = (patch: Record<string, unknown> = {}): unknown => ({
  ...example,
  id: "demo",
  ...patch,
});

describe("validateDefinition", () => {
  it("accepts a definition whose id equals its folder", () => {
    expect(validateDefinition(valid(), "demo")).toMatchObject({ id: "demo", title: "Example" });
  });

  it.each([
    ["the id is not the folder name", valid({ id: "other" }), /must equal the folder name "demo"/],
    ["the id is missing", valid({ id: undefined }), /must equal the folder name/],
    ["it is not an object", "widget", /not a widget definition/],
    ["the title is empty", valid({ title: " " }), /title/],
    ["sources is empty", valid({ sources: [] }), /sources must be/],
    ["a source key does not exist", valid({ sources: ["finance", "nope"] }), /sources must be/],
    ["privacy is unknown", valid({ privacy: "all" }), /privacy must be/],
    ["there is no component", valid({ Component: undefined }), /Component/],
    ["meta is not a function", valid({ meta: "text" }), /meta must be a function/],
    ["the category is missing", valid({ category: undefined }), /category must be one of/],
    ["the category is unknown", valid({ category: "games" }), /category must be one of/],
    ["the category is not text", valid({ category: 2 }), /category must be one of/],
    ["the description is empty", valid({ description: " " }), /description must be/],
    ["the description is not text", valid({ description: 3 }), /description must be/],
    ["the description is over 80 characters", valid({ description: "x".repeat(81) }), /description must be/],
    ["defaultSize is not a size", valid({ defaultSize: { w: 4 } }), /defaultSize must be/],
    ["minSize is not a size", valid({ minSize: { w: 0, h: 1 } }), /minSize must be/],
    ["defaultSize.w is over 12", valid({ defaultSize: { w: 13, h: 2 } }), /between 1 and 12/],
    ["minSize is wider than defaultSize", valid({ minSize: { w: 5, h: 1 } }), /minSize must not exceed/],
    ["minSize is taller than defaultSize", valid({ minSize: { w: 3, h: 3 } }), /minSize must not exceed/],
  ])("refuses it when %s", (_why, candidate, reason) => {
    const result = validateDefinition(candidate, "demo");
    expect(typeof result).toBe("string");
    expect(result).toMatch(reason);
  });

  it("accepts the edges: a full-width widget, and minSize equal to defaultSize", () => {
    expect(
      validateDefinition(valid({ defaultSize: { w: 12, h: 1 }, minSize: { w: 12, h: 1 } }), "demo"),
    ).toMatchObject({ id: "demo" });
  });

  it("accepts an 80-character description, and none", () => {
    expect(validateDefinition(valid({ description: "x".repeat(80) }), "demo")).toMatchObject({ id: "demo" });
    expect(validateDefinition(valid({ description: undefined }), "demo")).toMatchObject({ id: "demo" });
  });

  it("accepts a memo-style component object", () => {
    const Memo = { $$typeof: Symbol.for("react.memo"), type: () => createElement(Fragment) };
    expect(validateDefinition(valid({ Component: Memo }), "demo")).toMatchObject({ id: "demo" });
  });
});

describe("collectWidgets", () => {
  it("collects each folder's default export, so a new widget is added with a folder and no shared file", () => {
    const report = vi.fn();
    const found = collectWidgets({ "./__example__/index.ts": { default: example } }, report);
    expect(found.get("__example__")).toBe(example);
    expect(report).not.toHaveBeenCalled();
  });

  it("collects the example from the real glob of its folder (the same call shape the registry uses)", () => {
    const modules = import.meta.glob("./__example__/index.ts", { eager: true });
    expect([...collectWidgets(modules).keys()]).toEqual(["__example__"]);
  });

  it("leaves an invalid definition out and reports it once, never throwing", () => {
    const report = vi.fn();
    const bad = { default: valid({ id: "wrong" }) };
    const ok = { default: valid({ id: "fine" }) };
    const found = collectWidgets({ "./demo/index.ts": bad, "./fine/index.ts": ok }, report);
    expect([...found.keys()]).toEqual(["fine"]);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report).toHaveBeenCalledWith("widget demo", expect.stringContaining("folder name"));

    collectWidgets({ "./demo/index.ts": bad }, report); // the same widget again: still once
    expect(report).toHaveBeenCalledTimes(1);
  });

  it("reports a module with no default export", () => {
    const report = vi.fn();
    expect(collectWidgets({ "./empty/index.ts": {} }, report).size).toBe(0);
    expect(collectWidgets({ "./nothing/index.ts": 5 }, report).size).toBe(0);
    expect(report).toHaveBeenCalledTimes(2);
  });
});

describe("the app's registry", () => {
  it("never loads the test-only example, and every widget it does hold passes validation", () => {
    expect(getWidget("__example__")).toBeUndefined();
    expect(getWidget("no-such-widget")).toBeUndefined();
    for (const definition of allWidgets()) {
      // every shipped widget describes itself for the picker
      expect(definition.description ?? "").not.toBe("");
      expect(validateDefinition(definition, definition.id)).toBe(definition);
    }
  });

  it("wi-j4: every widget declares a known picker category, and each sits in the group the idea gives it", () => {
    for (const definition of allWidgets()) expect(WIDGET_CATEGORIES).toContain(definition.category);
    const groups = Object.fromEntries(
      WIDGET_CATEGORIES.map((category) => [
        category,
        allWidgets()
          .filter((w) => w.category === category)
          .map((w) => w.id),
      ]),
    );
    expect(groups).toEqual({
      agents: [
        "agents-attention",
        "agents-status",
        "agents-usage",
        "ai-spend",
        "overnight-report",
        "quick-launch",
      ],
      projects: ["deadlines", "git", "log", "stages", "tests"],
      "markets-news": ["hn", "markets", "news"],
      system: ["system", "weather"],
    });
    expect(WIDGET_CATEGORIES.map((category) => CATEGORY_NAMES[category])).toEqual([
      "Agents",
      "Projects",
      "Markets and news",
      "System",
    ]);
  });
});

describe("defineWidget", () => {
  it("returns the definition as given, typed for the registry", () => {
    const definition: WidgetDefinition = defineWidget({
      id: "x",
      title: "X",
      category: "system",
      sources: ["system"],
      defaultSize: { w: 5, h: 2 },
      minSize: { w: 3, h: 1 },
      privacy: "none",
      Component: () => null,
    });
    expect(definition.id).toBe("x");
  });
});

describe("validateDefinition: the optional settings spec", () => {
  const spec = (patch: Record<string, unknown> = {}) => ({
    schema: { safeParse: () => ({ success: true }) },
    fields: [{ kind: "toggle", key: "on", label: "On" }],
    ...patch,
  });
  const withSettings = (settings: unknown): unknown => valid({ settings });

  it("accepts a widget with no settings and one with a good spec", () => {
    expect(validateDefinition(valid(), "demo")).not.toBeTypeOf("string");
    expect(validateDefinition(withSettings(spec()), "demo")).toMatchObject({ id: "demo" });
  });

  it("accepts every field kind", () => {
    const fields = [
      { kind: "symbolList", key: "a", label: "A", max: 3 },
      { kind: "location", key: "b", label: "B" },
      { kind: "text", key: "c", label: "C" },
      { kind: "number", key: "d", label: "D" },
      { kind: "select", key: "e", label: "E", options: [{ value: "x", label: "X" }] },
      { kind: "toggle", key: "f", label: "F" },
    ];
    expect(validateDefinition(withSettings(spec({ fields })), "demo")).not.toBeTypeOf("string");
  });

  it.each([
    ["settings is not an object", "yes", /settings must be/],
    ["there is no schema", spec({ schema: undefined }), /settings.schema/],
    ["the schema has no safeParse", spec({ schema: {} }), /settings.schema/],
    ["there are no fields", spec({ fields: [] }), /non-empty list/],
    ["fields is not a list", spec({ fields: "x" }), /non-empty list/],
    [
      "a field kind is unknown",
      spec({ fields: [{ kind: "slider", key: "a", label: "A" }] }),
      /kinds must be one of/,
    ],
    ["a field is not an object", spec({ fields: ["x"] }), /kinds must be one of/],
    ["a field has no key", spec({ fields: [{ kind: "toggle", label: "A" }] }), /key and a label/],
    ["a field has no label", spec({ fields: [{ kind: "toggle", key: "a", label: " " }] }), /key and a label/],
    [
      "two fields share a key",
      spec({
        fields: [
          { kind: "toggle", key: "a", label: "A" },
          { kind: "text", key: "a", label: "B" },
        ],
      }),
      /used twice/,
    ],
    [
      "a select has no options",
      spec({ fields: [{ kind: "select", key: "a", label: "A", options: [] }] }),
      /needs options/,
    ],
    [
      "a symbolList has no max",
      spec({ fields: [{ kind: "symbolList", key: "a", label: "A" }] }),
      /positive integer max/,
    ],
    [
      "a symbolList max is 0",
      spec({ fields: [{ kind: "symbolList", key: "a", label: "A", max: 0 }] }),
      /positive integer max/,
    ],
  ])("refuses a definition when %s", (_name, settings, reason) => {
    expect(validateDefinition(withSettings(settings), "demo")).toEqual(expect.stringMatching(reason));
  });

  it("the real Markets and Weather specs are valid (they are in the registry)", () => {
    expect(getWidget("markets")?.settings?.fields.map((field) => field.kind)).toEqual(["symbolList"]);
    expect(getWidget("weather")?.settings?.fields.map((field) => field.kind)).toEqual(["location"]);
  });
});
