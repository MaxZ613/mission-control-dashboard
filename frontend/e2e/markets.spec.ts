import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-ws");
const panel = (page: Page) => page.getByRole("region", { name: "Markets" });
const prices = async (page: Page) => (await panel(page).locator("li .mono").allTextContents()).join("|");

test("shows both tickers with live values that change over time", async ({ page }) => {
  await openApp(page);
  const tickers = panel(page).getByRole("list", { name: "Tickers" });
  await expect(tickers.getByRole("listitem")).toHaveCount(2);
  await expect(tickers.getByRole("listitem").first()).toContainText("VOO");
  await expect(tickers.getByRole("listitem").nth(1)).toContainText("SCHD");
  await expect(panel(page)).toContainText("Today");
  const first = await prices(page);
  await expect.poll(() => prices(page), { timeout: 45_000 }).not.toBe(first);
});

test("masks symbols at semi and dollar amounts at full, never the percent", async ({ page }) => {
  await openApp(page);
  await expect(panel(page).getByRole("listitem")).toHaveCount(2);
  await setPrivacy(page, "semi");
  await expectNoPrivateText(page, "semi");
  await expect(panel(page).getByText(/\$\d/).first()).toBeVisible();
  await setPrivacy(page, "full");
  await expectNoPrivateText(page, "full");
  await expect(panel(page).getByText(/\$/)).toHaveCount(0);
  await expect(panel(page).getByText(/%$/).first()).toBeVisible();
  await setPrivacy(page, "off");
  await expect(panel(page)).toContainText("VOO");
});

test("the symbol's tooltip names the fund, and keyboard focus reaches it", async ({ page }) => {
  await openApp(page);
  await panel(page).getByRole("button", { name: "VOO" }).focus();
  await expect(page.getByRole("tooltip")).toContainText("VANGUARD S&P 500 ETF");
});

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical on Overview (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await expect(panel(page).getByRole("listitem")).toHaveCount(2);
    const results = await new AxeBuilder({ page }).analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  });
}

const chart = (page: Page) =>
  panel(page)
    .getByRole("group", { name: /^Price history/ })
    .first();
const tip = (page: Page) => panel(page).getByTestId("spark-tip");

test("hovering a line shows a guide, a dot and a card with price, change and time; leaving hides it", async ({
  page,
}) => {
  await openApp(page);
  await expect(panel(page).getByRole("listitem")).toHaveCount(2);
  await chart(page).hover();
  await expect(tip(page)).toBeVisible();
  await expect(tip(page)).toContainText(/\$\d/);
  await expect(tip(page)).toContainText(/\d\d:\d\d/);
  await expect(tip(page)).toContainText(/%/);
  await expect(chart(page).locator("circle")).toHaveCount(1);
  await expect(chart(page).getByTestId("spark-guide")).toHaveCount(1);
  const card = await tip(page).boundingBox();
  const area = await panel(page).boundingBox();
  expect(card).not.toBeNull();
  expect(area).not.toBeNull();
  if (card !== null && area !== null) {
    expect(card.x).toBeGreaterThanOrEqual(area.x);
    expect(card.x + card.width).toBeLessThanOrEqual(area.x + area.width);
  }
  await page.mouse.move(2, 2);
  await expect(tip(page)).toHaveCount(0);
});

test("the keyboard moves along the line and Esc hides the card", async ({ page }) => {
  await openApp(page);
  await expect(panel(page).getByRole("listitem")).toHaveCount(2);
  await chart(page).focus();
  await expect(tip(page)).toHaveCount(0);
  await page.keyboard.press("ArrowLeft");
  await expect(tip(page)).toBeVisible();
  const last = await tip(page).textContent();
  await page.keyboard.press("Home");
  await expect.poll(() => tip(page).textContent()).not.toBe(last);
  await page.keyboard.press("Escape");
  await expect(tip(page)).toHaveCount(0);
});

test("at full privacy the card has no dollar amounts", async ({ page }) => {
  await openApp(page);
  await expect(panel(page).getByRole("listitem")).toHaveCount(2);
  await setPrivacy(page, "full");
  await chart(page).hover();
  await expect(tip(page)).toContainText(/%/);
  await expect(tip(page)).not.toContainText("$");
  await panel(page).screenshot({
    path: path.join(SHOTS, "markets-tooltip-full.png"),
    animations: "disabled",
  });
});

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical with the card open (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await expect(panel(page).getByRole("listitem")).toHaveCount(2);
    await chart(page).hover();
    await expect(tip(page)).toBeVisible();
    const results = await new AxeBuilder({ page }).analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
    await panel(page).screenshot({
      path: path.join(SHOTS, `markets-tooltip-${theme}.png`),
      animations: "disabled",
    });
  });
}

test.describe("screenshots", () => {
  for (const [theme, width] of [
    ["dark", 1440],
    ["light", 1440],
    ["dark", 720],
  ] as const) {
    test(`Markets at ${String(width)} (${theme})`, async ({ page }) => {
      await openApp(page, { theme, viewport: { width, height: 980 } });
      await expect(panel(page).getByRole("listitem")).toHaveCount(2);
      await panel(page).screenshot({
        path: path.join(SHOTS, `markets-${String(width)}-${theme}.png`),
        animations: "disabled",
      });
    });
  }
});
