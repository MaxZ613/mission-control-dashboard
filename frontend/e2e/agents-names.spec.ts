import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";
import { expandAll } from "./helpers/tree";

// Stage 3 A3b against the demo server: titles (the opt-in, on in the demo) over the project name, a side session under
// its project's name, the Antigravity model line, the "older idle" line, click-to-rename on the board, and Settings →
// Agents data → Projects and Titles. The demo's settings live in the stand-in collector's memory; every test that
// changes them puts them back.

const SHOTS = shotsDir("s3-a3b");
const shot = (page: Page, name: string, fullPage = false) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const board = (page: Page) => page.getByRole("tree", { name: "Live agents" });
const card = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
const TITLES = ["Refactor the demo parser", "Draw the demo star map", "Demo side quest"];
const NAMES = ["DemoProject Orion", "DemoProject Vega", "DemoProject Lyra"];

async function openAgents(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme });
  await openAgentsGrid(page);
  await expandAll(board(page)); // B6b: the grid's families start closed
}

async function rename(page: Page, from: string, to: string) {
  await board(page)
    .getByRole("button", { name: `Rename project ${from}` })
    .first()
    .click();
  const box = page.getByRole("form", { name: "Rename project" });
  const input = box.getByRole("textbox", { name: "Project name" });
  await input.fill(to);
  await box.getByRole("button", { name: "Save" }).click();
  await expect(box).toBeHidden();
}

test("titles over project names, the side session under its project, the Antigravity model line", async ({
  page,
}) => {
  await openAgents(page);
  // .last(): the run's own row (B6b: a family's tree item holds its children's items, and comes first)
  const main = board(page)
    .getByRole("treeitem")
    .filter({ hasText: TITLES[0] ?? "" })
    .last();
  await expect(main).toContainText("DemoProject Orion");
  const side = board(page)
    .getByRole("treeitem")
    .filter({ hasText: TITLES[2] ?? "" })
    .last();
  await expect(side).toContainText("DemoProject Orion"); // the worktree folded into its project
  await expect(board(page)).toContainText(TITLES[1] ?? "");
  await expect(board(page)).toContainText("orchestrator · 3.1 Pro (assumed)");
  // the attention list names its runs the same way
  const attention = page.getByRole("list", { name: "Needs attention, oldest first" });
  await expect(attention).toContainText("DemoProject Vega");
});

test("two runs idle for more than 6 h sit behind one line, collapsed", async ({ page }) => {
  await openAgents(page);
  const toggle = page.getByRole("button", { name: /2 older idle/ });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(board(page)).not.toContainText("#9f8e7d");
  await toggle.click();
  const older = page.getByRole("tree", { name: "Older idle agents" });
  await expect(older.getByRole("treeitem")).toHaveCount(2);
  await expect(older).toContainText("#9f8e7d"); // a project nobody named
  await expect(older).toContainText("DemoProject Vega");
  // the header counts leave them out
  await expect(page.getByRole("region", { name: "Agents" })).not.toContainText("10 live");
  await shot(page, "older-idle-open-dark");
});

test("click a project name to rename it everywhere; the name goes back", async ({ page }) => {
  await openAgents(page);
  await rename(page, "DemoProject Vega", "Vega Renamed");
  await expect(board(page)).toContainText("Vega Renamed");
  await expect(page.getByRole("list", { name: "Needs attention, oldest first" })).toContainText(
    "Vega Renamed",
  );
  // a name the collector would refuse never leaves the box
  await board(page).getByRole("button", { name: "Rename project Vega Renamed" }).first().click();
  const box = page.getByRole("form", { name: "Rename project" });
  await box.getByRole("textbox", { name: "Project name" }).fill("C:\\Users\\someone");
  await box.getByRole("button", { name: "Save" }).click();
  await expect(box.getByRole("alert")).toContainText("1 to 40 letters");
  await shot(page, "rename-box-refused-dark");
  await box.getByRole("textbox", { name: "Project name" }).fill("DemoProject Vega");
  await box.getByRole("button", { name: "Save" }).click();
  await expect(box).toBeHidden();
  await expect(board(page)).toContainText("DemoProject Vega");
  await expect(board(page)).not.toContainText("Vega Renamed");
});

test("no title, name or rename button at semi or full", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: /older idle/ }).click();
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expect(board(page).getByRole("img", { name: "hidden" }).first()).toBeVisible();
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, [...TITLES, ...NAMES, "#9f8e7d", "#a1b2c3"])).toEqual([]);
    await expect(page.getByRole("button", { name: /^Rename/ })).toHaveCount(0);
  }
  await setPrivacy(page, "off");
  await expect(board(page)).toContainText(TITLES[0] ?? "");
});

test("Settings → Agents data: the projects, a rename there, and the titles switch (off asks first)", async ({
  page,
}) => {
  await openApp(page);
  await openSettingsTab(page, "Agents");
  const projects = card(page).getByRole("list", { name: "Projects" });
  for (const name of [...NAMES, "#9f8e7d"]) await expect(projects).toContainText(name);
  await projects.getByRole("button", { name: "Rename #9f8e7d" }).click();
  const box = page.getByRole("form", { name: "Rename project" });
  await box.getByRole("textbox", { name: "Project name" }).fill("DemoProject Deneb");
  await box.getByRole("button", { name: "Save" }).click();
  await expect(projects).toContainText("DemoProject Deneb");
  await projects.getByRole("button", { name: "Clear the name DemoProject Deneb" }).click();
  await expect(projects).toContainText("#9f8e7d");

  const titles = card(page).getByRole("switch", { name: "Session titles" });
  await expect(titles).toBeChecked(); // on in the demo (off by default for a user)
  await titles.click();
  const ask = page.getByRole("dialog", { name: "Turn titles off?" });
  await expect(ask).toContainText("deleted");
  await ask.getByRole("button", { name: "Turn off and delete titles" }).click();
  await expect(card(page).getByRole("status")).toContainText("Titles are off");
  await expect(titles).not.toBeChecked();
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(board(page)).toContainText("DemoProject Orion");
  await expect(board(page)).not.toContainText(TITLES[0] ?? "");
  await openSettingsTab(page, "Agents");
  await card(page).getByRole("switch", { name: "Session titles" }).click();
  await expect(card(page).getByRole("status")).toContainText("Titles are on");
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await expect(board(page)).toContainText(TITLES[0] ?? "");
});

for (const theme of ["dark", "light"] as const) {
  test(`pictures (${theme})`, async ({ page }) => {
    await openAgents(page, theme);
    await page.waitForTimeout(600);
    await shot(page, `agents-names-${theme}`, true);
    await board(page).getByRole("button", { name: "Rename project DemoProject Orion" }).first().click();
    await expect(page.getByRole("form", { name: "Rename project" })).toBeVisible();
    await shot(page, `rename-box-${theme}`);
    await page.keyboard.press("Escape");
    await page.setViewportSize({ width: 1440, height: 1400 });
    await openSettingsTab(page, "Agents");
    await expect(card(page).getByRole("list", { name: "Projects" })).toBeVisible();
    await page.evaluate(() => {
      window.scrollTo(0, 0);
    });
    await shot(page, `settings-projects-${theme}`, true);
    await card(page).getByRole("switch", { name: "Session titles" }).click();
    await expect(page.getByRole("dialog", { name: "Turn titles off?" })).toBeVisible();
    await shot(page, `titles-off-dialog-${theme}`);
    await page.getByRole("button", { name: "Cancel" }).click();
  });
}
