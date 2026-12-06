import path from "node:path";
import { expect, test } from "@playwright/test";
import { shotsDir } from "./helpers/shots";

test("the page reaches the demo backend through CORS and the dev origin (the shell's connection pill is green)", async ({
  page,
}) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
  // Green only when /api/health answered through CORS and every source is live.
  await expect(page.getByRole("status", { name: "Connection" })).toHaveText("All sources live");
  await expect(page.getByRole("status", { name: "Connection" })).toHaveAttribute("data-tone", "ok");
  await page.screenshot({ path: path.join(shotsDir("fe1-01"), "smoke.png") });
});
