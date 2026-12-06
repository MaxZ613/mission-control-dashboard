import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-w1");
const panel = (page: Page) => page.getByRole("region", { name: "System" });

test.describe("system widget", () => {
  test("shows the three rings and both rate bars with live values that change", async ({ page }) => {
    await openApp(page, { layout: "overview" });
    await expect(connectionPill(page)).toHaveText("All sources live");
    const system = panel(page);
    for (const name of [/^CPU \d+ percent$/, /^Memory \d+ percent$/, /^Disk \d+ percent$/])
      await expect(system.getByRole("img", { name })).toBeVisible();
    await expect(system.getByRole("progressbar", { name: "Network" })).toBeVisible();
    await expect(system.getByRole("progressbar", { name: "Disk I/O" })).toBeVisible();

    // The demo varies the numbers every second: the rate text must differ across a few samples.
    const rates = system.locator("button.mono");
    const seen = new Set<string>();
    await expect
      .poll(
        async () => {
          const cpu = (await system.getByRole("img").first().getAttribute("aria-label")) ?? "";
          seen.add(`${(await rates.allTextContents()).join("|")}|${cpu}`);
          return seen.size;
        },
        { timeout: 15_000, intervals: [500] },
      )
      .toBeGreaterThan(1);
  });

  test("the Disk label shows the drive in a tooltip", async ({ page }) => {
    await openApp(page, { layout: "overview" });
    await panel(page).getByRole("button", { name: "Disk", exact: true }).focus();
    await expect(page.getByRole("tooltip")).toContainText("C:\\");
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical on Overview (${theme})`, async ({ page }) => {
      await openApp(page, { theme, layout: "overview" });
      await expect(connectionPill(page)).toHaveText("All sources live");
      const results = await new AxeBuilder({ page }).analyze();
      const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
    });
  }

  for (const [theme, width] of [
    ["dark", 1440],
    ["light", 1440],
    ["dark", 720],
  ] as const) {
    test(`screenshot ${String(width)} ${theme}`, async ({ page }) => {
      await openApp(page, { theme, layout: "overview", viewport: { width, height: 980 } });
      await expect(connectionPill(page)).toHaveText("All sources live");
      await expect(panel(page).getByRole("img", { name: /^CPU/ })).toBeVisible();
      await panel(page).screenshot({ path: path.join(SHOTS, `system-${String(width)}-${theme}.png`) });
    });
  }
});
