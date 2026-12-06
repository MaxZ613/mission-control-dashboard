import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { startStack } from "./helpers/servers";
import { shotsDir } from "./helpers/shots";

// F5: the screenshots of the stage review (docs/briefs/stage-1-review.md). Each test only takes pictures; the
// behaviour is covered by the other specs.
const SHOTS = shotsDir("stage-1");
const LAYOUTS = ["overview", "focus", "markets"] as const;
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage: true });

for (const theme of ["dark", "light"] as const) {
  for (const layout of LAYOUTS) {
    test(`${layout} at 1440 (${theme})`, async ({ page }) => {
      await openApp(page, { theme, layout });
      await live(page);
      await shot(page, `${layout}-1440-${theme}`);
    });
  }
  test(`settings at 1440 (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await openSettingsTab(page, "Data sources");
    await expect(page.getByRole("region", { name: "Data sources" }).getByText("Live")).toHaveCount(6);
    await shot(page, `settings-1440-${theme}`);
  });
}

for (const width of [2560, 1920, 1100, 720]) {
  test(`overview at ${String(width)} (dark)`, async ({ page }) => {
    await openApp(page, { viewport: { width, height: width > 1440 ? 1300 : 900 } });
    await live(page);
    await shot(page, `overview-${String(width)}-dark`);
  });
}

for (const level of ["off", "semi", "full"] as const) {
  test(`overview with privacy ${level}`, async ({ page }) => {
    await openApp(page);
    await live(page);
    await setPrivacy(page, level);
    await shot(page, `overview-privacy-${level}`);
  });
}

test("the backend-down banner", async ({ page }) => {
  test.setTimeout(120_000); // starts its own stack, then waits for the banner (up to 45 s)
  const stack = await startStack("ok");
  try {
    await openApp(page, { baseUrl: stack.url });
    await live(page);
    stack.killBackend();
    await expect(page.getByRole("alert").getByText("Backend unreachable")).toBeVisible({ timeout: 45_000 });
    await shot(page, "backend-down-banner");
  } finally {
    await stack.stop();
  }
});

test("the 'Backend could not start' screen", async ({ page }) => {
  // In the real app the Rust command rejects when the sidecar never answered; here the page believes it is in Tauri.
  await page.addInitScript(() => {
    const scope = globalThis as unknown as Record<string, unknown>;
    scope["isTauri"] = true;
    // The custom title bar (polish 2A) reads the current window and listens for resizes, so the fake needs window
    // metadata and answers those calls; only the sidecar command fails.
    scope["__TAURI_INTERNALS__"] = {
      metadata: { currentWindow: { label: "main" }, currentWebview: { windowLabel: "main", label: "main" } },
      transformCallback: () => 0,
      invoke: (cmd: string) =>
        cmd === "get_api_base"
          ? // Tauri rejects a failed command with a plain string, as the Rust side does.
            // eslint-disable-next-line @typescript-eslint/prefer-promise-reject-errors
            Promise.reject(
              "The backend did not answer within 20 s. Its log is backend.log in the app's data folder.",
            )
          : Promise.resolve(cmd.startsWith("plugin:event|listen") ? 1 : false),
    };
  });
  await page.setViewportSize({ width: 1440, height: 980 });
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Backend could not start" })).toBeVisible();
  await shot(page, "backend-could-not-start");
});

// The switch as a rounded rectangle (user, 2026-11-14): close-ups of the Animations row, on and off, with focus.
for (const theme of ["dark", "light"] as const) {
  test(`the Animations switch close-up (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await openSettingsTab(page, "General");
    const row = page.getByRole("switch", { name: "Animations" }).locator("xpath=ancestor::*[3]");
    const toggle = page.getByRole("switch", { name: "Animations" });
    await expect(toggle).toBeChecked();
    await row.screenshot({ path: path.join(SHOTS, `switch-on-${theme}.png`), animations: "disabled" });
    await toggle.click();
    await expect(toggle).not.toBeChecked();
    await row.screenshot({ path: path.join(SHOTS, `switch-off-${theme}.png`), animations: "disabled" });
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(toggle).toBeFocused();
    await row.screenshot({ path: path.join(SHOTS, `switch-focus-${theme}.png`), animations: "disabled" });
  });
}
