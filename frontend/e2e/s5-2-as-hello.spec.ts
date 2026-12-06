import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { enrolDemoHello, resetDemoHello } from "./helpers/hello";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 AS against the demo server: the wipe, turning the logon switch off, and pairing or unpairing the desk ask
// Windows Hello first. The demo runs the collector's real gate (core/agents/hello_gate.py) over B1's real verifier in demo
// mode; the browser's demo signer stands in for Hello (it shows no dialog of its own). Each test first tries a move with
// no Hello key enrolled (the refusal), then enrols the demo key and does it. Screen check: each Hello step and refusal
// at 1280 and 360 px, both themes.

const SHOTS = shotsDir("s5-2-as");
const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const NOTE = "Windows Hello asks you to confirm this.";
const NOT_ON = /Windows Hello is not on for the dashboard yet/;

const agentsCard = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
const deskCard = (page: Page) => page.getByRole("region", { name: "Desk" });

async function noSideScroll(page: Page) {
  const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
  expect(wide).toBe(false);
}

async function noSeriousAxe(page: Page, include: string) {
  const results = await new AxeBuilder({ page }).include(include).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => v.id)).toEqual([]);
}

test.beforeEach(async ({ request }) => {
  await resetDemoHello(request);
  expect((await request.post(`${DEMO_URL}/api/demo/agents/reset-autostart`, { headers: HEADERS })).ok()).toBe(
    true,
  );
});

test.afterEach(async ({ request }) => {
  await resetDemoHello(request);
  await request.post(`${DEMO_URL}/api/demo/agents/reset-autostart`, { headers: HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset`, { headers: HEADERS });
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: HEADERS }); // (also unpairs the desk)
});

for (const theme of ["dark", "light"] as const) {
  for (const width of [1280, 360] as const) {
    const tag = `${String(width)}-${theme}`;
    test(`the wipe, the logon switch off and desk pairing ask Windows Hello (${theme}, ${String(width)} px)`, async ({
      page,
    }) => {
      test.slow();
      await openApp(page, { theme, viewport: { width, height: 900 } });

      // --- the wipe: refused with no Hello key, then done after Hello ---------------------------------------------
      await openSettingsTab(page, "Agents");
      await agentsCard(page).getByRole("button", { name: "Wipe…" }).click();
      const wipe = page.getByRole("dialog", { name: "Wipe all agents data?" });
      await expect(wipe).toContainText(NOTE);
      await page.screenshot({ path: path.join(SHOTS, `wipe-hello-${tag}.png`), animations: "disabled" });
      await wipe.getByRole("button", { name: "Wipe with Windows Hello" }).click();
      await expect(wipe.getByRole("alert")).toHaveText(NOT_ON);
      await expect(wipe.getByRole("button", { name: "Wipe with Windows Hello" })).toBeEnabled();
      await noSideScroll(page);
      await page.screenshot({ path: path.join(SHOTS, `wipe-refused-${tag}.png`), animations: "disabled" });
      await noSeriousAxe(page, "[role=dialog]");
      await wipe.getByRole("button", { name: "Cancel" }).click();
      await expect(agentsCard(page)).not.toContainText("Agents data wiped.");

      await enrolDemoHello(page);
      await openSettingsTab(page, "Agents");
      await agentsCard(page).getByRole("button", { name: "Wipe…" }).click();
      await wipe.getByRole("button", { name: "Wipe with Windows Hello" }).click();
      await expect(agentsCard(page).getByText("Agents data wiped.")).toBeVisible();

      // --- the logon switch: on needs no Hello, off does (refused once the key is gone, then done) ----------------
      const toggle = agentsCard(page).getByRole("switch", { name: "Start the collector at logon" });
      await toggle.click();
      await page
        .getByRole("dialog", { name: "Start the collector at logon?" })
        .getByRole("button", { name: "Turn on" })
        .click();
      await expect(toggle).toBeChecked();
      await resetDemoHello(page.request); // no Hello key: turning it off is refused
      await toggle.click();
      const off = page.getByRole("dialog", { name: "Stop starting the collector at logon?" });
      await expect(off).toContainText(NOTE);
      await page.screenshot({
        path: path.join(SHOTS, `autostart-off-hello-${tag}.png`),
        animations: "disabled",
      });
      await off.getByRole("button", { name: "Turn off with Windows Hello" }).click();
      await expect(agentsCard(page).getByRole("alert")).toHaveText(NOT_ON);
      await expect(toggle).toBeChecked(); // still on
      await agentsCard(page).getByRole("alert").scrollIntoViewIfNeeded();
      await noSideScroll(page);
      await page.screenshot({
        path: path.join(SHOTS, `autostart-off-refused-${tag}.png`),
        animations: "disabled",
      });

      await enrolDemoHello(page);
      await openSettingsTab(page, "Agents");
      await toggle.click();
      await off.getByRole("button", { name: "Turn off with Windows Hello" }).click();
      await expect(agentsCard(page).getByRole("status")).toHaveText(
        "Off. The logon task was removed and the collector stopped.",
      );
      await expect(toggle).not.toBeChecked();

      // --- the desk: pairing refused with no key, then paired and unpaired after Hello ---------------------------
      // (turning the switch off stopped the demo's collector, which checks Hello: the reset starts it again)
      expect(
        (await page.request.post(`${DEMO_URL}/api/demo/agents/reset-autostart`, { headers: HEADERS })).ok(),
      ).toBe(true);
      await resetDemoHello(page.request);
      await openSettingsTab(page, "Notifications");
      await deskCard(page).getByRole("button", { name: "Pair the desk" }).click();
      const pair = page.getByRole("dialog", { name: "Pair the desk?" });
      await expect(pair).toContainText(NOTE);
      await page.screenshot({ path: path.join(SHOTS, `desk-pair-hello-${tag}.png`), animations: "disabled" });
      await pair.getByRole("button", { name: "Pair with Windows Hello" }).click();
      await expect(pair.getByRole("alert")).toHaveText(NOT_ON);
      await noSideScroll(page);
      await page.screenshot({
        path: path.join(SHOTS, `desk-pair-refused-${tag}.png`),
        animations: "disabled",
      });
      await noSeriousAxe(page, "[role=dialog]");
      await pair.getByRole("button", { name: "Cancel" }).click();
      await expect(deskCard(page).getByText("Not paired: the desk's commands are refused.")).toBeVisible();

      await enrolDemoHello(page);
      await openSettingsTab(page, "Notifications");
      await deskCard(page).getByRole("button", { name: "Pair the desk" }).click();
      await pair.getByRole("button", { name: "Pair with Windows Hello" }).click();
      await expect(deskCard(page).getByText(/^Paired\./)).toBeVisible();
      await deskCard(page).getByRole("button", { name: "Unpair" }).click();
      const unpair = page.getByRole("dialog", { name: "Unpair the desk?" });
      await expect(unpair).toContainText("refused until you pair it again");
      await page.screenshot({
        path: path.join(SHOTS, `desk-unpair-hello-${tag}.png`),
        animations: "disabled",
      });
      await unpair.getByRole("button", { name: "Unpair with Windows Hello" }).click();
      await expect(deskCard(page).getByText("Not paired: the desk's commands are refused.")).toBeVisible();
    });
  }
}
