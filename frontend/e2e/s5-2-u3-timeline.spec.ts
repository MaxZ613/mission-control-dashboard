import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 U3 against the demo server (tools/demo_timeline.py, beside U1's tools/demo_loops.py): the timeline and the cost
// meter on the Agents page. The demo's answer is the realistic one (three loops over five weeks, times relative to now);
// POST /api/demo/timeline/heavy adds a loop that spent $430 in the last minutes (the meter past 80 %). At 1280 and
// 360 px, both themes: the glance line (closed card), the summary (meter, per loop, per day, each loop folded to its live
// line), a loop's events opened (detail), no side scroll, and the screen-check screenshots.
const SHOTS = shotsDir("s5-2-u3");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const CAL = "h:c0ffee00c0ffee01";
const GOAL = "Schedules your day to match your calendar";
const SIZES = [
  { width: 1280, height: 900 },
  { width: 360, height: 800 },
] as const;

const card = (page: Page) => page.locator('[data-page-card="timeline"]');
const toggle = (page: Page) => page.getByRole("button", { name: "Timeline", exact: true });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/timeline/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

async function openAgents(
  page: Page,
  theme: "dark" | "light",
  size: { width: number; height: number },
  privacy: "off" | "semi" = "off",
) {
  await openApp(page, { theme, viewport: size, privacyAtLaunch: privacy });
  expect(await page.evaluate(() => window.innerWidth)).toBe(size.width); // really at this width
  await goToAgents(page, size.width);
  await expect(toggle(page)).toBeVisible();
}

async function goToAgents(page: Page, width: number) {
  if (width <= 720) {
    // the sidebar folds into a menu on a phone
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: /^Agents/ }).click();
  } else
    await page
      .getByRole("navigation", { name: "Main" })
      .getByRole("button", { name: /^Agents/ })
      .click();
}

async function noSideScroll(page: Page) {
  const own = await card(page).evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth }));
  expect(own.sw).toBeLessThanOrEqual(own.cw); // the card itself fits
  expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)).toBe(false);
}

const shot = (page: Page, name: string) =>
  card(page).screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

for (const theme of ["dark", "light"] as const) {
  for (const size of SIZES) {
    test(`timeline and cost meter (${theme}, ${String(size.width)} px): glance, summary, a loop's events, the meter past 80 %`, async ({
      page,
      request,
    }) => {
      await openAgents(page, theme, size);
      // glance: the closed card's one line
      await expect(toggle(page)).toHaveAttribute("aria-expanded", "false");
      const glance = card(page).locator("[data-timeline-glance]");
      await expect(glance).toHaveText(/^This month: \d+ approved, (\$[\d,]+\.\d\d spent|nothing spent yet)$/);
      await noSideScroll(page);
      await shot(page, `glance-${theme}-${String(size.width)}`);

      // summary: the meter, one line per loop, the days with each loop folded to its live line
      await toggle(page).click();
      const meter = card(page).getByRole("region", { name: "Spend this month" });
      await expect(meter).toHaveAttribute("data-budget", "ok");
      await expect(meter.locator("[data-budget-line]")).toHaveText(
        /^\$[\d,]+\.\d\d of the \$500\.00 monthly budget \(\d+%\)$/,
      );
      await expect(meter.locator("[data-wait]")).toHaveText(
        "How long agents waited for you: not measured yet",
      );
      const loops = card(page).getByRole("list", { name: "Loops on the timeline" });
      await expect(loops.getByRole("listitem")).toHaveCount(4);
      await expect(loops.locator(`[data-loop="${CAL}"] [data-loop-line]`)).toHaveText(
        "version 9 live · 3 approved · $7.09 spent",
      );
      await expect(card(page).locator('[data-day] li[data-event="version"]')).toHaveCount(0); // folded
      await expect(card(page).locator('[data-day] li[data-event="revert"]')).toHaveCount(1);
      await noSideScroll(page);
      await shot(page, `summary-${theme}-${String(size.width)}`);

      // detail: one loop's every event
      await loops
        .locator(`[data-loop="${CAL}"]`)
        .getByRole("button", { name: /^All events/ })
        .click();
      await expect(card(page).locator(`li[data-event="version"][data-loop="${CAL}"]`).first()).toBeVisible();
      await expect(card(page).locator(`li[data-event="hidden"][data-loop="${CAL}"]`)).toHaveCount(0);
      await noSideScroll(page);
      await shot(page, `detail-${theme}-${String(size.width)}`);

      const axe = await new AxeBuilder({ page }).include('[data-page-card="timeline"]').analyze();
      expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);

      // past 80 %: the heavy loop (read on the next load; the card stays open, remembered)
      expect((await request.post(`${DEMO}/api/demo/timeline/heavy`, { headers: ORIGIN })).ok()).toBe(true);
      await page.reload();
      await goToAgents(page, size.width);
      await expect(toggle(page)).toHaveAttribute("aria-expanded", "true");
      await expect(meter).toHaveAttribute("data-budget", "warn");
      await expect(meter.locator("[data-budget-line]")).toHaveText(
        /^\$4\d\d\.\d\d of the \$500\.00 monthly budget \((8\d|9\d)%\): getting close to it$/,
      );
      await toggle(page).click(); // the glance (closed card) names the share past 80 %
      await expect(card(page).locator("[data-timeline-glance]")).toHaveText(/\((8\d|9\d)% of budget\)$/);
      await shot(page, `glance-warn-${theme}-${String(size.width)}`);
      await toggle(page).click();
      await noSideScroll(page);
      await shot(page, `warn-${theme}-${String(size.width)}`);
    });
  }
}

test("at privacy semi the loops are named by their labels, never their goals", async ({ page }) => {
  await openAgents(page, "dark", SIZES[0], "semi");
  await toggle(page).click();
  const loops = card(page).getByRole("list", { name: "Loops on the timeline" });
  await expect(loops.getByRole("listitem")).toHaveCount(4);
  await expect(card(page)).not.toContainText(GOAL);
  await expect(loops.locator(`[data-loop="${CAL}"]`)).toContainText("calendar");
});
