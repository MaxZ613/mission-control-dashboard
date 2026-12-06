import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, privateData, setPrivacy } from "./helpers/privacy";
import { enrolDemoHello, resetDemoHello } from "./helpers/hello";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";
import { expandAll } from "./helpers/tree";

// Stage 3 A3 against the demo server: the Agents preset (from the sidebar entry), the three agents widgets, the badge,
// privacy at every level, and Settings → Agents data → wipe. The demo store (tools/demo_agents.py) has three runs that
// need attention (one waiting for approval, one for input, one failed) and refills itself 5 s after a wipe.

const SHOTS = shotsDir("s3-a3");
const shot = (page: Page, name: string, fullPage = false) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsEntry = (page: Page) => nav(page).getByRole("button", { name: /^Agents/ });
const PROJECTS = ["DemoProject Orion", "DemoProject Vega", "DemoProject Lyra"];

async function openAgents(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await openAgentsGrid(page);
  await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
  await expandAll(page.getByRole("tree", { name: "Live agents" })); // B6b: the grid's families start closed
}

test("the Agents grid layout (the Agents page's Grid layout) has the three widgets and the log; the badge counts what needs you", async ({
  page,
}) => {
  await openApp(page);
  await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 3 need attention");
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
  // the preset is the entry, not a second row under Layouts
  await expect(nav(page).getByRole("button", { name: /^Agents/ })).toHaveCount(1);
  await openAgents(page);
  await expect(agentsEntry(page)).toHaveAttribute("aria-current", "page");
  for (const title of ["Agents", "Needs attention", "Agent usage", "Pipeline log"])
    await expect(page.getByRole("region", { name: title })).toBeVisible();

  const board = page.getByRole("tree", { name: "Live agents" });
  await expect(board).toContainText("DemoProject Orion");
  await expect(board).toContainText("claude-opus-5-5");
  await expect(board).toContainText("subagent"); // folded under its parent
  await expect(board.getByRole("img", { name: "Antigravity" }).first()).toBeVisible(); // its model is not reported
  const attention = page.getByRole("list", { name: "Needs attention, oldest first" });
  await expect(attention.getByRole("listitem")).toHaveCount(3);
  await expect(attention).toContainText("Needs approval");
  await expect(attention).toContainText("Needs input");
  await expect(attention).toContainText("Failed");
  const usage = page.getByRole("region", { name: "Agent usage" });
  await expect(usage.getByRole("region", { name: "Claude usage" })).toBeVisible();
  await expect(usage.getByRole("region", { name: "Antigravity usage" })).toBeVisible();
  // the demo is priced by A6's real table at read time: Antigravity by the assumed and tier-mapped models, plus (A8)
  // its image-generator subagent's two billed images at $0.04 each; Claude partly (Haiku with cache tokens has no
  // price: "≥")
  const antigravity = usage.getByRole("region", { name: "Antigravity usage" });
  await expect(antigravity).toContainText("estimate (assumed model) · incl. 2 images");
  await expect(antigravity).toContainText("$");
  const claude = usage.getByRole("region", { name: "Claude usage" });
  await expect(claude).toContainText("≥ $");
  await expect(claude).toContainText("estimate (subscription)");
});

test("no project name at semi or full on the Agents preset, in text or attributes; they show at off", async ({
  page,
}) => {
  await openAgents(page);
  for (const project of PROJECTS.slice(0, 2)) await expect(page.getByText(project).first()).toBeVisible();
  expect(privateData().strings).toEqual(expect.arrayContaining(PROJECTS));
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    // the next answer comes from the server at the new level (it masks too): wait for it, then scan
    await expect(
      page.getByRole("tree", { name: "Live agents" }).getByRole("img", { name: "hidden" }).first(),
    ).toBeVisible();
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, PROJECTS)).toEqual([]);
  }
  // at full the models fold away from the usage (the server says "other")
  await expect(page.getByRole("region", { name: "Agent usage" })).not.toContainText("claude-opus-5-5");
  await setPrivacy(page, "off");
  await expect(page.getByText("DemoProject Orion").first()).toBeVisible();
});

test("Settings → Agents data shows the collector and the store, and wipes it after a confirm", async ({
  page,
}) => {
  await openApp(page);
  await openSettingsTab(page, "Agents");
  const card = page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
  await expect(card.getByText("Running")).toBeVisible();
  await expect(card).toContainText("Stored events");
  await expect(card).toContainText("Costs are estimates");

  await card.getByRole("button", { name: "Wipe…" }).click();
  const dialog = page.getByRole("dialog", { name: "Wipe all agents data?" });
  await expect(dialog).toContainText("can't be undone");
  await expect(dialog.getByRole("switch", { name: "Also reset the salt" })).not.toBeChecked();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();

  // 5.2 AS: the wipe asks Windows Hello (the demo key, enrolled first; put back after)
  await enrolDemoHello(page);
  await openSettingsTab(page, "Agents");
  await card.getByRole("button", { name: "Wipe…" }).click();
  await expect(dialog).toContainText("Windows Hello asks you to confirm this.");
  await dialog.getByRole("button", { name: "Wipe with Windows Hello" }).click();
  await expect(card.getByText("Agents data wiped.")).toBeVisible();
  await resetDemoHello(page.request);
  // the store is empty right after (the badge goes), then the demo refills it
  await expect(nav(page).getByTestId("agents-badge")).toBeHidden({ timeout: 20_000 });
  await expect(nav(page).getByTestId("agents-badge")).toHaveText("3", { timeout: 40_000 });
});

for (const theme of ["dark", "light"] as const) {
  test(`pictures (${theme})`, async ({ page }) => {
    await openAgents(page, theme);
    await page.waitForTimeout(600);
    await shot(page, `agents-preset-${theme}`, true);
    await setPrivacy(page, "full");
    await expect(
      page.getByRole("tree", { name: "Live agents" }).getByRole("img", { name: "hidden" }).first(),
    ).toBeVisible();
    await shot(page, `agents-preset-full-${theme}`, true);
    await setPrivacy(page, "off");
    await page.setViewportSize({ width: 1000, height: 900 });
    await page.waitForTimeout(300);
    await shot(page, `agents-collapsed-sidebar-${theme}`);
    await page.setViewportSize({ width: 1440, height: 980 });
    await openSettingsTab(page, "Agents");
    const card = page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
    await card.scrollIntoViewIfNeeded();
    await expect(card.getByText("Running")).toBeVisible();
    // The sidebar stays at the top of the viewport while the page scrolls (sticky). A full-page capture paints a sticky
    // element where the current scroll leaves it (it showed the sidebar halfway down), so go back to the top first.
    const scrolled = await page.evaluate(() => ({
      scrollY: window.scrollY,
      sidebarTop: document.querySelector("aside")?.getBoundingClientRect().top,
    }));
    expect(scrolled.scrollY).toBeGreaterThan(0);
    expect(scrolled.sidebarTop).toBe(0);
    await page.evaluate(() => {
      window.scrollTo(0, 0);
    });
    await shot(page, `settings-agents-${theme}`, true);
    await card.getByRole("button", { name: "Wipe…" }).click();
    await expect(page.getByRole("dialog", { name: "Wipe all agents data?" })).toBeVisible();
    await shot(page, `wipe-dialog-${theme}`);
    await page.getByRole("button", { name: "Cancel" }).click();
  });
}
