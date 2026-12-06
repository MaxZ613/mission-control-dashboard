import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy, type Level } from "./helpers/privacy";
import { startStack, type Stack } from "./helpers/servers";
import { shotsDir } from "./helpers/shots";

// F5 (W2 review): a real finance error names the symbol ("VOO: last_price invalid"). The demo's leak scenarios send
// exactly that; the scan must find nothing private at semi and full, in the Stale pill (text, label, tooltip) and in
// the unavailable reason, while "off" still shows the raw text.
const SHOTS = shotsDir("stage-1");
const LEVELS: readonly Level[] = ["off", "semi", "full"];
const markets = (page: Page) => page.getByRole("region", { name: "Markets" });

async function openTooltipOfStalePill(page: Page): Promise<void> {
  await markets(page)
    .getByRole("button", { name: /^Stale/ })
    .focus();
  await expect(page.getByRole("tooltip")).toBeVisible();
}

test.describe("a stale finance source whose error names a symbol", () => {
  let stack: Stack;
  test.beforeAll(async () => {
    stack = await startStack("leak-stale");
  });
  test.afterAll(async () => {
    await stack.stop();
  });

  test("shows the raw error at off and nothing private at semi and full (pill text, label and tooltip)", async ({
    page,
  }) => {
    await openApp(page, { baseUrl: stack.url });
    // Succeeds once, then fails on the next 5 s refresh: the pill appears on its own.
    await expect(markets(page).getByRole("button", { name: /^Stale/ })).toBeVisible({ timeout: 30_000 });
    for (const level of LEVELS) {
      await setPrivacy(page, level);
      const pill = markets(page).getByRole("button", { name: /^Stale/ });
      await expect(pill).toHaveAttribute(
        "aria-label",
        level === "off" ? /VOO: last_price invalid/ : /Source error$/,
      );
      await openTooltipOfStalePill(page);
      await expect(page.getByRole("tooltip")).toContainText(
        level === "off" ? "last_price invalid" : "Source error",
      );
      await expectNoPrivateText(page, level);
      if (level !== "off") await expect(page.locator("body")).not.toContainText("last_price");
      await page.keyboard.press("Escape");
    }
  });

  test("screenshot: a stale widget", async ({ page }) => {
    await openApp(page, { baseUrl: stack.url, layout: "markets" });
    await expect(markets(page).getByRole("button", { name: /^Stale/ })).toBeVisible({ timeout: 30_000 });
    await markets(page)
      .getByRole("button", { name: /^Stale/ })
      .focus();
    await expect(page.getByRole("tooltip")).toBeVisible();
    await page.screenshot({ path: path.join(SHOTS, "stale-widget.png"), animations: "disabled" });
    await page.keyboard.press("Escape");
    await setPrivacy(page, "semi");
    await markets(page)
      .getByRole("button", { name: /^Stale/ })
      .focus();
    await expect(page.getByRole("tooltip")).toContainText("Source error");
    await page.screenshot({ path: path.join(SHOTS, "stale-widget-semi.png"), animations: "disabled" });
  });
});

test.describe("an unavailable finance source whose error names a symbol", () => {
  let stack: Stack;
  test.beforeAll(async () => {
    stack = await startStack("leak-unavailable");
  });
  test.afterAll(async () => {
    await stack.stop();
  });

  test("shows the raw reason at off and 'Data unavailable' at semi and full, with nothing private anywhere", async ({
    page,
  }) => {
    await openApp(page, { baseUrl: stack.url });
    await expect(markets(page).getByText("Not available yet")).toBeVisible({ timeout: 30_000 });
    for (const level of LEVELS) {
      await setPrivacy(page, level);
      await expect(markets(page)).toContainText(
        level === "off" ? "VOO: last_price invalid" : "Data unavailable",
      );
      await expectNoPrivateText(page, level);
    }
  });
});
