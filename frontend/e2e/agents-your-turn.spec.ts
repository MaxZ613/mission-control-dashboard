import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Stage 4 B4 against the demo server: "your turn" and "may be stuck". The demo store starts with three runs that need the
// user and none finished or stuck; POST /api/demo/agents/raise-b4?kind=finished|stuck|failing|held adds one late run
// (tools/demo_agents.py, demo server only) and POST /api/demo/agents/reset-b4 puts the store back and clears the seen
// marks, after every test, so the other specs see the usual data. B4 defaults (user, 2026-11-18): the badge counts what
// needs the user plus what may be stuck, never a finished turn; the stuck rule is 5 failures in a row. In a browser,
// Open in Claude goes to B5's recording stand-in (`globalThis.__mcSessions`): nothing is ever opened.

const SHOTS = shotsDir("s4-b4");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const { demoPort, vitePort } = ports();
const DEMO = `http://127.0.0.1:${String(demoPort)}`;
const DEMO_HEADERS = { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT }; // ONE_SHOT: see helpers/app.ts
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsEntry = (page: Page) => nav(page).getByRole("button", { name: /^Agents/ });
const badge = (page: Page) => nav(page).getByTestId("agents-badge");
const yourTurn = (page: Page) => page.getByRole("list", { name: "Your turn, newest first" });
const mayBeStuck = (page: Page) => page.getByRole("list", { name: "May be stuck, longest first" });
const needsYou = (page: Page) => page.getByRole("region", { name: "Needs you" });
const opened = (page: Page) => page.evaluate(() => globalThis.__mcSessions?.opened ?? []);
const DESKTOP_RX = /^local_[0-9a-f-]{36}$/;

async function raise(page: Page, kind: "finished" | "stuck" | "failing" | "held") {
  const answer = await page.request.post(`${DEMO}/api/demo/agents/raise-b4?kind=${kind}`, {
    headers: DEMO_HEADERS,
  });
  expect(answer.ok()).toBe(true);
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
});

async function agentsPage(page: Page) {
  await openApp(page);
  await expect(badge(page)).toHaveText("3");
}

test("a finished run is 'your turn' but not counted on the badge; Seen hides it, and a reload does not bring it back", async ({
  page,
}) => {
  await agentsPage(page);
  await raise(page, "finished");
  await agentsEntry(page).click();
  const rows = yourTurn(page).getByRole("listitem");
  await expect(rows).toHaveCount(1);
  await expect(rows.first()).toContainText("DemoProject Vega");
  await expect(rows.first()).toContainText("Finished");
  await expect(page.getByRole("heading", { level: 3, name: "Your turn" })).toBeVisible();
  // listed, yet the badge and the card header still count only the three that need the user
  await expect(badge(page)).toHaveText("3");
  await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 3 need attention");
  await expect(needsYou(page).getByText("3 need you", { exact: true })).toBeVisible();
  await shot(page, "your-turn");
  await rows.first().getByRole("button", { name: "Seen" }).click();
  await expect(yourTurn(page)).toHaveCount(0);
  await expect(badge(page)).toHaveText("3");
  await page.reload();
  await expect(badge(page)).toHaveText("3");
  // B5: Agents is its own page now (not a saved grid layout), so a reload starts on the last layout: open it again
  await agentsEntry(page).click();
  await expect(
    page.getByRole("list", { name: "Needs attention, oldest first" }).getByRole("listitem"),
  ).toHaveCount(3);
  await expect(yourTurn(page)).toHaveCount(0); // seen lives in the collector's settings file, not in the page
});

test("Open in Claude on a 'your turn' row opens it and marks it seen: gone at once, and still gone after a reload", async ({
  page,
}) => {
  await agentsPage(page);
  await raise(page, "finished");
  await agentsEntry(page).click();
  const rows = yourTurn(page).getByRole("listitem");
  await expect(rows).toHaveCount(1);
  await rows.first().getByRole("button", { name: "Open in Claude" }).click();
  await expect.poll(() => opened(page)).toHaveLength(1);
  expect((await opened(page))[0]).toMatch(DESKTOP_RX);
  await expect(yourTurn(page)).toHaveCount(0); // no second click on Seen
  await page.reload();
  await expect(badge(page)).toHaveText("3");
  await agentsEntry(page).click();
  await expect(
    page.getByRole("list", { name: "Needs attention, oldest first" }).getByRole("listitem"),
  ).toHaveCount(3);
  await expect(yourTurn(page)).toHaveCount(0); // the mark reached the collector, as Seen's does
});

test("a quiet run and a failing run are 'may be stuck', longest first, with fixed words", async ({
  page,
}) => {
  await agentsPage(page);
  await raise(page, "stuck");
  await raise(page, "failing");
  await expect(badge(page)).toHaveText("5");
  await agentsEntry(page).click();
  const rows = mayBeStuck(page).getByRole("listitem");
  await expect(rows).toHaveCount(2);
  await expect(rows.nth(0)).toContainText("No activity for 15 min");
  await expect(rows.nth(1)).toContainText("Bash failed 5 times in a row");
  await expect(rows.nth(0)).toContainText("May be stuck");
  await expect(needsYou(page).getByText("5 need you", { exact: true })).toBeVisible();
  await rows.nth(1).getByRole("button", { name: "Open in Claude" }).click();
  await expect.poll(() => opened(page)).toHaveLength(1);
  expect((await opened(page))[0]).toMatch(DESKTOP_RX);
  await expect(rows).toHaveCount(2); // opening a stuck row marks nothing: it clears on its own
  await shot(page, "may-be-stuck");
  const results = await new AxeBuilder({ page }).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
});

test("all three sections at privacy semi name no project", async ({ page }) => {
  await agentsPage(page);
  await raise(page, "finished");
  await raise(page, "stuck");
  await expect(badge(page)).toHaveText("4"); // the stuck run counts, the finished one does not
  await agentsEntry(page).click();
  await expect(yourTurn(page).getByRole("listitem")).toHaveCount(1);
  await setPrivacy(page, "semi");
  await expect(mayBeStuck(page).getByRole("listitem")).toHaveCount(1);
  await expectNoPrivateText(page, "semi");
  await shot(page, "sections-semi");
});

// 5.2 BW: a turn its test run held back is listed once that run ends, and says so after "Finished", so it does not look
// like a stale alert (kind=held: the turn ended 30 s ago, its test run 5 s ago)
for (const theme of ["dark", "light"] as const) {
  test(`a held-back turn says its test run just ended, and passes axe (${theme})`, async ({ page }) => {
    await openApp(page, { theme });
    await expect(badge(page)).toHaveText("3");
    await raise(page, "held");
    await agentsEntry(page).click();
    const rows = yourTurn(page).getByRole("listitem");
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText("Finished · tests ended just now");
    await expect(badge(page)).toHaveText("3"); // a finished turn is still not counted
    await shot(page, `your-turn-held-${theme}`);
    const results = await new AxeBuilder({ page }).analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  });
}
