import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Stage 5.1 HR against the demo server: "Hide this run" in the run's details (the More fold); since 5.3 FX1 also on
// the Running now rows (e2e/s5-3-fx1.spec.ts). A late "may be stuck" run is raised (POST /api/demo/agents/raise-b4?kind=stuck, demo server only), hidden from
// its details (off the board and off the badge at once), listed under "Hidden (1)" and shown again from there.
// POST /api/demo/agents/reset-b4 puts the store back and clears the seen and hide marks after every test.
const SHOTS = shotsDir("s5-hr");
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const badge = (page: Page) => nav(page).getByTestId("agents-badge");
const board = (page: Page) => page.getByRole("tree", { name: "Live agents" });
const running = (page: Page) => page.getByRole("region", { name: "Running now" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const item = (page: Page, runId: string) =>
  board(page).locator(`[role="treeitem"][data-run-item="${runId}"]`);

async function topIds(page: Page): Promise<string[]> {
  return board(page)
    .locator('[role="treeitem"][aria-level="1"]')
    .evaluateAll((els) => els.map((el) => el.getAttribute("data-run-item") ?? ""));
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
});

for (const theme of ["light", "dark"] as const) {
  test(`a stuck run is hidden from its details and shown again from Hidden (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await expect(badge(page)).toHaveText("3");
    await nav(page)
      .getByRole("button", { name: /^Agents/ })
      .click();
    await expect(board(page)).toBeVisible();
    const before = new Set(await topIds(page));
    const raised = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=stuck`, {
      headers: DEMO_HEADERS,
    });
    expect(raised.ok()).toBe(true);
    await expect(badge(page)).toHaveText("4"); // what may be stuck counts
    let runId = "";
    await expect
      .poll(async () => {
        runId = (await topIds(page)).find((id) => id !== "" && !before.has(id)) ?? "";
        return runId;
      })
      .not.toBe("");
    // 5.3 FX1: the row has the same action (one small button; tests in e2e/s5-3-fx1.spec.ts)
    await expect(item(page, runId).getByRole("button", { name: "Hide this run" }).first()).toBeVisible();
    await item(page, runId).getByRole("button", { name: "Run details" }).first().click();
    const more = detail(page).getByRole("button", { name: /^More/ });
    await expect(more).toHaveAttribute("aria-expanded", "false");
    await more.click();
    const fold = detail(page).getByRole("region", { name: "More" });
    const hide = fold.getByRole("button", { name: "Hide this run" });
    await expect(hide).toHaveAccessibleDescription(
      "Hides it from the board. Nothing is deleted; it comes back if it does anything new.",
    );
    await fold.scrollIntoViewIfNeeded();
    await fold.screenshot({ path: path.join(SHOTS, `details-fold-${theme}.png`), animations: "disabled" });
    await hide.click();
    await expect(fold.getByRole("status")).toHaveText("Hidden from the board.");
    // off the board and off the badge at once; the details stay open on the run
    await expect(item(page, runId)).toHaveCount(0);
    await expect(badge(page)).toHaveText("3");
    await expect(fold.getByRole("button", { name: "Show again" })).toBeVisible();
    const hiddenLine = running(page).getByRole("button", { name: "Hidden (1)" });
    await expect(hiddenLine).toHaveAttribute("aria-expanded", "false");
    await hiddenLine.click();
    const list = running(page).getByRole("list", { name: "Hidden runs" });
    await expect(list.getByRole("listitem")).toHaveCount(1);
    const footer = list.locator("xpath=ancestor::div[2]");
    await footer.scrollIntoViewIfNeeded();
    await footer.screenshot({ path: path.join(SHOTS, `hidden-list-${theme}.png`), animations: "disabled" });
    await list.getByRole("button", { name: "Show again" }).click();
    await expect(item(page, runId)).toHaveCount(1);
    await expect(badge(page)).toHaveText("4");
    await expect(running(page).getByRole("button", { name: /Hidden/ })).toHaveCount(0);
  });
}
