import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, privateData, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Widget improvements W2 (docs/briefs/wi-c-git.md): the Git and projects card on Overview, reading the demo's two temp
// repos (real git states), its fake gh (one normal and one draft PR; "gh missing" for the second) and the demo agents.
const SHOTS = shotsDir("wi-c");
const WIDTHS = [1440, 1100, 720] as const;
const panel = (page: Page) => page.getByRole("region", { name: "Git and projects" });
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");
const GIT_PRIVATE = [
  "Mission Control (demo)",
  "Website (demo)",
  "feature/demo-widgets",
  "redesign/landing-page",
  "Demo Secret PR Widget Polish",
  "Demo Secret PR Draft Layout",
];

test("the card on Overview shows both demo repos with their git state, PRs and agents", async ({ page }) => {
  await openApp(page, { layout: "overview" });
  await live(page);
  const card = panel(page);
  await expect(card.getByText("2 projects")).toBeVisible();
  await expect(card.getByText("Mission Control (demo)")).toBeVisible();
  await expect(card.getByText("feature/demo-widgets")).toBeVisible();
  await expect(card.getByRole("img", { name: "1 ahead, 0 behind" })).toBeVisible();
  await expect(card.getByText("1 changed")).toHaveCount(2);
  await expect(card.getByText("1 untracked")).toHaveCount(2);
  await expect(card.getByText("PRs: 2 open · 1 draft")).toBeVisible();
  await expect(card.getByRole("list", { name: "Open pull requests" })).toContainText(
    "#12 Demo Secret PR Widget Polish",
  );
  await expect(card.getByText(/^Agents: \d+ running/)).toBeVisible();
  await expect(card.getByText("no upstream")).toBeVisible();
  await expect(card.getByText("PRs: GitHub CLI not available")).toBeVisible();
  await expect(card.getByText("Agents: none seen yet")).toBeVisible();
  await card.getByRole("button", { name: "Refresh Git and projects" }).click();
  await expect(card.getByText("2 projects")).toBeVisible();
});

test("the route never carries a path, and every repo name, branch and PR title is a known private string", async ({
  request,
}) => {
  const answer = await request.get(`${DEMO_URL}/api/git`, { headers: ONE_SHOT });
  expect(answer.status()).toBe(200);
  const text = await answer.text();
  expect(text).not.toMatch(/dashboard-demo-|\\\\|[A-Z]:\//);
  const known = privateData().strings;
  for (const needle of GIT_PRIVATE) {
    expect(text).toContain(needle);
    expect(known).toContain(needle); // so the privacy scans below look for it
  }
});

for (const level of ["semi", "full"] as const) {
  test(`privacy ${level}: no repo name, branch or PR title anywhere; counts and PR numbers stay`, async ({
    page,
  }) => {
    await openApp(page, { layout: "overview" });
    await live(page);
    await expect(panel(page).getByText("Mission Control (demo)")).toBeVisible();
    await setPrivacy(page, level);
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, GIT_PRIVATE)).toEqual([]);
    await expect(panel(page).getByText("PRs: 2 open · 1 draft")).toBeVisible();
    await expect(panel(page).getByText("#12")).toBeVisible();
    await expect(panel(page).getByRole("img", { name: "1 ahead, 0 behind" })).toBeVisible();
  });
}

for (const theme of ["dark", "light"] as const) {
  test(`axe finds nothing serious or critical in the card (${theme})`, async ({ page }) => {
    await openApp(page, { theme, layout: "overview" });
    await live(page);
    await expect(panel(page).getByText("2 projects")).toBeVisible();
    const results = await new AxeBuilder({ page }).include('[data-widget="git"]').analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  });
}

test.describe("screenshots", () => {
  for (const theme of ["dark", "light"] as const) {
    for (const width of WIDTHS) {
      test(`overview ${theme} ${String(width)}`, async ({ page }) => {
        await openApp(page, { theme, layout: "overview", viewport: { width, height: 1000 } });
        await live(page);
        await expect(panel(page).getByText("2 projects")).toBeVisible();
        await expect(page.getByText("Widget not available")).toHaveCount(0);
        await page.screenshot({
          path: path.join(SHOTS, `overview-${theme}-${String(width)}.png`),
          fullPage: true,
        });
        await panel(page).screenshot({
          path: path.join(SHOTS, `card-${theme}-${String(width)}.png`),
          animations: "disabled",
        });
      });
    }
  }
});
