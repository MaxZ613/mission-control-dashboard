import { createHash, createHmac } from "node:crypto";
import path from "node:path";
import { expect, test, type Page, type Route } from "@playwright/test";
import { openAgentsGrid, openApp } from "./helpers/app";
import { findLeaks, setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Stage 3 A3c against the demo server: the calm empty "Needs attention" card, and Settings → Agents data → Projects with a
// folder-name suggestion (Use / dismiss), the "older" fold (14 days) and the "hidden" fold (Hide / Unhide). The demo's
// settings live in the stand-in collector's memory: every test that changes them puts them back.

const SHOTS = shotsDir("s3-a3c");
const shot = (page: Page, name: string, fullPage = false) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled", fullPage });
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const card = (page: Page) =>
  page.locator("section", { has: page.getByRole("heading", { name: "Agents data" }) });
const recent = (page: Page) => card(page).getByRole("list", { name: "Projects", exact: true });

/** The demo signer's public key (frontend/src/api/agentsSigner.ts DEMO_KEY_HEX; never a real secret). */
const DEMO_KEY = Buffer.from(
  "2ee9135b562ba25607ed6c1a" + "ac4af2a38cbf49c42648" + "d2e1ac705d69995d4fae",
  "hex",
);

/** Answers a route with the upstream body plus `patch`, signed with the demo key the way the demo server signs. */
async function emptied(route: Route, patch: Record<string, unknown>) {
  const upstream = await route.fetch();
  const body = { ...((await upstream.json()) as Record<string, unknown>), ...patch };
  const text = JSON.stringify(body);
  const nonce = (route.request().headers()["x-mc-auth"] ?? "").split(".")[2] ?? "";
  const digest = createHash("sha256").update(text).digest("hex");
  const proof = createHmac("sha256", DEMO_KEY)
    .update(["mc-api-resp-v1", nonce, "200", digest].join("\0"))
    .digest("hex");
  await route.fulfill({
    status: 200,
    headers: { ...upstream.headers(), "content-type": "application/json", "x-mc-auth-response": proof },
    body: text,
  });
}

const ATTENTION = (url: URL) => url.pathname === "/api/agents/attention";
// C6: waiting loop cards share the Needs attention card, so the empty card needs no loops either
const LOOPS = (url: URL) => url.pathname === "/api/agents/loops";
const emptyAttention = (route: Route) => emptied(route, { items: [], count: 0 });
const emptyLoops = (route: Route) => emptied(route, { loops: [] });

async function openProjects(page: Page, theme: "dark" | "light" = "dark") {
  await openApp(page, { theme, viewport: { width: 1440, height: 1400 } });
  await openSettingsTab(page, "Agents");
  await expect(recent(page)).toBeVisible();
}

test("the empty Needs attention card: one calm line, said once, the card keeps its size", async ({
  page,
}) => {
  await openApp(page);
  await openAgentsGrid(page);
  const region = page.getByRole("region", { name: "Needs attention" });
  await expect(region.getByRole("list", { name: "Needs attention, oldest first" })).toBeVisible();
  const before = await region.boundingBox();
  await page.route(ATTENTION, emptyAttention);
  await page.route(LOOPS, emptyLoops);
  await page.reload();
  await expect(region).toContainText("All clear: nothing needs you");
  await expect(region.getByText(/all clear/i)).toHaveCount(1);
  await expect(region).not.toContainText(/\d+ needs? you/); // the header's count (B4 defaults: "N need you")
  const after = await region.boundingBox();
  expect(after?.height).toBe(before?.height);
  expect(after?.width).toBe(before?.width);
  // centred both ways inside the card body
  const line = await region.getByText("All clear: nothing needs you").evaluate((node) => {
    const own = node.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(node);
    const text = range.getBoundingClientRect();
    return {
      mid: own.left + own.width / 2,
      textMid: text.left + text.width / 2,
      top: own.top,
      h: own.height,
    };
  });
  expect(Math.abs(line.mid - line.textMid)).toBeLessThan(2);
  expect(line.h).toBeGreaterThan(60); // the line's box fills the body, the text sits in its middle
  await shot(page, "attention-empty-dark");
  await page.unroute(ATTENTION);
  await page.unroute(LOOPS);
});

test("Use a folder-name suggestion, then clear it; dismiss lasts for the session", async ({ page }) => {
  await openProjects(page);
  const list = recent(page);
  await expect(list).toContainText("#d4e5f6");
  await expect(list).toContainText("Demo Atlas?");
  await expect(list).toContainText(/hours? ago · 2 runs · Claude, Antigravity/);
  await list.scrollIntoViewIfNeeded();
  await shot(page, "projects-suggestion-dark");
  await list.getByRole("button", { name: "Use the name Demo Atlas" }).click();
  await expect(list.getByRole("button", { name: "Rename Demo Atlas" })).toBeFocused();
  await expect(list).not.toContainText("Demo Atlas?");
  // saved through the rename path: it survives a reload (the demo collector holds it), and Clear is offered
  await page.reload();
  await openSettingsTab(page, "Agents");
  await expect(recent(page)).toContainText("Demo Atlas");
  // put it back: no label, the suggestion shows again
  await recent(page).getByRole("button", { name: "Clear the name Demo Atlas" }).click();
  await expect(recent(page)).toContainText("Demo Atlas?");
  // dismiss: gone for this app session, back after a reload (memory only)
  await recent(page).getByRole("button", { name: "Dismiss the suggestion Demo Atlas" }).click();
  await expect(recent(page)).not.toContainText("Demo Atlas?");
  await expect(recent(page).getByRole("button", { name: "Rename #d4e5f6" })).toBeFocused();
  await page.reload();
  await openSettingsTab(page, "Agents");
  await expect(recent(page)).toContainText("Demo Atlas?");
});

test("the older and hidden folds; Hide and Unhide move a row and keep focus sane", async ({ page }) => {
  await openProjects(page);
  const older = card(page).getByRole("button", { name: "Show 2 older" });
  await expect(older).toHaveAttribute("aria-expanded", "false");
  await expect(card(page)).not.toContainText("#f6a7b8");
  await older.click();
  const olderList = card(page).getByRole("list", { name: "Older projects" });
  await expect(olderList.getByRole("listitem")).toHaveCount(2);
  await expect(olderList).toContainText("demo-archive?");
  await expect(olderList).toContainText("20 days ago");
  const hiddenToggle = card(page).getByRole("button", { name: "Show 2 hidden" });
  await hiddenToggle.click();
  const hiddenList = card(page).getByRole("list", { name: "Hidden projects" });
  await expect(hiddenList.getByRole("listitem")).toHaveCount(2);
  await card(page).scrollIntoViewIfNeeded();
  await shot(page, "projects-folds-open-dark");

  // Hide #9f8e7d: it leaves the recent list for the hidden fold; focus goes to a neighbour's Hide
  await recent(page).getByRole("button", { name: "Hide #9f8e7d" }).click();
  await expect(hiddenList).toContainText("#9f8e7d");
  await expect(hiddenList.getByRole("listitem")).toHaveCount(3);
  await expect(recent(page)).not.toContainText("#9f8e7d");
  await expect(page.locator(":focus")).toHaveAccessibleName(/^Hide /);
  // Unhide it: back in the recent list
  await hiddenList.getByRole("button", { name: "Unhide #9f8e7d" }).click();
  await expect(recent(page)).toContainText("#9f8e7d");
  await expect(hiddenList.getByRole("listitem")).toHaveCount(2);
  await expect(page.locator(":focus")).toHaveAccessibleName(/^Unhide /);
});

test("no suggestion, fold or hidden name at semi or full", async ({ page }) => {
  await openProjects(page);
  await card(page).getByRole("button", { name: "Show 2 older" }).click();
  for (const level of ["semi", "full"] as const) {
    // the privacy button sits on the dashboard pages' header; Settings follows the level
    await nav(page)
      .getByRole("button", { name: /^Agents/ })
      .click();
    await setPrivacy(page, level);
    await openSettingsTab(page, "Agents");
    await expect(card(page)).toBeVisible();
    expect(await findLeaks(page, ["Demo Atlas", "demo-archive", "#d4e5f6", "#0a1b2c"])).toEqual([]);
    await expect(card(page).getByRole("button", { name: /^(Use|Hide|Unhide|Show)/ })).toHaveCount(0);
  }
  await nav(page)
    .getByRole("button", { name: /^Agents/ })
    .click();
  await setPrivacy(page, "off");
  await openSettingsTab(page, "Agents");
  await expect(recent(page)).toContainText("Demo Atlas?");
});

test("pictures (light)", async ({ page }) => {
  await openProjects(page, "light");
  await card(page).getByRole("button", { name: "Show 2 older" }).click();
  await card(page).getByRole("button", { name: "Show 2 hidden" }).click();
  await card(page).scrollIntoViewIfNeeded();
  await shot(page, "projects-folds-open-light");
});
