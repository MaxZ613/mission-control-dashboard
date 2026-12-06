import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, extendTimeout, goToAgents, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// 5.3 E2b against the demo server, at 1280 and 360 px in both themes:
// item 5: "Seen" on the demo's failed row in Needs you: the row leaves at once (and the badge drops by one), by the same
//   mark-seen change as Your turn; the demo stand-in applies the collector's own settings rules in memory;
// item 7: "Mark finished" in the run details of an idle session (a late "your turn" run, POST
//   /api/demo/agents/raise-b4?kind=finished, demo server only): the row leaves Running now for the Finished fold (not
//   Hidden), "Moved to Finished." with Undo, and Undo brings it back. reset-b4 puts the store back and clears the marks
//   after every test.
const SHOTS = shotsDir("s5-3-e2b");
const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const FAILED_SEEN_TITLE = "Clear it from Needs you; it comes back only if this run fails again";
const FINISH_EXPLAINER =
  "Moves it to Finished now, without hiding it. It comes back to Running now when it starts a new turn.";
const SIZES = [
  { name: "1280", viewport: { width: 1280, height: 900 } },
  { name: "360", viewport: { width: 360, height: 800 } },
] as const;
const needsList = (page: Page) => page.getByRole("list", { name: "Needs attention, oldest first" });
const board = (page: Page) => page.getByRole("tree", { name: "Live agents" });
const running = (page: Page) => page.getByRole("region", { name: "Running now" });
const detail = (page: Page) => page.getByRole("region", { name: "Run details" });
const badge = (page: Page) => page.getByRole("navigation", { name: "Main" }).getByTestId("agents-badge");
const item = (page: Page, runId: string) =>
  board(page).locator(`[role="treeitem"][data-run-item="${runId}"]`);

test.afterEach(async ({ request }) => {
  expect((await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: HEADERS })).ok()).toBe(true);
});

async function topIds(page: Page): Promise<string[]> {
  return board(page)
    .locator('[role="treeitem"][aria-level="1"]')
    .evaluateAll((els) => els.map((el) => el.getAttribute("data-run-item") ?? ""));
}

async function noSeriousAxe(page: Page, selector: string) {
  const results = await new AxeBuilder({ page }).include(selector).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

for (const theme of ["light", "dark"] as const) {
  for (const size of SIZES) {
    test(`Seen clears the failed row from Needs you (${theme}, ${size.name})`, async ({ page }) => {
      await openApp(page, { theme, viewport: size.viewport });
      await goToAgents(page);
      await expect(needsList(page)).toBeVisible();
      const seen = needsList(page).locator(`button[title="${FAILED_SEEN_TITLE}"]`);
      await expect(seen).toHaveCount(1); // the demo's one failed run; waiting rows have no Seen
      const row = needsList(page).getByRole("listitem").filter({ has: seen });
      const before = await needsList(page).getByRole("listitem").count();
      const box = await seen.boundingBox();
      expect(box !== null && box.x >= 0 && box.x + box.width <= size.viewport.width).toBe(true); // never clipped
      await needsList(page).screenshot({
        path: path.join(SHOTS, `needs-you-failed-seen-${theme}-${size.name}.png`),
        animations: "disabled",
      });
      await noSeriousAxe(page, '[aria-label="Needs attention, oldest first"]');
      const wide = size.viewport.width > 720;
      const count = wide ? Number(await badge(page).textContent()) : 0;
      await seen.click();
      await expect(row).toHaveCount(0);
      await expect(needsList(page).getByRole("listitem")).toHaveCount(before - 1);
      if (wide) await expect(badge(page)).toHaveText(String(count - 1)); // the server's count follows, not only the row
      // a reload asks the server again: the mark is the collector's, so the row stays away
      await page.reload();
      await goToAgents(page).catch(() => undefined);
      await expect(needsList(page)).toBeVisible();
      await expect(needsList(page).locator(`button[title="${FAILED_SEEN_TITLE}"]`)).toHaveCount(0);
      await needsList(page).screenshot({
        path: path.join(SHOTS, `needs-you-after-seen-${theme}-${size.name}.png`),
        animations: "disabled",
      });
    });

    test(`Mark finished moves an idle session to Finished and Undo brings it back (${theme}, ${size.name})`, async ({
      page,
    }) => {
      extendTimeout(60_000); // the raised run reaches the board at the next live poll (up to 15 s)
      await openApp(page, { theme, viewport: size.viewport });
      await goToAgents(page);
      await expect(board(page)).toBeVisible();
      const before = new Set(await topIds(page));
      const raised = await page.request.post(`${DEMO_URL}/api/demo/agents/raise-b4?kind=finished`, {
        headers: HEADERS,
      });
      expect(raised.ok()).toBe(true);
      let runId = "";
      await expect
        .poll(
          async () => {
            runId = (await topIds(page)).find((id) => id !== "" && !before.has(id)) ?? "";
            return runId;
          },
          { timeout: 30_000 },
        )
        .not.toBe("");
      await item(page, runId).getByRole("button", { name: "Run details" }).first().click();
      const finish = detail(page).getByRole("button", { name: "Mark finished" });
      await expect(finish).toHaveAccessibleDescription(FINISH_EXPLAINER);
      const rowArea = detail(page).locator("[data-finish-row]");
      await rowArea.scrollIntoViewIfNeeded();
      const box = await rowArea.boundingBox();
      expect(box !== null && box.x >= 0 && box.x + box.width <= size.viewport.width + 1).toBe(true);
      await rowArea.screenshot({
        path: path.join(SHOTS, `details-mark-finished-${theme}-${size.name}.png`),
        animations: "disabled",
      });
      await noSeriousAxe(page, "[data-finish-row]");
      const foldNow = page.getByRole("button", { name: /\d+ finished$/ });
      const foldLine = (await foldNow.count()) > 0 ? ((await foldNow.textContent()) ?? "") : ""; // none: no fold yet
      const finishedBefore = Number(/(\d+) finished/.exec(foldLine)?.[1] ?? "0");
      await finish.click();
      await expect(rowArea.getByRole("status")).toContainText("Moved to Finished.");
      // off Running now, into the Finished fold (not Hidden)
      await expect(item(page, runId)).toHaveCount(0);
      await expect(running(page).getByRole("button", { name: /Hidden \(/ })).toHaveCount(0);
      const fold = page.getByRole("button", {
        name: new RegExp(`\\b${String(finishedBefore + 1)} finished$`),
      });
      await expect(fold).toBeVisible();
      if ((await fold.getAttribute("aria-expanded")) !== "true") await fold.click();
      const finished = page.getByRole("tree", { name: "Finished agents" });
      await expect(finished.locator(`[role="treeitem"][data-run-item="${runId}"]`)).toHaveCount(1);
      await rowArea.scrollIntoViewIfNeeded();
      await rowArea.screenshot({
        path: path.join(SHOTS, `details-moved-to-finished-${theme}-${size.name}.png`),
        animations: "disabled",
      });
      await rowArea.getByRole("button", { name: "Undo" }).click();
      await expect(rowArea.getByRole("status")).toHaveText("Back in Running now.");
      await expect(item(page, runId)).toHaveCount(1);
    });
  }
}
