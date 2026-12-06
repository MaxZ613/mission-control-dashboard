import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { goToAgents, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 LX2 + LXd against the demo server (tools/demo_loops.py), user friction 2026-11-30:
// 1. the loop page's activity list folds each try into one line that opens (by mouse or keyboard) to its own lines;
//    run-level lines stay on their own; at 1280 and 360 px, in both themes, nothing is clipped;
// 2. LXd: the demo's A/B view sends the run, its start, the check score and the outcome like the collector, so the
//    pickers show their <optgroup> groups by run here too.
const SHOTS = shotsDir("s5-2-lx2");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const CAL_GOAL = "Schedules your day to match your calendar";
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

/** The approved calendar run (three tries, then stopped): its loop page. */
async function openApprovedRun(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await goToAgents(page); // (the Menu at phone width: VP keeps the size the test set)
  const cal = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
  await cal.getByRole("button", { name: /^History/ }).click();
  await cal
    .getByRole("listitem")
    .filter({ hasText: "Stopped: all 3 tries done" })
    .getByRole("button", { name: "Open" })
    .click();
  return loopsCard(page);
}

for (const width of [1280, 360] as const) {
  for (const theme of ["dark", "light"] as const) {
    test(`the activity list folds by try and opens by keyboard (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 900 });
      const card = await openApprovedRun(page, theme);
      const feed = card.getByRole("list", { name: "Activity, newest first" });
      await expect(feed).toBeVisible();
      // 5.2 LX3: the demo's approved run also holds an earlier run (three tries each), and each run's setup folds
      const tries = feed.locator(":scope > li[data-try]");
      await expect(tries).toHaveCount(6);
      // the run-level lines stay on their own: the stop on top, the (earlier run's) setup at the bottom
      const top = feed.locator(":scope > li");
      await expect(top.first()).toContainText("Stopped: 3 tries done");
      await expect(top.last()).toHaveAttribute("data-setup", "");
      await expect(top.last()).toContainText(/^Run setup of an earlier run: version 1/);
      await expect(tries.first().locator("[data-try-text]")).toHaveText(/^Try 3 of 3: version 4, /);
      // shorter than the flat list: fewer top-level lines than runner lines, and less height until the tries open
      const lines = await feed.locator("li:not([data-try])").count();
      expect(await top.count()).toBeLessThan(lines);
      const folded = await feed.evaluate((el) => el.scrollHeight);
      // a try opens and closes by keyboard, with a visible focus ring
      const summary = tries.first().locator(":scope > details > summary");
      const fold = tries.first().locator(":scope > details");
      await summary.focus();
      await page.keyboard.press("Enter");
      await expect(fold).toHaveAttribute("open", "");
      // the page's own ring (solid, inset so the feed's scroll box never cuts it), not the browser's default
      const ring = await summary.evaluate((el) => {
        const s = getComputedStyle(el);
        return { style: s.outlineStyle, offset: s.outlineOffset };
      });
      expect(ring).toEqual({ style: "solid", offset: "-2px" });
      await expect(tries.first().getByRole("list", { name: "Try 3, newest first" })).toBeVisible();
      await expect(tries.first()).toContainText("Proposed version 4");
      await page.keyboard.press("Enter");
      await expect(fold).not.toHaveAttribute("open", "");
      // no summary's words are cut, folded or open, and the page never scrolls sideways
      for (const open of [false, true]) {
        if (open) for (const s of await tries.locator(":scope > details > summary").all()) await s.click();
        for (const s of await tries.locator(":scope > details > summary").all()) {
          const clip = await s.evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth }));
          expect(clip.sw).toBeLessThanOrEqual(clip.cw);
        }
      }
      expect(await feed.evaluate((el) => el.scrollHeight)).toBeGreaterThan(folded);
      const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      expect(wide).toBe(false);
      await feed.scrollIntoViewIfNeeded();
      await shot(page, `fold-${String(width)}-${theme}`);
    });

    test(`LXd: the A/B pickers group versions by run (${String(width)} px, ${theme})`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      const card = await openApprovedRun(page, theme);
      await card.locator('[data-trust-part="ab"] > details > summary').click(); // folded at first (5.2 UV)
      const panel = card.locator("[data-ab]");
      await expect(panel).toBeVisible();
      for (const label of ["Version A", "Version B"]) {
        const select = panel.getByLabel(label);
        const groups = select.locator("optgroup");
        await expect(groups).toHaveCount(2);
        expect(await groups.nth(0).getAttribute("label")).toMatch(/^Run 2 · /);
        expect(await groups.nth(1).getAttribute("label")).toMatch(/^Run 1 · /);
        const texts = await select.locator("option").allTextContents();
        expect(new Set(texts).size).toBe(texts.length); // version 2 of each run never reads the same
        expect(texts).toContain("version 2 · 0.650 check · approved · run 2");
        expect(texts).toContain("version 3 · not scored · crashed · run 1");
      }
      // the default pair is still the newest run's two newest versions
      const picked = async (label: string) =>
        panel.getByLabel(label).evaluate((el: HTMLSelectElement) => el.selectedOptions[0]?.textContent);
      expect(await picked("Version A")).toBe("version 1 · 0.600 check · live · run 2");
      expect(await picked("Version B")).toBe("version 2 · 0.650 check · approved · run 2");
      const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      expect(wide).toBe(false);
      await panel.scrollIntoViewIfNeeded();
      await shot(page, `ab-groups-${String(width)}-${theme}`);
    });
  }
}
