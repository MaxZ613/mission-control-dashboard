import path from "node:path";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, goToAgents, ONE_SHOT, openApp } from "./helpers/app";
import { enrolDemoHello, pairDeskWithHello, resetDemoHello } from "./helpers/hello";
import { shotsDir } from "./helpers/shots";

// 5.2 D9 FX3 (docs/briefs/s5-2-fx-d9-fixes.md) against the demo server's realistic data:
// 1. P-5 (the user, 2026-12-02): with the demo's three loop approval cards waiting, each card's question is one line at
//    1280 px and Running now starts inside the first screen (bounding box); the loop page's "Smallest visible gain" is
//    one short line at 360 px, its explanation folded.
// 2. RT way 2: the desk reply card names the session without its label at privacy semi (the "#" + 6-hex tag where the
//    row carries the hash, else when its turn ended: the collector serves no hash at semi),
//    with the reply's words.
// Each view is shot at 1280 and 360 px in both themes for the screen check.

const SHOTS = shotsDir("s5-2-fx3");
const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const VIEW_H = 900;
const CAL_GOAL = "Schedules your day to match your calendar";
const loopsCard = (page: Page) => page.getByRole("region", { name: /^Loops( \d+)?$/ });
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

/** How many lines an element's text is drawn on (the distinct tops of its text's line boxes). */
const linesOf = (el: Locator) =>
  el.evaluate((node) => {
    const range = document.createRange();
    range.selectNodeContents(node);
    return new Set([...range.getClientRects()].map((r) => Math.round(r.top))).size;
  });

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/loops/reset`, { headers: HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: HEADERS }); // (the desk reply too)
  await resetDemoHello(request);
});

for (const width of [1280, 360] as const) {
  for (const theme of ["dark", "light"] as const) {
    test(`P-5: the approval cards' glance is one line each, and Running now is in view at 1280 (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      await openApp(page, { theme, viewport: { width, height: VIEW_H } });
      await goToAgents(page);
      const cards = page.locator("[data-loop-cards] section[data-status='pending']");
      await expect(cards).toHaveCount(3, { timeout: 20_000 });
      for (const heading of await cards.locator("h4").all()) {
        await expect(heading).toHaveText(
          /^Version \d+ beat .+ by [+-]\d\.\d{3}.* · cost \$\d+\.\d\d · Approve.*\?$/,
        );
        await expect(heading).not.toContainText("noise");
        if (width === 1280) expect(await linesOf(heading)).toBe(1);
      }
      if (width === 1280) {
        const running = page.getByRole("region", { name: "Running now" });
        const box = await running.boundingBox();
        expect(box).not.toBeNull();
        expect(box?.y ?? VIEW_H).toBeLessThan(VIEW_H - 40); // its header (at least) on the first screen
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.screenshot({
        path: path.join(SHOTS, `agents-glance-${String(width)}-${theme}.png`),
        animations: "disabled",
      });
      await shot(page, `agents-full-${String(width)}-${theme}`);
    });

    test(`P-5/P-3: the story card's smallest visible gain is one short line, its explanation folded (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      await openApp(page, { theme, viewport: { width, height: VIEW_H } });
      await goToAgents(page);
      const cal = loopsCard(page)
        .getByRole("list", { name: "Loops" })
        .getByRole("listitem")
        .filter({ has: page.getByRole("heading", { level: 3, name: CAL_GOAL }) });
      await cal.getByRole("button", { name: /^History/ }).click();
      await cal
        .getByRole("listitem")
        .filter({ hasText: "Stopped: all 3 tries done" })
        .getByRole("button", { name: "Open" })
        .click();
      const gain = page.locator('[data-story="gain"]');
      await expect(gain).toBeVisible();
      const short = gain.locator("[data-gain-short]");
      await expect(short).toHaveText(/^about \d\.\d{3}( \(rough\))?$/);
      expect(await linesOf(short)).toBe(1);
      await expect(gain.locator("details")).not.toHaveAttribute("open", "");
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.locator("[data-story]").first().scrollIntoViewIfNeeded();
      await page.screenshot({
        path: path.join(SHOTS, `loop-story-${String(width)}-${theme}.png`),
        animations: "disabled",
      });
      // the trust parts, every fold open (the shadow line, the loop's own noun), for the screen check
      for (const summary of await page.locator("[data-trust] details > summary").all()) await summary.click();
      await gain.locator("summary").click();
      await shot(page, `loop-open-${String(width)}-${theme}`);
    });

    test(`RT way 2: the reply card names the session without its label at privacy semi (${String(width)} px, ${theme})`, async ({
      page,
    }) => {
      test.setTimeout(180_000); // it waits for the attention poll
      // (the Hello setup at phone width: the settings helper's wide path checks the sidebar right after its reload,
      // before the app has drawn it, and then waits for a Menu button a wide window never has)
      await openApp(page, { theme, viewport: { width: 360, height: VIEW_H } });
      await enrolDemoHello(page);
      await pairDeskWithHello(page);
      await page.setViewportSize({ width, height: VIEW_H });
      await goToAgents(page); // (the header's privacy button is on the pages, not in Settings)
      const raised = await page.request.post(`${DEMO_URL}/api/demo/agents/raise-b4?kind=finished`, {
        headers: HEADERS,
      });
      expect(raised.ok()).toBe(true);
      await page.keyboard.press("Escape");
      const text = "Synthetic reply: yes, go ahead with option 2";
      const answer = await page.request.post(`${DEMO_URL}/api/demo/agents/desk-reply`, {
        headers: HEADERS,
        data: { text },
      });
      expect(answer.ok()).toBe(true);
      const card = page.getByRole("dialog", { name: "Reply from the desk" });
      await expect(card).toBeVisible({ timeout: 30_000 });
      // at privacy off: the session's label (the demo's projects are "DemoProject …")
      const target = card.locator("[data-reply-target]");
      await expect(target).toHaveText(/^DemoProject/);
      // privacy to semi (the P key, with the focus off any field): the label goes at once, the words stay
      await page.evaluate(() => {
        (document.activeElement as HTMLElement | null)?.blur();
      });
      await page.keyboard.press("p");
      await expect(page.getByRole("button", { name: /^Privacy:/ })).toHaveText("Privacy: semi");
      // the collector serves no project hash at semi: the row is named by when its turn ended (the board shows its age)
      await expect(target).toHaveText(/^the session whose turn ended at \d\d:\d\d(:\d\d)?$/);
      await expect(card).toContainText(text);
      await expect(card).not.toContainText("DemoProject");
      await page.screenshot({
        path: path.join(SHOTS, `reply-semi-${String(width)}-${theme}.png`),
        animations: "disabled",
      });
    });
  }
}
