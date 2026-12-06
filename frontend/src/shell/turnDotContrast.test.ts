import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { THEMES, themeColors } from "@/theme/tokens";

// SS fix round (review finding 8): the sidebar's lavender "your turn" dot is a non-text signal, so it needs 3:1 against
// the row it sits on (WCAG 1.4.11), in both themes, on a plain row and on the active (or hovered) row. The active row's
// accent is only a 3 px bar at its left edge, away from the dot, so the accent colour never sits under it. The colour is
// read from the stylesheet itself, so a change there is checked here.

type Rgb = readonly [number, number, number];

// (the tests run from the front end folder; jsdom makes import.meta.url an http URL)
const css = readFileSync(resolve(process.cwd(), "src/shell/shell.module.css"), "utf8");

function hex(value: string): Rgb {
  const digits = /^#([0-9a-f]{6})$/i.exec(value.trim())?.[1];
  if (digits === undefined) throw new Error(`not a #rrggbb colour: ${value}`);
  return [0, 2, 4].map((at) => parseInt(digits.slice(at, at + 2), 16)) as unknown as Rgb;
}

/** A colour with its alpha: `#rrggbb` (opaque) or `rgba(r, g, b, a)`. */
function colour(value: string): { rgb: Rgb; alpha: number } {
  const rgba = /^rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)$/.exec(value.trim());
  if (rgba === null) return { rgb: hex(value), alpha: 1 };
  return { rgb: [Number(rgba[1]), Number(rgba[2]), Number(rgba[3])], alpha: Number(rgba[4]) };
}

const over = (top: string, under: Rgb): Rgb => {
  const { rgb, alpha } = colour(top);
  return rgb.map((c, i) => c * alpha + (under[i] as number) * (1 - alpha)) as unknown as Rgb;
};

const mix = (a: Rgb, b: Rgb, share: number): Rgb =>
  a.map((c, i) => c * share + (b[i] as number) * (1 - share)) as unknown as Rgb;

function luminance(rgb: Rgb): number {
  const [r, g, b] = rgb.map((c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  }) as unknown as Rgb;
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

const contrast = (a: Rgb, b: Rgb): number => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
};

/** The dot's colour as the stylesheet draws it: `--turn` mixed with the theme's text colour. */
function dotIn(theme: (typeof THEMES)[number]): Rgb {
  const block = /\.turn-dot\s*\{([^}]*)\}/.exec(css)?.[1] ?? "";
  const turn = /--turn:\s*(#[0-9a-f]{6})/i.exec(block)?.[1];
  const share = /color-mix\(in srgb, var\(--turn\) (\d+)%, var\(--text\)\)/.exec(block)?.[1];
  if (turn === undefined || share === undefined) throw new Error("the .turn-dot rule has changed shape");
  return mix(hex(turn), hex(themeColors[theme].text), Number(share) / 100);
}

describe("the lavender dot's contrast", () => {
  it.each(THEMES.flatMap((theme) => (["plain", "active"] as const).map((row) => [theme, row] as const)))(
    "%s theme, %s row: at least 3:1",
    (theme, row) => {
      const t = themeColors[theme];
      const sidebar = over(t.side, hex(t.bg));
      const background = row === "active" ? over(t.hover, sidebar) : sidebar;
      expect(contrast(dotIn(theme), background)).toBeGreaterThanOrEqual(3);
    },
  );
});
