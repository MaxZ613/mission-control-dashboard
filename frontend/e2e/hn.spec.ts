import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-w4");
const panel = (page: Page) => page.getByRole("region", { name: "Hacker News" });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

/** Replaces window.open before the app loads, recording the calls (no new tab, no network). */
async function recordOpen(page: Page) {
  await page.addInitScript(() => {
    const calls: unknown[][] = [];
    (window as unknown as { __opened: unknown[][] }).__opened = calls;
    window.open = (...args: unknown[]) => {
      calls.push(args);
      return null;
    };
  });
}
const opened = (page: Page) => page.evaluate(() => (window as unknown as { __opened: unknown[][] }).__opened);

test("shows the top stories, and a story's score changes as the demo polls", async ({ page }) => {
  await openApp(page);
  await live(page);
  await expect(panel(page).getByRole("listitem")).toHaveCount(5);
  await expect(panel(page).getByText("top 5")).toBeVisible();
  const row = panel(page).getByRole("listitem").first();
  await expect(row).toContainText(/example\.com · \d+ points · \d+ comments · .+ ago · discuss/);
  const before = await row.textContent();
  // the demo raises every score by one on each 5 s poll
  await expect.poll(async () => row.textContent(), { timeout: 20_000 }).not.toBe(before);
});

test("title and discuss links are real links that open through openExternal (no navigation)", async ({
  page,
}) => {
  await recordOpen(page);
  await openApp(page);
  await live(page);
  const title = panel(page)
    .getByRole("link", { name: /Demo story 1/ })
    .first();
  await expect(title).toHaveAttribute("href", "https://example.com/story/1");
  const url = page.url();
  await title.click();
  await panel(page)
    .getByRole("link", { name: /^Discuss: Demo story 2/ })
    .click();
  await expect
    .poll(() => opened(page))
    .toEqual([
      ["https://example.com/story/1", "_blank", "noopener,noreferrer"],
      ["https://news.ycombinator.com/item?id=40000002", "_blank", "noopener,noreferrer"],
    ]);
  expect(page.url()).toBe(url);
});

test("the description appears in a tooltip on keyboard focus", async ({ page }) => {
  // A window tall enough that the card needs no scrolling: wi-c moved it near the bottom of the default 980 px, and the
  // scroll event focus() causes arrives a frame later and closes a Radix tooltip that has just opened
  await openApp(page, { viewport: { width: 1440, height: 1600 } });
  await live(page);
  await panel(page)
    .getByRole("link", { name: /Demo story 1/ })
    .first()
    .focus();
  await expect(page.getByRole("tooltip")).toContainText("A short deterministic description of demo story 1.");
});

for (const level of ["semi", "full"] as const) {
  test(`privacy ${level}: no private string anywhere, and the stories stay (HN masks nothing)`, async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    await setPrivacy(page, level);
    await expectNoPrivateText(page, level);
    await expect(
      panel(page)
        .getByRole("link", { name: /Demo story 1/ })
        .first(),
    ).toBeVisible();
  });
}

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical on Overview (${theme})`, async ({ page }) => {
    await openApp(page, { theme, layout: "overview" });
    await live(page);
    const results = await new AxeBuilder({ page }).analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  });
}

test.describe("screenshots", () => {
  const shots = [
    { name: "1440-dark", theme: "dark", width: 1440 },
    { name: "1440-light", theme: "light", width: 1440 },
    { name: "720-dark", theme: "dark", width: 720 },
  ] as const;
  for (const shot of shots) {
    test(`hn ${shot.name}`, async ({ page }) => {
      await openApp(page, { theme: shot.theme, viewport: { width: shot.width, height: 900 } });
      await live(page);
      await expect(panel(page).getByRole("listitem")).toHaveCount(5);
      await panel(page).screenshot({ path: path.join(SHOTS, `hn-${shot.name}.png`), animations: "disabled" });
    });
  }
});
