import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-w3");
const panel = (page: Page) => page.getByRole("region", { name: "Pipeline log" });
const box = (page: Page) => panel(page).getByRole("log", { name: "Pipeline log" });

/**
 * Serves the demo's `/api/pipeline-log` answer plus `extra(n)` further lines, where n is the number of answers given so
 * far: the demo's own file never changes, so this is how the test makes the log grow while the page polls it.
 */
async function growingLog(page: Page, extra: (n: number) => number) {
  let answers = 0;
  await page.route(/\/api\/pipeline-log/, async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const real = await route.fetch();
    if (real.status() !== 200) return route.fulfill({ response: real });
    const body = (await real.json()) as { entries: object[] };
    answers += 1;
    const added = Array.from({ length: extra(answers) }, (_, i) => {
      const message = `live line ${String(i)}`;
      return { raw: `[12:00:00] [OK] ${message}`, time: "12:00:00", tags: ["OK"], message };
    });
    return route.fulfill({ response: real, json: { ...body, entries: [...body.entries, ...added] } });
  });
}

const scrollState = (page: Page) =>
  box(page).evaluate((el) => ({ gap: el.scrollHeight - el.scrollTop - el.clientHeight, top: el.scrollTop }));

test.describe("pipeline log widget", () => {
  test("shows the demo's lines with their prefix, a 30 / 100 meta, and a scroll box at the bottom", async ({
    page,
  }) => {
    await openApp(page);
    await expect(box(page)).toBeVisible();
    await expect(box(page).getByRole("listitem")).toHaveCount(30);
    await expect(panel(page).getByText("30 / 100")).toBeVisible();
    await expect(panel(page).getByText("stray line without a timestamp")).toBeVisible();
    await expect(panel(page).getByText("[CLAUDE]").first()).toBeVisible();
    expect((await scrollState(page)).gap).toBeLessThanOrEqual(4);
    // a bounded scroll box: it stays inside its card and scrolls, whatever the card's size (wi-c made it 8 by 6 rows)
    const { height, full } = await box(page).evaluate((el) => ({
      height: el.clientHeight,
      full: el.scrollHeight,
    }));
    const card = await panel(page).boundingBox();
    expect(height).toBeLessThan(card?.height ?? 0);
    expect(full).toBeGreaterThan(height);
  });

  test("privacy: the message is a bar at semi and full, the prefix stays", async ({ page }) => {
    await openApp(page);
    await expect(box(page).getByRole("listitem")).toHaveCount(30);
    for (const level of ["semi", "full"] as const) {
      await setPrivacy(page, level);
      await expectNoPrivateText(page, level);
      await expect(
        panel(page)
          .getByText(/^\[\d\d:\d\d:\d\d\]$/)
          .first(),
      ).toBeVisible();
      await expect(panel(page).getByText("stray line")).toHaveCount(0);
      await expect(box(page).getByText("Messages hidden")).toHaveCount(1);
      await expect(box(page).getByRole("img", { name: "hidden" })).toHaveCount(0);
    }
    await setPrivacy(page, "off");
    await expect(
      panel(page)
        .getByText(/Confidential-Merger-Memo/)
        .first(),
    ).toBeVisible();
  });

  test("new lines arrive live; the view follows them only while it is at the bottom", async ({ page }) => {
    await growingLog(page, (n) => Math.min(n, 60)); // one more line per answer (about one a second)
    await openApp(page);
    await expect(panel(page).getByText(/^\d+ \/ 100$/)).toBeVisible();
    const count = () => box(page).getByRole("listitem").count();
    const start = await count();
    await expect.poll(count, { timeout: 15_000 }).toBeGreaterThan(start + 2);
    await expect.poll(async () => (await scrollState(page)).gap, { timeout: 5000 }).toBeLessThanOrEqual(4);

    await box(page).evaluate((el) => {
      el.scrollTop = 0; // the reader scrolls up
      el.dispatchEvent(new Event("scroll"));
    });
    const grown = await count();
    await expect.poll(count, { timeout: 15_000 }).toBeGreaterThan(grown + 1);
    expect((await scrollState(page)).top).toBe(0); // left where the reader put it

    await box(page).evaluate((el) => {
      el.scrollTop = el.scrollHeight;
      el.dispatchEvent(new Event("scroll"));
    });
    const again = await count();
    await expect.poll(count, { timeout: 15_000 }).toBeGreaterThan(again);
    await expect.poll(async () => (await scrollState(page)).gap, { timeout: 5000 }).toBeLessThanOrEqual(4);
  });

  test("the scroll box can be focused and scrolled with the keyboard", async ({ page }) => {
    await openApp(page);
    await expect(box(page).getByRole("listitem")).toHaveCount(30);
    await box(page).focus();
    await expect(box(page)).toBeFocused();
    await page.keyboard.press("Home");
    await expect.poll(async () => (await scrollState(page)).top).toBe(0);
  });

  for (const theme of ["dark", "light"] as const) {
    test(`axe finds nothing serious or critical on Overview (${theme})`, async ({ page }) => {
      await openApp(page, { theme, layout: "overview" });
      await expect(box(page).getByRole("listitem")).toHaveCount(30);
      const results = await new AxeBuilder({ page }).analyze();
      const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
      expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
    });
  }

  test("screenshots", async ({ page }) => {
    for (const [width, theme] of [
      [1440, "dark"],
      [1440, "light"],
      [720, "dark"],
    ] as const) {
      await openApp(page, { theme, layout: "overview", viewport: { width, height: 980 } });
      await expect(box(page).getByRole("listitem")).toHaveCount(30);
      await panel(page).scrollIntoViewIfNeeded();
      await panel(page).screenshot({ path: path.join(SHOTS, `log-${String(width)}-${theme}.png`) });
    }
  });
});
