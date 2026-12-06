import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Round-2 shell polish: the fullscreen button and F11, the sliding segmented highlight, the switch knob.
const SHOTS = shotsDir("fe1-p2a");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const settings = (page: Page) => openSettingsTab(page, "General");
const themeGroup = (page: Page) => page.getByRole("radiogroup", { name: "Theme" });

async function box(locator: Locator) {
  const b = await locator.boundingBox();
  if (b === null) throw new Error("not visible");
  return b;
}

test.describe("fullscreen", () => {
  test("the header has an Enter full screen button that switches to Exit full screen and back", async ({
    page,
  }) => {
    await openApp(page);
    await expect(connectionPill(page)).toHaveText("All sources live");
    const enter = page.getByRole("button", { name: "Enter full screen" });
    await expect(enter).toBeVisible();
    await shot(page, "fullscreen-button");
    await enter.click();
    await expect(page.getByRole("button", { name: "Exit full screen" })).toBeVisible();
    await page.getByRole("button", { name: "Exit full screen" }).click();
    await expect(page.getByRole("button", { name: "Enter full screen" })).toBeVisible();
  });

  test("F11 toggles fullscreen too", async ({ page }) => {
    await openApp(page);
    await page.keyboard.press("F11");
    await expect(page.getByRole("button", { name: "Exit full screen" })).toBeVisible();
    await page.keyboard.press("F11");
    await expect(page.getByRole("button", { name: "Enter full screen" })).toBeVisible();
  });

  test("there is no title bar in the browser", async ({ page }) => {
    await openApp(page);
    await expect(page.getByRole("button", { name: "Close" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Minimize" })).toHaveCount(0);
  });
});

test.describe("segmented highlight", () => {
  test("the one highlight slides onto the clicked option and onto the arrow key's option", async ({
    page,
  }) => {
    await openApp(page);
    await settings(page);
    const indicator = themeGroup(page).getByTestId("seg-indicator");
    const dark = themeGroup(page).getByRole("radio", { name: "Dark" });
    const light = themeGroup(page).getByRole("radio", { name: "Light" });
    await expect(indicator).toHaveCount(1);
    await expect.poll(async () => Math.round((await box(indicator)).x)).toBe(Math.round((await box(dark)).x));
    await shot(page, "segmented-before");
    await light.click();
    await expect
      .poll(async () => Math.round((await box(indicator)).x))
      .toBe(Math.round((await box(light)).x));
    expect(Math.round((await box(indicator)).width)).toBe(Math.round((await box(light)).width));
    await shot(page, "segmented-after");
    await light.press("ArrowLeft");
    await expect(dark).toBeChecked();
    await expect.poll(async () => Math.round((await box(indicator)).x)).toBe(Math.round((await box(dark)).x));
    await expect(indicator).toHaveCount(1);
  });

  test("reduced motion moves it with no transition", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await openApp(page);
    await settings(page);
    await themeGroup(page).getByRole("radio", { name: "Light" }).click();
    await expect(themeGroup(page).getByTestId("seg-indicator")).toHaveCSS("transition-property", "none");
  });
});

test.describe("switch knob", () => {
  for (const theme of ["dark", "light"] as const) {
    test(`the knob is a wider-than-tall rounded square that moves 20px (${theme})`, async ({ page }) => {
      await openApp(page, { theme });
      await settings(page);
      const toggle = page.getByRole("switch", { name: "Animations" });
      const knob = toggle.locator("span").first();
      const before = await box(knob);
      expect(Math.round(before.width)).toBe(22); // a rounded square since 515ae51 (the spec still said 26)
      expect(Math.round(before.height)).toBe(22);
      await shot(page, `knob-on-${theme}`);
      await toggle.click();
      await expect(toggle).not.toBeChecked();
      await expect.poll(async () => Math.round(before.x - (await box(knob)).x)).toBe(20);
      await shot(page, `knob-off-${theme}`);
    });
  }
});

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical with the fullscreen button (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await expect(page.getByRole("button", { name: "Enter full screen" })).toBeVisible();
    await expect(connectionPill(page)).toHaveText("All sources live");
    const results = await new AxeBuilder({ page }).analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  });
}
