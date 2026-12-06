import { createHash, createHmac } from "node:crypto";
import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page, type Route } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Stage 5.2 SS against the demo server: the Agents entry's amber chip and lavender "your turn" dot, the window title, and
// the layout dot (unsaved edits only in the sidebar; the Layouts manager's "the default has changed" line). The taskbar
// dot needs the real app (Tauri): in the browser it does nothing, which the unit tests check. The demo store starts with
// three runs that need the user; for "your turn only", `page.route` re-signs the real attention answer with nothing that
// needs you (the demo key, as wi-m does), after a finished run is raised.

const SHOTS = shotsDir("s5-2-ss");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });
const DEMO_HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const agentsEntry = (page: Page) => nav(page).getByRole("button", { name: /^Agents/ });

/** The demo signer's public key (frontend/src/api/agentsSigner.ts DEMO_KEY_HEX; never a real secret). */
const DEMO_KEY = Buffer.from(
  "2ee9135b562ba25607ed6c1a" + "ac4af2a38cbf49c42648" + "d2e1ac705d69995d4fae",
  "hex",
);

/** Answers with the upstream body plus `patch`, signed with the demo key the way the demo server signs. */
async function patched(route: Route, patch: Record<string, unknown>) {
  const upstream = await route.fetch();
  const text = JSON.stringify({ ...((await upstream.json()) as Record<string, unknown>), ...patch });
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

async function noSeriousAxe(page: Page) {
  const results = await new AxeBuilder({ page }).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

const OVERVIEW_WITHOUT_GIT = {
  id: "overview",
  name: "Overview",
  hint: "Everything at a glance",
  builtin: "overview",
  // the built-in before wi-c gave it the Git card (the right half of the middle row is free)
  items: [
    { id: "system-1", widget: "system", x: 0, y: 0, w: 5, h: 4 },
    { id: "weather-1", widget: "weather", x: 5, y: 0, w: 3, h: 4 },
    { id: "markets-1", widget: "markets", x: 8, y: 0, w: 4, h: 4 },
    { id: "deadlines-1", widget: "deadlines", x: 0, y: 4, w: 6, h: 6 },
    { id: "hn-1", widget: "hn", x: 0, y: 10, w: 4, h: 6 },
    { id: "log-1", widget: "log", x: 4, y: 10, w: 8, h: 6 },
    { id: "news-1", widget: "news", x: 0, y: 16, w: 12, h: 2 },
  ],
};

async function putLayouts(page: Page, layouts: unknown[]) {
  const answer = await page.request.put(`${DEMO_URL}/api/layouts`, {
    headers: DEMO_HEADERS,
    data: { version: 2, active: null, layouts },
  });
  expect(answer.ok()).toBe(true);
}

test.afterEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/agents/reset-b4`, { headers: DEMO_HEADERS });
  await request.put(`${DEMO_URL}/api/layouts`, {
    headers: DEMO_HEADERS,
    data: { version: 2, active: null, layouts: [] },
  });
});

for (const theme of ["dark", "light"] as const) {
  test(`${theme}: needs you is an amber chip with the count, and the title starts with it`, async ({
    page,
  }) => {
    await openApp(page, { theme });
    await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
    await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 3 need attention");
    await expect(page).toHaveTitle("(3) Mission Control");
    await noSeriousAxe(page);
    await shot(page, `needs-${theme}-1440`);
    await page.setViewportSize({ width: 1000, height: 800 }); // collapsed: the same chip
    await expect(nav(page).getByTestId("agents-badge")).toHaveText("3");
    await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 3 need attention");
    await noSeriousAxe(page);
    await shot(page, `needs-${theme}-1000`);
  });

  test(`${theme}: a finished turn with nothing that needs you is a lavender dot, and the title stays plain`, async ({
    page,
  }) => {
    const raised = await page.request.post(`${DEMO_URL}/api/demo/agents/raise-b4?kind=finished`, {
      headers: DEMO_HEADERS,
    });
    expect(raised.ok()).toBe(true);
    await page.route(
      (url) => url.pathname === "/api/agents/attention",
      (route) => patched(route, { count: 0, items: [], stuck: [] }),
    );
    await openApp(page, { theme });
    await expect(nav(page).getByTestId("agents-turn-dot")).toBeVisible();
    await expect(nav(page).getByTestId("agents-badge")).toHaveCount(0);
    await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 1 finished");
    await expect(page).toHaveTitle("Mission Control");
    await noSeriousAxe(page);
    await shot(page, `turn-${theme}-1440`);
    await page.setViewportSize({ width: 1000, height: 800 });
    await expect(nav(page).getByTestId("agents-turn-dot")).toBeVisible();
    await expect(agentsEntry(page)).toHaveAccessibleName("Agents, 1 finished");
    await noSeriousAxe(page);
    await shot(page, `turn-${theme}-1000`);
  });

  test(`${theme}: the Layouts manager says the default gained a card; Add new cards adds it and moves nothing`, async ({
    page,
  }) => {
    await putLayouts(page, [OVERVIEW_WITHOUT_GIT]);
    await openApp(page, { theme, keepSaved: true, viewport: { width: 1000, height: 800 } });
    await expect(page.locator("[data-widget]")).toHaveCount(7);
    // saved and edited from the default: no dot in the sidebar any more
    await expect(nav(page).locator("[data-edited], [data-unsaved]")).toHaveCount(0);
    await nav(page).getByRole("button", { name: "Manage layouts" }).click();
    const dialog = page.getByRole("dialog", { name: "Layouts" });
    await expect(dialog.getByRole("button", { name: "Overview", exact: true })).toHaveAccessibleDescription(
      "Edited from the default",
    );
    // saved before versions were recorded: "may have changed"
    const line = dialog.getByRole("group", {
      name: "The default may have changed: 1 card yours doesn't have",
    });
    await expect(line).toBeVisible();
    await noSeriousAxe(page);
    await shot(page, `manager-${theme}`);
    await line.getByRole("button", { name: "Add new cards" }).click();
    await expect(dialog.getByRole("group")).toHaveCount(0);
    const saved = (await (
      await page.request.get(`${DEMO_URL}/api/layouts`, { headers: ONE_SHOT })
    ).json()) as {
      layouts: {
        id: string;
        items: { id: string; widget: string; x: number; y: number; w: number; h: number }[];
      }[];
    };
    const overview = saved.layouts.find((layout) => layout.id === "overview");
    expect(overview?.items.find((item) => item.widget === "git")).toMatchObject({ x: 6, y: 4, w: 6, h: 6 });
    for (const item of OVERVIEW_WITHOUT_GIT.items)
      expect(overview?.items.find((i) => i.id === item.id)).toMatchObject({
        x: item.x,
        y: item.y,
        w: item.w,
        h: item.h,
      });
    await dialog.getByRole("button", { name: "Close" }).click();
    await expect(page.locator("[data-widget]")).toHaveCount(8);
    // a reload keeps it: up to date, so nothing is offered again
    await page.reload();
    await nav(page).getByRole("button", { name: "Manage layouts" }).click();
    await expect(page.getByRole("dialog", { name: "Layouts" }).getByRole("group")).toHaveCount(0);
  });
}

test("full width (no Manage button): the preset's menu opens the manager, where Keep as is ends the offer", async ({
  page,
}) => {
  await putLayouts(page, [OVERVIEW_WITHOUT_GIT]);
  await openApp(page, { keepSaved: true, viewport: { width: 1440, height: 900 } });
  await expect(page.locator("[data-widget]")).toHaveCount(7);
  await nav(page).getByRole("button", { name: "Options for Overview" }).click();
  await page.getByRole("menuitem", { name: "Manage layouts…" }).click();
  const dialog = page.getByRole("dialog", { name: "Layouts" });
  const line = dialog.getByRole("group", { name: "The default may have changed: 1 card yours doesn't have" });
  await expect(line).toBeVisible();
  await expect(line.getByRole("button", { name: "Add new cards" })).toBeVisible();
  await noSeriousAxe(page);
  await line.getByRole("button", { name: "Keep as is" }).click();
  await expect(dialog.getByRole("group")).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Overview", exact: true })).toBeFocused();
  await dialog.getByRole("button", { name: "Close" }).click();
  await expect(page.locator("[data-widget]")).toHaveCount(7); // nothing added
  await nav(page).getByRole("button", { name: "Options for Overview" }).click();
  await expect(page.getByRole("menuitem", { name: "Manage layouts…" })).toHaveCount(0);
});

test("the sidebar's layout dot shows while a layout has unsaved edits, and goes when they are discarded", async ({
  page,
}) => {
  await openApp(page);
  const unsaved = nav(page).locator("[data-unsaved]");
  await page.getByRole("button", { name: "Edit layout" }).click();
  await expect(page.getByRole("button", { name: "Done" })).toBeVisible();
  await expect(unsaved).toHaveCount(0);
  await page.getByRole("button", { name: "Remove Weather" }).click();
  await expect(unsaved).toHaveCount(1);
  await expect(nav(page).getByRole("button", { name: "Overview", exact: true })).toHaveAccessibleDescription(
    "Unsaved changes",
  );
  await noSeriousAxe(page);
  await shot(page, "unsaved-dot");
  await page.getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Discard changes" }).click();
  await expect(unsaved).toHaveCount(0);
});
