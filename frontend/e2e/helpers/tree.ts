import { expect, type Locator } from "@playwright/test";

/** B6b: the closed families' toggles ("Show the 3 runs under it"; pointer-only, aria-hidden: found by its attributes). */
export const CLOSED_TOGGLE = 'button[data-tree-toggle][aria-label^="Show the"]';

/** Opens every closed family of a run tree, outermost first (the grid starts them closed). */
export async function expandAll(tree: Locator): Promise<void> {
  await expect(tree).toBeVisible();
  const toggles = tree.locator(CLOSED_TOGGLE);
  for (let guard = 0; guard < 50 && (await toggles.count()) > 0; guard++) await toggles.first().click();
  await expect(toggles).toHaveCount(0);
}
