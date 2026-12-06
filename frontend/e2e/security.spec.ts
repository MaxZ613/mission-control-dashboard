import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { openApp } from "./helpers/app";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 4 B1 against the demo server: Settings → Security with the demo presence signer (the browser has no Hello; the
// stand-in signs with the fixed, public demo key, src/security/demoPresenceKey.ts). The demo collector runs the real
// core/agents/presence.py in demo mode (the only place that accepts the demo key), in the demo's temp folder: the
// enrolment, the challenge and the removal signature are checked by the real verifier. POST /api/demo/presence/reset
// puts it back to "nothing enrolled, no alerts" after the test.

const SHOTS = shotsDir("s4-b1");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = { Origin: `http://localhost:${String(vitePort)}` };
const DEMO_FINGERPRINT = "3d613af569529b78a9d5cd4b" + "d0a27c27e104a2f545db" + "efa7078c27109e67662a";
const GROUPED = (DEMO_FINGERPRINT.match(/.{8}/g) ?? []).join(" ");

const card = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
const shotCard = (page: Page, name: string) =>
  card(page).screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

async function openSecurity(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await openSettingsTab(page, "Launch & approvals");
  await card(page).scrollIntoViewIfNeeded();
  await expect(card(page)).toBeVisible();
}

test.beforeEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/presence/reset`, { headers: ORIGIN });
});

test("enrol with the demo signer, see the fingerprint, remove", async ({ page }) => {
  await openSecurity(page);
  await expect(card(page).getByText("Not enrolled", { exact: true })).toBeVisible();
  await expect(card(page)).toContainText("Demo presence key: this browser build signs with a fixed test key");
  await expect(card(page)).toContainText("Hello detects tampering, it doesn't prevent it.");
  await expect(card(page)).toContainText("stop the collector and replace both of its files");
  await shotCard(page, "security-not-enrolled-dark");

  await card(page).getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(card(page).getByText("Enrolled", { exact: true })).toBeVisible();
  await expect(card(page).getByTestId("presence-fingerprint")).toHaveText(GROUPED);
  const alerts = card(page).getByRole("list", { name: "Hello key alerts" });
  await expect(alerts.getByRole("listitem")).toHaveCount(1);
  await expect(alerts.getByRole("listitem").first()).toContainText("A Hello key was enrolled");
  await shotCard(page, "security-enrolled-dark");

  // removal: a challenge bound to the key, the demo key's signature over it, checked by the collector
  await card(page).getByRole("button", { name: "Remove Hello key" }).click();
  await expect(card(page).getByText("Not enrolled", { exact: true })).toBeVisible();
  await expect(card(page).getByTestId("presence-fingerprint")).toBeHidden();
  await expect(alerts.getByRole("listitem").first()).toContainText("The Hello key was removed");
  await expect(alerts.getByRole("listitem")).toHaveCount(2);
  await shotCard(page, "security-removed-dark");
});

test("the enrolled card in the light theme", async ({ page }) => {
  await openSecurity(page, "light");
  await card(page).getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(card(page).getByTestId("presence-fingerprint")).toHaveText(GROUPED);
  await shotCard(page, "security-enrolled-light");
});

test("an enrolment is a toast at the shell's next look", async ({ page }) => {
  await openSecurity(page);
  await card(page).getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(card(page).getByText("Enrolled", { exact: true })).toBeVisible();
  // the shell looks once at start (nothing then) and every minute; a restart looks at once and toasts the new alert
  await page.reload();
  type WithLog = Window & { __mcToasts?: { shown: { title: string }[] } };
  await expect
    .poll(() => page.evaluate(() => ((window as WithLog).__mcToasts?.shown ?? []).map((t) => t.title)))
    .toContain("A Hello key was enrolled");
});
