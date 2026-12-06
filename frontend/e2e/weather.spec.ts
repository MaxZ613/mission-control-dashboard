import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-ws");
const panel = (page: Page) => page.getByRole("region", { name: "Weather" });

test.describe("weather widget", () => {
  test("shows the temperature, condition, wind and source", async ({ page }) => {
    await openApp(page, { layout: "overview" });
    await expect(connectionPill(page)).toHaveText("All sources live");
    const weather = panel(page);
    await expect(weather.getByText("PARTLY CLOUDY")).toBeVisible();
    await expect(weather.getByText(/^Wind \d+ mph$/)).toBeVisible();
    await expect(weather.getByText("KBOS")).toBeVisible();
    await expect(weather.getByText("Boston, MA")).toBeVisible(); // the location setting's name, in the header
    await expect(weather.getByText(/feels/i)).toHaveCount(0);
    await expect(weather.getByRole("button", { name: "Refresh Weather" })).toBeVisible();
  });

  test("the age in the header keeps ticking and the refresh button answers", async ({ page }) => {
    await openApp(page, { layout: "overview" });
    const weather = panel(page);
    // G6: the header shows the place only (one line); the age rides in its tooltip (the title attribute) and ticks there.
    const place = weather.getByText("Boston, MA");
    await expect(place).toBeVisible();
    const age = () => place.locator("xpath=ancestor-or-self::*[@title][1]").getAttribute("title");
    await expect.poll(age).toMatch(/^Updated \d+ s ago$/);
    const first = await age();
    await expect.poll(age, { timeout: 10_000 }).not.toBe(first);
    await weather.getByRole("button", { name: "Refresh Weather" }).click();
    await expect(weather.getByRole("button", { name: "Refresh Weather" })).toBeEnabled();
    await expect(weather.getByText("PARTLY CLOUDY")).toBeVisible();
  });

  test("the weather widget has no private text at semi or full", async ({ page }) => {
    await openApp(page, { layout: "overview" });
    await expect(panel(page).getByText("PARTLY CLOUDY")).toBeVisible();
    for (const level of ["semi", "full"] as const) {
      await setPrivacy(page, level);
      await expectNoPrivateText(page, level);
      await expect(panel(page).getByText("PARTLY CLOUDY")).toBeVisible(); // not masked: V1 has no rule
    }
  });

  for (const [theme, width] of [
    ["dark", 1440],
    ["light", 1440],
    ["dark", 720],
  ] as const) {
    test(`screenshot ${String(width)} ${theme}`, async ({ page }) => {
      await openApp(page, { theme, layout: "overview", viewport: { width, height: 980 } });
      await expect(connectionPill(page)).toHaveText("All sources live");
      await expect(panel(page).getByText("PARTLY CLOUDY")).toBeVisible();
      await panel(page).screenshot({ path: path.join(SHOTS, `weather-${String(width)}-${theme}.png`) });
    });
  }
});
