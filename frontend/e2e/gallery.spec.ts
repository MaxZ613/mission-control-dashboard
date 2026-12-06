import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { accentColors } from "../src/theme/tokens";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-02");

async function openGallery(page: Page, errors: string[] = []) {
  page.on("console", (message) => {
    if (message.type() === "error" || message.type() === "warning") errors.push(message.text());
  });
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("/gallery.html");
  await expect(page.getByRole("heading", { name: "Component gallery" })).toBeVisible();
}

const setTheme = (page: Page, name: "Dark" | "Light") =>
  page.getByRole("radiogroup", { name: "Theme" }).getByRole("radio", { name }).click();

const cssVar = (page: Page, name: string) =>
  page.evaluate((n) => getComputedStyle(document.documentElement).getPropertyValue(n).trim(), name);

test("the gallery loads with no console errors or warnings", async ({ page }) => {
  const errors: string[] = [];
  await openGallery(page, errors);
  await expect(page.getByRole("region", { name: "System" })).toBeVisible();
  await page.waitForLoadState("networkidle");
  expect(errors).toEqual([]);
});

test("switching theme and accent changes the attributes and the computed --accent", async ({ page }) => {
  await openGallery(page);
  const html = page.locator("html");
  await expect(html).toHaveAttribute("data-theme", "dark");
  expect(await cssVar(page, "--accent")).toBe(accentColors.dark.cyan.accent);

  await setTheme(page, "Light");
  await expect(html).toHaveAttribute("data-theme", "light");
  expect(await cssVar(page, "--accent")).toBe(accentColors.light.cyan.accent);

  await page.getByRole("radio", { name: "Violet" }).click();
  await expect(html).toHaveAttribute("data-accent", "violet");
  expect(await cssVar(page, "--accent")).toBe(accentColors.light.violet.accent);

  await setTheme(page, "Dark");
  expect(await cssVar(page, "--accent")).toBe(accentColors.dark.violet.accent);

  await page.getByRole("radio", { name: "Compact" }).click();
  await expect(html).toHaveAttribute("data-density", "compact");
  expect(await cssVar(page, "--gap")).toBe("14px");
});

for (const theme of ["Dark", "Light"] as const) {
  test(`axe finds no serious or critical violations (${theme})`, async ({ page }) => {
    await openGallery(page);
    await setTheme(page, theme);
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme.toLowerCase());
    // Let the 0.3 s theme transition finish so contrast is measured on the final colours.
    await page.waitForFunction(() => document.getAnimations().length === 0);
    const results = await new AxeBuilder({ page }).analyze();
    const serious = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(serious.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`)).toEqual([]);
  });
}

test("Tab reaches every control, and each stop has a visible focus ring", async ({ page }) => {
  await openGallery(page);
  const expected = await page.evaluate(() => {
    const stamp = (el: Element, i: number) => {
      el.setAttribute("data-probe", String(i));
    };
    const controls = [...document.querySelectorAll<HTMLElement>("button, [role=switch]")].filter(
      (el) => !(el as HTMLButtonElement).disabled && el.getAttribute("role") !== "radio",
    );
    const groups = [...document.querySelectorAll("[role=radiogroup]")];
    controls.forEach(stamp);
    return { controls: controls.length, groups: groups.length };
  });
  expect(expected.controls).toBeGreaterThan(8);

  const stops: {
    isBody: boolean;
    probe: string | null;
    outlineStyle: string;
    outlineWidth: number;
    group: string | null;
  }[] = [];
  for (let i = 0; i < 70; i++) {
    await page.keyboard.press("Tab");
    const stop = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement;
      const style = getComputedStyle(el);
      return {
        isBody: el === document.body,
        probe: el.getAttribute("data-probe"),
        outlineStyle: style.outlineStyle,
        outlineWidth: parseFloat(style.outlineWidth),
        group: el.closest("[role=radiogroup]")?.getAttribute("aria-label") ?? null,
      };
    });
    // After the last control focus leaves the page (the body); only real stops are checked.
    if (!stop.isBody) stops.push(stop);
  }
  // Every stamped control was a tab stop (radios are covered by their group below).
  const seen = new Set(stops.map((s) => s.probe).filter((p) => p !== null));
  expect(seen.size).toBe(expected.controls);
  const groups = new Set(stops.map((s) => s.group).filter((g) => g !== null));
  expect(groups.size).toBe(expected.groups);
  for (const stop of stops) {
    expect(stop.outlineStyle).not.toBe("none");
    expect(stop.outlineWidth).toBeGreaterThanOrEqual(2);
  }
});

for (const width of [1440, 720]) {
  for (const theme of ["Dark", "Light"] as const) {
    test(`screenshot at ${String(width)} px, ${theme}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await openGallery(page);
      await setTheme(page, theme);
      await page.waitForFunction(() => document.getAnimations().length === 0);
      await page.screenshot({
        path: path.join(SHOTS, `gallery-${String(width)}-${theme.toLowerCase()}.png`),
        fullPage: true,
      });
    });
  }
}
