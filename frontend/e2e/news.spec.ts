import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-p2b");
const panel = (page: Page) => page.getByRole("region", { name: "World news" });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");
const copy = (page: Page) => page.getByTestId("marquee-copy");
const track = (page: Page) => copy(page).locator("xpath=..");
const left = async (page: Page) => (await copy(page).boundingBox())?.x ?? Number.NaN;
const playState = (page: Page) => track(page).evaluate((el) => getComputedStyle(el).animationPlayState);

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

test("shows the BBC WORLD chip and the headlines; the age text keeps counting", async ({ page }) => {
  await openApp(page);
  await live(page);
  await expect(panel(page).getByText("BBC WORLD")).toBeVisible();
  await expect(panel(page).getByRole("link")).toHaveCount(15); // each headline once for a screen reader
  const age = panel(page).getByRole("heading").locator("xpath=following-sibling::span");
  const before = await age.textContent();
  await expect.poll(async () => age.textContent(), { timeout: 10_000 }).not.toBe(before);
});

test("the marquee moves, pauses on hover and on keyboard focus, and resumes", async ({ page }) => {
  await openApp(page);
  await live(page);
  const start = await left(page);
  await expect.poll(() => left(page)).toBeLessThan(start - 20);
  expect(await playState(page)).toBe("running");

  await panel(page).getByRole("group", { name: "Headlines" }).hover();
  await expect.poll(() => playState(page)).toBe("paused");
  await page.mouse.move(2, 2);
  await expect.poll(() => playState(page)).toBe("running");

  await panel(page).getByRole("link").first().focus();
  await expect.poll(() => playState(page)).toBe("paused");
});

test("Pause freezes the headlines in place and Play carries on from there", async ({ page }) => {
  await openApp(page);
  await live(page);
  const marquee = panel(page).getByRole("group", { name: "Headlines" });
  // The x of the live copy's first headline, relative to the marquee: moves left while running.
  const offset = () =>
    marquee.evaluate((el) => {
      const link = el.querySelector("a");
      return link === null ? Number.NaN : link.getBoundingClientRect().x - el.getBoundingClientRect().x;
    });
  await expect.poll(offset).toBeLessThan(-30); // already scrolled on a little
  await panel(page).getByRole("button", { name: "Pause" }).click();
  await page.mouse.move(2, 2);
  const frozen = await offset();
  await page.waitForTimeout(700); // a real-time wait: nothing may move
  expect(Math.abs((await offset()) - frozen)).toBeLessThan(1.5);
  expect(frozen).toBeLessThan(-30); // it did not jump back to the start
  await panel(page).screenshot({ path: path.join(SHOTS, "news-paused-mid-run.png"), animations: "allow" });
  await panel(page).getByRole("button", { name: "Play" }).click();
  await page.mouse.move(2, 2);
  await expect.poll(offset).toBeLessThan(frozen - 20); // moves on from there
  expect(await offset()).toBeGreaterThan(frozen - 400); // and did not restart from the first headline
  await panel(page).screenshot({ path: path.join(SHOTS, "news-after-play.png"), animations: "allow" });
});

test("the copy is hidden from assistive tech and cannot be focused", async ({ page }) => {
  await openApp(page);
  await live(page);
  await expect(copy(page)).toHaveAttribute("aria-hidden", "true");
  await expect(copy(page)).toHaveAttribute("inert", "");
  expect(await copy(page).locator("a").count()).toBe(15);
  // Tab through the page: focus never lands in the copy.
  for (let i = 0; i < 60; i++) {
    await page.keyboard.press("Tab");
    const inCopy = await page.evaluate(
      () => document.activeElement?.closest("[data-testid=marquee-copy]") != null,
    );
    expect(inCopy).toBe(false);
  }
});

test("headline links open through openExternal and the page does not navigate", async ({ page }) => {
  await recordOpen(page);
  await openApp(page);
  await live(page);
  const url = page.url();
  // Keyboard focus pauses the marquee, so the link holds still for the click.
  const link = panel(page).getByRole("link", { name: /Demo headline 1:/ });
  await link.focus();
  await link.click();
  await expect
    .poll(() => page.evaluate(() => (window as unknown as { __opened: unknown[][] }).__opened))
    .toEqual([["https://example.com/news/1", "_blank", "noopener,noreferrer"]]);
  expect(page.url()).toBe(url);
});

test("reduced motion: no animation, no copy, a scrollable static row", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await openApp(page);
  await live(page);
  await expect(copy(page)).toHaveCount(0);
  const row = panel(page).getByRole("group", { name: "Headlines" });
  await expect(row).toHaveCSS("overflow-x", "auto");
  expect(await row.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
  await row.focus();
  await page.keyboard.press("ArrowRight", { delay: 50 });
  await page.keyboard.press("ArrowRight");
  await expect.poll(() => row.evaluate((el) => el.scrollLeft)).toBeGreaterThan(0);
});

test("with 'Animations' off the ticker is static too", async ({ page }) => {
  await openApp(page);
  await openSettingsTab(page, "General");
  await page.getByRole("switch", { name: "Animations" }).click();
  await page.getByRole("button", { name: "Overview", exact: true }).click();
  await live(page);
  await expect(copy(page)).toHaveCount(0);
  await expect(panel(page).getByRole("group", { name: "Headlines" })).toHaveCSS("overflow-x", "auto");
});

for (const level of ["semi", "full"] as const) {
  test(`privacy ${level}: no private string anywhere`, async ({ page }) => {
    await openApp(page);
    await live(page);
    await setPrivacy(page, level);
    await expectNoPrivateText(page, level);
    await expect(panel(page).getByText("BBC WORLD")).toBeVisible();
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
    test(`news ${shot.name}`, async ({ page }) => {
      await openApp(page, { theme: shot.theme, viewport: { width: shot.width, height: 900 } });
      await live(page);
      await expect(panel(page).getByRole("link")).toHaveCount(15);
      await panel(page).screenshot({
        path: path.join(SHOTS, `news-${shot.name}.png`),
        animations: "disabled",
      });
    });
  }
});

test("tabbing to a far headline and leaving does not break the loop (scroll reset), and Pause stops it", async ({
  page,
}) => {
  await openApp(page);
  await live(page);
  const marquee = panel(page).getByRole("group", { name: "Headlines" });
  await panel(page).getByRole("link").nth(9).focus();
  await expect(panel(page).getByRole("link").nth(9)).toBeInViewport();
  await page.getByRole("heading", { level: 1 }).click();
  await expect.poll(() => marquee.evaluate((el) => el.scrollLeft)).toBe(0);

  await panel(page).getByRole("button", { name: "Pause" }).click();
  await expect(panel(page).getByRole("button", { name: "Play" })).toHaveAttribute("aria-pressed", "true");
  await page.mouse.move(2, 2);
  await expect.poll(() => track(page).evaluate((el) => getComputedStyle(el).animationName)).toBe("none");
});
