import { expect, type Page } from "@playwright/test";
import { openSettingsTab } from "./settings";

/**
 * B8a H1: approve the demo's launch settings with the (demo) Windows Hello key when Settings → Launch & approvals says
 * they are unapproved (the demo writes its launch repo without an approval, as a hand edit would). The demo key must be
 * enrolled first. Leaves the app on that Settings tab.
 */
export async function approveLaunchSettings(page: Page): Promise<void> {
  // (B9a: callers enrol the demo key just before, on this tab. The Security card refreshes the Launch card's answer
  // after an enrol, so the count below reads the approval as it is after the enrol, not a stale "unapproved")
  await openSettingsTab(page, "Launch & approvals");
  const card = page.getByRole("region", { name: "Launch", exact: true });
  await expect(card.getByRole("button", { name: "Save limits" })).toBeVisible();
  const approve = card.getByRole("button", { name: "Review and approve" });
  if ((await approve.count()) === 0) return;
  await approve.click();
  const dialog = page.getByRole("dialog", { name: "Approve this settings change?" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Approve with Windows Hello" }).click();
  await expect(dialog).toBeHidden();
  await expect(card.getByRole("button", { name: "Review and approve" })).toHaveCount(0);
}
