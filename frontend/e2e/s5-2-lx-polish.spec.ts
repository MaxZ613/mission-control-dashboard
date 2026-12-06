import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { goToAgents, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.2 LX against the demo server (tools/demo_loops.py), user friction 2026-11-30:
// 1. the advice pill and its "Suggested next moves" fold were drawn over each other (the pill was an inline box whose
//    padding takes no room in the line); now they stack, at 1280 and 360 px, in both themes;
// 2. the A/B pickers: see the note above the last test.
const SHOTS = shotsDir("s5-2-lx");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const OUTER_GOAL = "Answers small arithmetic questions correctly";
const CAL_GOAL = "Schedules your day to match your calendar";
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const list = (page: Page) => loopsCard(page).getByRole("list", { name: "Loops" });
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO}/api/demo/loops/reset`, { headers: ORIGIN })).ok()).toBe(true);
});

async function toAgents(page: Page, theme: "dark" | "light") {
  await openApp(page, { theme });
  await goToAgents(page); // (the Menu at phone width: VP keeps the size the test set)
}

for (const width of [1280, 360] as const) {
  for (const theme of ["dark", "light"] as const) {
    test(`the advice pill and its fold never overlap (${String(width)} px, ${theme})`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      await toAgents(page, theme);
      const card = list(page)
        .getByRole("listitem")
        .filter({ has: page.getByRole("heading", { level: 3, name: OUTER_GOAL }) });
      await card.getByRole("button", { name: "Open" }).first().click();
      const advice = loopsCard(page).getByRole("region", { name: "Advice" });
      const pill = advice.locator("[data-advice-text]").first();
      const fold = advice.locator('[data-fold="advice-moves"]').first();
      const summary = fold.locator("summary");
      await expect(pill).toBeVisible();
      await pill.scrollIntoViewIfNeeded();
      for (const open of [false, true]) {
        if (open) await summary.click();
        const p = await pill.boundingBox();
        const f = await fold.boundingBox();
        expect(p).not.toBeNull();
        expect(f).not.toBeNull();
        if (p === null || f === null) return;
        expect(f.y).toBeGreaterThanOrEqual(p.y + p.height); // the fold starts below the pill's bottom edge
        const clip = await summary.evaluate((el) => ({ sw: el.scrollWidth, cw: el.clientWidth }));
        expect(clip.sw).toBeLessThanOrEqual(clip.cw); // the summary's words are not cut
      }
      const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      expect(wide).toBe(false);
      await shot(page, `advice-${String(width)}-${theme}`);
    });
  }
}

// The pickers grouped by run: vitest covers the three-run shape and options from before LX (SlicesAB.test.tsx). Since
// 5.2 LXd the demo sends the LX fields for two runs (the answer cannot be rewritten in the browser: the collector signs
// every answer), so this checks the grouped lists with the newest run's two newest as the default pair;
// s5-2-lx2-fold.spec.ts checks them at 360 px and in both themes.
test("A/B options group by run, the newest run's two newest as the default pair", async ({ page }) => {
  await toAgents(page, "dark");
  const cal = list(page)
    .getByRole("listitem")
    .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
  await cal.getByRole("button", { name: /^History/ }).click();
  await cal
    .getByRole("listitem")
    .filter({ hasText: "Stopped: all 3 tries done" })
    .getByRole("button", { name: "Open" })
    .click();
  await loopsCard(page).locator('[data-trust-part="ab"] > details > summary').click(); // folded at first (5.2 UV)
  const panel = loopsCard(page).locator("[data-ab]");
  await expect(panel).toBeVisible();
  for (const label of ["Version A", "Version B"]) {
    const select = panel.getByLabel(label);
    await expect(select.locator("optgroup")).toHaveCount(2);
    await expect(select.locator("optgroup").first().locator("option")).toHaveText([
      "version 2 · 0.650 check · approved · run 2",
      "version 1 · 0.600 check · live · run 2",
    ]);
  }
  await expect(panel.getByLabel("Version A")).toHaveValue(/:/);
  const a = await panel.getByLabel("Version A").inputValue();
  const b = await panel.getByLabel("Version B").inputValue();
  expect(a).not.toBe(b);
  await shot(page, "ab-pickers-grouped");
});
