import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { goToAgents, openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// 5.2 U1 against the demo server's lineage answer (tools/demo_loops.py demo_lineage: the calendar repo's history shaped
// like real use; 41 versions over 3 runs, overlapping numbers, a shared start, not-recorded fields, 6 archived), after
// version 2 goes live through Windows Hello (the browser's demo signer), so the line holds a superseded live version:
// 1. the history's count, the live line folded to five chips, and the start from the live version opening setup;
// 2. the tree opens and closes by keyboard with the page's focus ring, every version in it, turn-downs folded per parent;
// 3. at 1280 and 360 px, in both themes, no summary or chip is clipped and the section never scrolls sideways.
const SHOTS = shotsDir("s5-2-u1");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const CAL_GOAL = "Schedules your day to match your calendar";
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });

test.beforeEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

async function enrolDemoKey(page: Page) {
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

/** The approved calendar run's loop page, at this width and theme. */
async function openApproved(page: Page, theme: "dark" | "light", width: number) {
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
    test(`the version history after a go-live: line, start, tree by keyboard, nothing clipped (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      await enrolDemoKey(page);
      const card = await openApproved(page, theme, width);
      expect(await page.evaluate(() => window.innerWidth)).toBe(width); // really at this width
      const history = card.locator("[data-history]");
      await expect(history.getByRole("heading", { name: "Version history · 47 versions" })).toBeVisible();
      const line = history.getByRole("list", { name: "The live line, oldest first" });
      // before: version 1 is live (version 2 approved, waiting), so the line ends at it
      await expect(line.getByRole("listitem")).toHaveText([
        "Version 1 (run time not recorded) · earlier version · best 0.416 on check days",
        "2 more",
        "Version 21 · earlier version · best 0.536 on check days",
        "Version 28 · earlier version · best 0.578 on check days",
        "Version 1 (run 1) · live · best 0.600 on check days",
      ]);

      // version 2 goes live through Hello: the history follows (read again after the change)
      await card.locator("[data-golive]").getByRole("button", { name: "Make it live" }).click();
      const hello = page.getByRole("dialog", { name: "Make version 2 live?" });
      await hello.getByRole("button", { name: "Make it live with Windows Hello" }).click();
      await expect(hello).toBeHidden();
      await expect(line.getByRole("listitem")).toHaveText([
        "Version 1 (run time not recorded) · earlier version · best 0.416 on check days",
        "3 more",
        "Version 28 · earlier version · best 0.578 on check days",
        "Version 1 (run 1) · was live · best 0.600 on check days",
        "Version 2 (run 2) · live · best 0.650 on check days",
      ]);

      // start from the live version: guided setup opens on this loop's repo
      await history.getByRole("button", { name: "Start a new run from version 2" }).click();
      const setup = page.getByRole("dialog", { name: "New loop" });
      await expect(setup.getByRole("radio", { name: "calendar" })).toBeChecked();
      await page.keyboard.press("Escape");
      await expect(setup).toBeHidden();

      // the whole page fits the width (5.2 UV fixed the chart and the A/B panel that widened it at 360 px)
      expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)).toBe(
        false,
      );
      await history.scrollIntoViewIfNeeded();
      await history.screenshot({ path: path.join(SHOTS, `history-folded-${String(width)}-${theme}.png`) });

      // the tree opens by keyboard, with the page's own focus ring
      const tree = history.locator(':scope > details[data-fold="history-tree"]');
      const summary = tree.locator(":scope > summary");
      await expect(summary).toHaveText("41 of 47 versions");
      await summary.focus();
      const ring = await summary.evaluate((el) => {
        const s = getComputedStyle(el);
        return { style: s.outlineStyle, width: s.outlineWidth };
      });
      expect(ring).toEqual({ style: "solid", width: "2px" });
      await page.keyboard.press("Enter");
      await expect(tree).toHaveAttribute("open", "");
      const nodes = tree.locator("[data-version-id]");
      await expect(nodes).toHaveCount(41);
      const items = tree.getByRole("list", { name: "All versions, by where each came from" });
      await expect(items.locator(":scope > li").first()).toHaveAttribute("aria-level", "1");
      // the superseded live version: a disabled start that says why
      const was = tree.getByRole("button", { name: "Start a new run from version 1" });
      await expect(was).toBeDisabled();
      await expect(was).toHaveAccessibleDescription(/can start only from the live version/);
      // a turn-down fold opens and closes by keyboard too
      const fold = tree.locator('details[data-fold="turned-down"]').first();
      const foldSummary = fold.locator(":scope > summary");
      await expect(foldSummary).toHaveText(/^\d+ turned down/);
      await foldSummary.focus();
      await page.keyboard.press("Enter");
      await expect(fold).toHaveAttribute("open", "");
      await history.screenshot({ path: path.join(SHOTS, `history-open-${String(width)}-${theme}.png`) });

      // nothing clipped, folded or open: every summary and chip shows its whole text; no sideways scroll
      const clipped = await history.evaluate((section) => {
        const bad: string[] = [];
        for (const el of section.querySelectorAll<HTMLElement>("summary, li, h4, button, p"))
          if (el.offsetParent !== null && el.scrollWidth > el.clientWidth + 1)
            bad.push(el.textContent.slice(0, 60));
        if (section.scrollWidth > section.clientWidth + 1) bad.push("the section scrolls sideways");
        return bad;
      });
      expect(clipped).toEqual([]);

      await page.keyboard.press("Enter"); // the turn-down fold closes
      await expect(fold).not.toHaveAttribute("open", "");
      await summary.focus();
      await page.keyboard.press("Enter");
      await expect(tree).not.toHaveAttribute("open", "");
    });
  }
}
