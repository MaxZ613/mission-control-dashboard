import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { goToAgents, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 UV against the demo server (tools/demo_loops.py): the realistic loop (the approved calendar run, two runs in its
// activity) with its trust parts busy (POST /api/demo/loops/trust): its approved version in a shadow test that is
// still running, twelve declared slices with two weak, two A/B answers, the looks past the warning point and versions
// that cost differently per run. At 1280 and 360 px (really: VP checks the width in openApp), in both themes:
// 1. one tidy set: each part one line, all folded (nothing asks the user), the glance on the story's "Doing now";
// 2. each fold opens by keyboard, the trade-off chart rings the live version, the table under it opens too;
// 3. the loop page never scrolls sideways, folded or with every fold open.
// The realistic loop as it is by default (an approved version waiting: the going-live fold open) is checked too.
const SHOTS = shotsDir("s5-2-uv");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const CAL_GOAL = "Schedules your day to match your calendar";
const BANNED = /\b(train|dev|holdout)\b/i;
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const trust = (page: Page) => loopsCard(page).locator("[data-trust]");
const part = (page: Page, id: string) => trust(page).locator(`[data-trust-part="${id}"]`);
const summaryOf = (page: Page, id: string) => part(page, id).locator(":scope > details > summary");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: HEADERS })).ok()).toBe(true);
});

async function openRealistic(page: Page, theme: "dark" | "light", width: number) {
  await openApp(page, { theme, viewport: { width, height: 900 } });
  await goToAgents(page);
  const cal = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
  await cal.getByRole("button", { name: /^History/ }).click();
  await cal
    .getByRole("listitem")
    .filter({ hasText: "Stopped: all 3 tries done" })
    .getByRole("button", { name: "Open" })
    .click();
  await expect(trust(page)).toBeVisible();
}

async function noSideScroll(page: Page) {
  const sizes = await page.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    iw: window.innerWidth,
  }));
  expect(sizes.sw, "the page's scroll width against the window").toBeLessThanOrEqual(sizes.iw);
}

/** No fold summary or trust line has words cut off (each wraps inside its box). */
async function nothingClipped(page: Page) {
  const clipped = await trust(page).evaluate((section) =>
    [...section.querySelectorAll<HTMLElement>("summary, [data-trust-line], li, p, figcaption")]
      .filter((el) => el.offsetParent !== null && el.scrollWidth > el.clientWidth + 1)
      .map((el) => el.textContent.slice(0, 60)),
  );
  expect(clipped).toEqual([]);
}

const IDS = ["golive", "looks", "slices", "ab", "tradeoff"] as const;

for (const width of [1280, 360] as const) {
  for (const theme of ["dark", "light"] as const) {
    test(`the trust parts: one line each, keyboard folds, no side scroll (${String(width)} px, ${theme})`, async ({
      page,
      request,
    }) => {
      expect((await request.post(`${DEMO}/api/demo/loops/trust`, { headers: HEADERS })).ok()).toBe(true);
      await openRealistic(page, theme, width);
      const card = loopsCard(page);
      // 1. one tidy set, each folded with its line; the glance on the story card
      await expect(trust(page).locator("[data-trust-part]")).toHaveCount(5);
      const lines = trust(page).locator("[data-trust-line]");
      await expect(lines).toHaveText([
        "Shadow test of version 2 running.",
        "7 looks at 12 unseen days: results are starting to fit these days",
        "2 of 12 watched spots weak in version 4, the newest version scored on the check days.",
        "Last answer: Version 4 is within the noise of version 2 (+0.010; the bar was 0.040) (1 earlier answer in the details).",
        "4 versions, $0.080 to $0.124 a run.",
      ]);
      for (const id of IDS)
        await expect(part(page, id).locator(":scope > details")).not.toHaveAttribute("open", "");
      await expect(card.locator('[data-story="now"]')).toHaveText(/ · shadow test running$/);
      await expect(card.locator('[data-story="needs"]')).toHaveText("Nothing");
      await noSideScroll(page);
      await nothingClipped(page);
      await trust(page).scrollIntoViewIfNeeded();
      await shot(page, `trust-folded-${String(width)}-${theme}`);
      await card.screenshot({
        path: path.join(SHOTS, `loop-page-folded-${String(width)}-${theme}.png`),
        animations: "disabled",
      });

      // 2. each fold opens by keyboard (Enter on its focused summary), with the page's focus ring (a key press first,
      // so the browser treats the focus as keyboard focus, as it is for a user who tabs there)
      await page.keyboard.press("Shift");
      for (const id of IDS) {
        const summary = summaryOf(page, id);
        await summary.focus();
        const ring = await summary.evaluate((el) => getComputedStyle(el).outlineStyle);
        expect(ring).toBe("solid");
        await page.keyboard.press("Enter");
        await expect(part(page, id).locator(":scope > details")).toHaveAttribute("open", "");
      }
      // going live: the running shadow test can be ended early; nothing else moves while it runs
      const golive = part(page, "golive");
      await expect(golive.getByRole("button", { name: "End the shadow test early" })).toBeEnabled();
      await expect(golive.locator("[data-golive-candidate]")).toHaveCount(0);
      // weak spots by name (privacy off)
      await expect(
        part(page, "slices").getByRole("list", { name: "Weak spots of version 4" }).getByRole("listitem"),
      ).toHaveText(["long_meetings: 0.520", "early_starts: 0.540"]);
      // the A/B answers, newest first
      await expect(
        part(page, "ab").getByRole("list", { name: "A/B answers" }).getByRole("listitem"),
      ).toHaveCount(2);
      // the trade-off chart: one mark per version with a check score, the live version 1 ringed
      const chart = part(page, "tradeoff").locator("[data-tradeoff-chart]");
      await expect(chart.locator('[data-mark="tradeoff"]')).toHaveCount(3);
      await expect(chart.locator('[data-live="yes"]')).toHaveAttribute("data-versions", "1");
      await expect(chart.locator("[data-live-caption]")).toHaveText(
        " The ringed mark is the live version (version 1).",
      );
      const table = part(page, "tradeoff").locator('[data-fold="tradeoff"]');
      await table.locator(":scope > summary").focus();
      await page.keyboard.press("Enter");
      await expect(table).toHaveAttribute("open", "");
      await expect(table.locator("[data-tradeoff]")).toHaveCount(4);

      // 3. every fold open: still no side scroll, nothing clipped, no split code names, no serious axe finding
      await noSideScroll(page);
      await nothingClipped(page);
      await expect(trust(page)).not.toContainText(BANNED);
      const axe = await new AxeBuilder({ page }).include("[data-trust]").analyze();
      expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);
      await shot(page, `trust-open-${String(width)}-${theme}`);
      await trust(page).screenshot({
        path: path.join(SHOTS, `trust-section-open-${String(width)}-${theme}.png`),
        animations: "disabled",
      });

      // and a fold closes by keyboard again
      await summaryOf(page, "golive").focus();
      await page.keyboard.press("Enter");
      await expect(part(page, "golive").locator(":scope > details")).not.toHaveAttribute("open", "");
    });

    test(`the realistic loop as it is: the version waiting to go live opens its fold (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      await openRealistic(page, theme, width);
      const card = loopsCard(page);
      await expect(part(page, "golive").locator(":scope > details")).toHaveAttribute("open", "");
      await expect(part(page, "golive").locator("[data-trust-line]")).toHaveText(
        "Version 2 is approved and can go live.",
      );
      await expect(card.locator('[data-story="needs"]')).toHaveText("Version 2 can go live");
      await expect(part(page, "ab").locator(":scope > details")).not.toHaveAttribute("open", "");
      // the whole loop page, chart and A/B pickers included, fits the width
      await summaryOf(page, "ab").click();
      await expect(part(page, "ab").getByLabel("Version A")).toBeVisible();
      await noSideScroll(page);
      await nothingClipped(page);
      await shot(page, `realistic-${String(width)}-${theme}`);
    });
  }
}
