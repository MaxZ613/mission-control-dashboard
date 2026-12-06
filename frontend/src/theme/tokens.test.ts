import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  ACCENTS,
  DENSITIES,
  THEMES,
  accentColors,
  densityValues,
  fixedTokens,
  themeColors,
  type AccentName,
  type ThemeName,
} from "./tokens";

type Decls = Record<string, string>;

/** Parses the flat rule blocks of tokens.css (no nesting, no @-rules) into selector -> declarations. */
function parseCss(source: string): Map<string, Decls> {
  const rules = new Map<string, Decls>();
  const stripped = source.replace(/\/\*[\s\S]*?\*\//g, "");
  for (const match of stripped.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selector = (match[1] ?? "").trim();
    const decls: Decls = rules.get(selector) ?? {};
    for (const decl of (match[2] ?? "").split(";")) {
      const colon = decl.indexOf(":");
      if (colon < 0) continue;
      decls[decl.slice(0, colon).trim()] = decl
        .slice(colon + 1)
        .replace(/\s+/g, " ")
        .trim();
    }
    rules.set(selector, decls);
  }
  return rules;
}

// Vitest blanks a `?raw` CSS import, so the file is read directly (Vitest runs from frontend/).
const rules = parseCss(readFileSync(path.join(process.cwd(), "src", "theme", "tokens.css"), "utf8"));
const norm = (value: string) =>
  value
    .replace(/\s+/g, " ")
    .replace(/\s*,\s*/g, ", ")
    .trim();

/** The cascade tokens.css produces for one theme and accent, in the order the browser applies it. */
function resolve(theme: ThemeName, accent: AccentName): Decls {
  const selectors = [
    ":root",
    theme === "light" ? ':root[data-theme="light"]' : "",
    `:root[data-accent="${accent}"]`,
    theme === "light" ? `:root[data-theme="light"][data-accent="${accent}"]` : "",
  ].filter(Boolean);
  return Object.assign({}, ...selectors.map((selector) => rules.get(selector) ?? {})) as Decls;
}

// WCAG 2.x relative luminance and contrast over sRGB colours with alpha.
type Rgba = [number, number, number, number];

function parseColor(value: string): Rgba {
  const hex = /^#([0-9a-f]{6})$/i.exec(value);
  if (hex?.[1]) {
    const n = parseInt(hex[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255, 1];
  }
  const rgba = /^rgba\(([^)]+)\)$/.exec(value);
  if (rgba?.[1]) {
    const [r, g, b, a] = rgba[1].split(",").map(Number) as [number, number, number, number];
    return [r, g, b, a];
  }
  throw new Error(`unsupported colour ${value}`);
}

function over(top: Rgba, below: Rgba): Rgba {
  const a = top[3];
  return [
    top[0] * a + below[0] * (1 - a),
    top[1] * a + below[1] * (1 - a),
    top[2] * a + below[2] * (1 - a),
    1,
  ];
}

function luminance([r, g, b]: Rgba): number {
  const [lr, lg, lb] = [r, g, b].map((channel) => {
    const c = channel / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  }) as [number, number, number];
  return 0.2126 * lr + 0.7152 * lg + 0.0722 * lb;
}

function ratio(a: Rgba, b: Rgba): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

const combos = THEMES.flatMap((theme) => ACCENTS.map((accent) => [theme, accent] as const));

describe("tokens.css and tokens.ts", () => {
  it.each(combos)("%s theme with the %s accent: every value matches", (theme, accent) => {
    const css = resolve(theme, accent);
    const colors = themeColors[theme];
    const accents = accentColors[theme][accent];
    const expected: Decls = {
      "--bg": colors.bg,
      "--glow": colors.glow,
      "--side": colors.side,
      "--card": colors.card,
      "--card-border": colors.cardBorder,
      "--shadow": colors.shadow,
      "--text": colors.text,
      "--muted": colors.muted,
      "--track": colors.track,
      "--hover": colors.hover,
      "--accent2": colors.accent2,
      "--amber": colors.amber,
      "--red": colors.red,
      "--green": colors.green,
      "--bg-tests": colors.bgTests,
      "--ring-neutral": colors.ringNeutral,
      "--knob": colors.knob,
      "--chip-alpha": colors.chipAlpha,
      "--accent": accents.accent,
      "--chip-text": accents.chipText,
      "--on-accent": accents.onAccent,
    };
    for (const [name, value] of Object.entries(expected)) {
      expect(norm(css[name] ?? "<missing>"), `${name} (${theme}, ${accent})`).toBe(norm(value));
    }
  });

  it.each(DENSITIES)("the %s density and the fixed tokens match", (density) => {
    const block = rules.get(`:root[data-density="${density}"]`) ?? {};
    const values = densityValues[density];
    expect(block["--radius-card"]).toBe(values.radiusCard);
    expect(block["--pad-card"]).toBe(values.padCard);
    expect(block["--pad-card-x"]).toBe(values.padCard.split(" ")[1]); // the horizontal half, for the scrolling card body
    expect(block["--gap"]).toBe(values.gap);
    expect(block["--fs-base"]).toBe(values.fsBase);
    // The comfortable values are also the :root defaults.
    if (density === "comfortable") {
      const root = rules.get(":root") ?? {};
      expect(root["--radius-card"]).toBe(values.radiusCard);
      expect(root["--gap"]).toBe(values.gap);
    }
    const root = rules.get(":root") ?? {};
    const camelToKebab = (key: string) => "--" + key.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`);
    for (const [key, value] of Object.entries(fixedTokens)) {
      expect(root[camelToKebab(key).replace("--fs-", "--fs-")], key).toBe(value);
    }
  });

  it("defines the focus ring and the chip", () => {
    const root = rules.get(":root") ?? {};
    expect(root["--focus-ring"]).toBe("2px solid var(--accent)");
    expect(root["--chip"]).toContain("color-mix(in srgb, var(--accent) var(--chip-alpha), transparent)");
  });
});

describe("contrast (WCAG, plan §4: at least 4.5:1)", () => {
  it.each(THEMES)("%s theme: text and muted on a card over the background", (theme) => {
    const colors = themeColors[theme];
    const card = over(parseColor(colors.card), parseColor(colors.bg));
    expect(ratio(parseColor(colors.text), card)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(parseColor(colors.muted), card)).toBeGreaterThanOrEqual(4.5);
    // Also directly on the window background (the sidebar and the page header sit there).
    const side = over(parseColor(colors.side), parseColor(colors.bg));
    expect(ratio(parseColor(colors.text), side)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(parseColor(colors.muted), side)).toBeGreaterThanOrEqual(4.5);
  });

  it.each(combos)(
    "%s theme, %s accent: chip text on the chip, and button text on the accent",
    (theme, accent) => {
      const colors = themeColors[theme];
      const accents = accentColors[theme][accent];
      const card = over(parseColor(colors.card), parseColor(colors.bg));
      const alpha = parseFloat(colors.chipAlpha) / 100;
      const [r, g, b] = parseColor(accents.accent);
      const chip = over([r, g, b, alpha], card);
      expect(ratio(parseColor(accents.chipText), chip)).toBeGreaterThanOrEqual(4.5);
      expect(ratio(parseColor(accents.onAccent), parseColor(accents.accent))).toBeGreaterThanOrEqual(4.5);
    },
  );

  it.each(combos)("%s theme, %s accent: status colours are legible on a card", (theme) => {
    const colors = themeColors[theme];
    const card = over(parseColor(colors.card), parseColor(colors.bg));
    for (const tone of [colors.green, colors.amber, colors.red]) {
      expect(ratio(parseColor(tone), card)).toBeGreaterThanOrEqual(4.5);
    }
  });

  it.each(THEMES)("%s theme: the background-work rings are visible on a card and tell apart", (theme) => {
    // 5.2 BG: non-text UI (WCAG 1.4.11): at least 3:1 on the card; the two rings differ from each other too
    const colors = themeColors[theme];
    const card = over(parseColor(colors.card), parseColor(colors.bg));
    expect(ratio(parseColor(colors.bgTests), card)).toBeGreaterThanOrEqual(3);
    expect(ratio(parseColor(colors.ringNeutral), card)).toBeGreaterThanOrEqual(3);
    expect(colors.bgTests).not.toBe(colors.ringNeutral);
    expect(colors.bgTests).not.toBe(colors.green); // blue, so it never reads as the green "ok" (ETA fix round)
  });
});
