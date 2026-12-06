import { expect, type Locator } from "@playwright/test";

/** s4-ui: a fold's heading button while closed (src/agents/Fold.tsx: `[data-fold] > h3|h4 > button`). */
const CLOSED = '[data-fold] > :is(h3, h4) > button[aria-expanded="false"]';

/**
 * s4-ui: opens every closed fold inside `scope` (nested ones too, as they appear), so a scan of the page (a privacy leak
 * check, axe) still sees everything the folds hold, as it did before they were folds.
 */
export async function openAllFolds(scope: Locator): Promise<void> {
  const closed = scope.locator(CLOSED);
  for (let i = 0; i < 40 && (await closed.count()) > 0; i++) {
    const toggle = closed.first();
    await toggle.click();
  }
  await expect(closed).toHaveCount(0);
}
