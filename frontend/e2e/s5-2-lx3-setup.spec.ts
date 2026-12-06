import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { goToAgents, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 LX3 against the demo server's realistic loop (tools/demo_loops.py realistic_detail: the approved calendar run plus
// an earlier run; two setups, decisions between tries, a restart, the cost cap reached), user friction 2026-12-01:
// 1. each run's setup is one line that opens and closes by keyboard to its lines (the start at the bottom);
// 2. a rejected try names the version the rule compared it with, so a higher score marked "not better" reads right;
// 3. at 1280 and 360 px, in both themes, no summary is clipped and the page never scrolls sideways.
const SHOTS = shotsDir("s5-2-lx3");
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

/** The approved calendar run (the realistic loop): its loop page. */
async function openRealistic(page: Page, theme: "dark" | "light", width: number) {
  await openApp(page, { theme, viewport: { width, height: 900 } });
  await goToAgents(page); // (the sidebar folds into a menu on a phone)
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
    test(`the run setup folds and opens by keyboard; rejections name the version (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      const card = await openRealistic(page, theme, width);
      expect(await page.evaluate(() => window.innerWidth)).toBe(width); // really at this width
      const feed = card.getByRole("list", { name: "Activity, newest first" });
      await expect(feed).toBeVisible();
      // one setup line per run, newest run first; no Started line left loose
      const setups = feed.locator(":scope > li[data-setup]");
      await expect(setups).toHaveCount(2);
      await expect(setups.locator("[data-setup-text]")).toHaveText([
        "Run setup: version 1, 0.600 practice, 0.600 check (3 runs), 0.620 unseen",
        "Run setup of an earlier run: version 1, 1 crash",
      ]);
      await expect(
        feed.locator(":scope > li:not([data-setup]):not([data-try])").filter({ hasText: /^Started:/ }),
      ).toHaveCount(0);
      // the newest run's setup opens and closes by keyboard, with the page's own focus ring
      const setup = setups.first();
      const summary = setup.locator(":scope > details > summary");
      const fold = setup.locator(":scope > details");
      await summary.focus();
      await page.keyboard.press("Enter");
      await expect(fold).toHaveAttribute("open", "");
      const ring = await summary.evaluate((el) => {
        const s = getComputedStyle(el);
        return { style: s.outlineStyle, offset: s.outlineOffset };
      });
      expect(ring).toEqual({ style: "solid", offset: "-2px" });
      const steps = setup.getByRole("list", { name: "Run setup, newest first" });
      await expect(steps.locator(":scope > li")).toHaveCount(4);
      await expect(steps.locator(":scope > li").last()).toContainText(/^Started: improving version 1/);
      // self-review 6: the opened setups themselves, for the screen check (the earlier run's holds a crash and a re-run)
      await setup.scrollIntoViewIfNeeded();
      await setup.screenshot({ path: path.join(SHOTS, `setup-open-${String(width)}-${theme}.png`) });
      const earlierSetup = setups.last();
      await earlierSetup.locator(":scope > details > summary").click();
      await earlierSetup.scrollIntoViewIfNeeded();
      await earlierSetup.screenshot({
        path: path.join(SHOTS, `setup-earlier-open-${String(width)}-${theme}.png`),
      });
      await earlierSetup.locator(":scope > details > summary").click();
      await summary.focus();
      await page.keyboard.press("Enter");
      await expect(fold).not.toHaveAttribute("open", "");
      // a rejected try names the version the rule compared it with (both rules, both runs)
      const texts = await feed.locator(":scope > li[data-try] [data-try-text]").allTextContents();
      expect(texts).toContain(
        "Try 3 of 3: version 4, 0.700 on check days, rejected: not better than version 2 on the unseen days by more than the noise",
      );
      expect(texts).toContain(
        "Try 2 of 3: version 3, 0.600 on check days, rejected: not better than version 2 on the check days",
      );
      expect(texts).toContain(
        "Try 3 of an earlier run: version 4, rejected: not better than version 1 on the unseen days by more than the noise",
      );
      for (const t of texts.filter((x) => x.includes("rejected"))) expect(t).toMatch(/than version \d+/);
      // The whole loop page fits the width (5.2 UV fixed the chart and the A/B panel that widened it at 360 px; this
      // check hid the other sections until then). Folded and open: no summary's words are cut, nothing scrolls sideways.
      const summaries = feed.locator(":scope > li > details > summary");
      for (const open of [false, true]) {
        if (open) for (const s of await summaries.all()) await s.click();
        for (const s of await summaries.all()) {
          const clip = await s.evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth }));
          expect(clip.sw).toBeLessThanOrEqual(clip.cw);
        }
        const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
        expect(wide).toBe(false);
        await feed.scrollIntoViewIfNeeded();
        await shot(page, `activity-${open ? "open" : "folded"}-${String(width)}-${theme}`);
      }
    });
  }
}
