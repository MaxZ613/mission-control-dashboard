import { expect, test } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { setPrivacy } from "./helpers/privacy";
import { expandAll } from "./helpers/tree";

// Stage 4 hand checks against the demo server: a subagent row is named by its agent type (the demo's Claude subagent is
// an Explore agent with no task description), never by its parent's project hash; at privacy full the type is masked.

test("a subagent row is named by its agent type, and the type is masked at full", async ({ page }) => {
  await openApp(page);
  await openAgentsGrid(page);
  const board = page.getByRole("tree", { name: "Live agents" });
  await expandAll(board); // B6b: the grid's families start closed
  const name = board.getByText("Explore", { exact: true });
  await expect(name).toHaveCount(1);
  // the row itself (the innermost tree item holding the name): the link and the parent's project on its second line
  const row = board.locator("li", { has: page.getByText("Explore", { exact: true }) }).last();
  await expect(row).toContainText("subagent · ");
  await expect(row).toContainText("claude-haiku-5-5");
  await setPrivacy(page, "full");
  await expect(board.getByText("Explore", { exact: true })).toHaveCount(0);
  await expect(board).toContainText("subagent"); // still listed, named by its masked project
});
