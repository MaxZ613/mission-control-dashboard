import { expect, type APIRequestContext, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT } from "./app";
import { openSettingsTab } from "./settings";

/*
 * 5.2 AS: the wipe, turning the logon switch off and pairing or unpairing the desk ask Windows Hello first. On the demo
 * server, B1's real verifier (demo mode) accepts the browser's demo key once it is enrolled, and the demo signer stands
 * in for Hello (no dialog of its own). These helpers enrol it and pair the desk through the app's real Hello step.
 */

const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };

/** Settings → Launch & approvals → Security: enrol the demo key (the first key needs no proof). Leaves that tab open. */
export async function enrolDemoHello(page: Page): Promise<void> {
  // a reload first: the Security card's answer is cached, and a test may have reset the demo's presence since
  await page.reload();
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  const enrol = security.getByRole("button", { name: "Enrol Hello key" });
  if (await enrol.isVisible()) await enrol.click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
}

/** The demo's presence back to "nothing enrolled" (each spec that enrols puts it back after). */
export async function resetDemoHello(request: APIRequestContext): Promise<void> {
  const reset = await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
  expect(reset.ok()).toBe(true);
}

/** Settings → Notifications → Desk: Pair the desk, through its Hello step (the demo key must be enrolled). */
export async function pairDeskWithHello(page: Page): Promise<void> {
  await openSettingsTab(page, "Notifications");
  const card = page.getByRole("region", { name: "Desk" });
  await card.getByRole("button", { name: /^Pair (the desk|again)$/ }).click();
  const dialog = page.getByRole("dialog", { name: "Pair the desk?" });
  await dialog.getByRole("button", { name: "Pair with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  await expect(card.getByText(/^Paired\./)).toBeVisible();
}

/** Unpair, through its Hello step. */
export async function unpairDeskWithHello(page: Page): Promise<void> {
  const card = page.getByRole("region", { name: "Desk" });
  await card.getByRole("button", { name: "Unpair" }).click();
  const dialog = page.getByRole("dialog", { name: "Unpair the desk?" });
  await dialog.getByRole("button", { name: "Unpair with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  await expect(card.getByText("Not paired: the desk's commands are refused.")).toBeVisible();
}
