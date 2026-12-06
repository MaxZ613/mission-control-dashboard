import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Widget improvements W3 (docs/briefs/wi-d-test-health.md): the Build and test health card on the demo server's two
// fixture records (Mission Control: all green with a flaky pytest test; Website: a failing Playwright run and a cut-short
// pytest run), axe in both themes, the privacy scan, and shots at the three review widths. The card is not in a preset
// yet (the planner places it at merge), so the spec saves a one-card layout and puts the document back after.
const SHOTS = shotsDir("wi-d");
const WIDTHS = [1440, 1100, 720] as const;

interface Doc {
  version: 2;
  active: string | null;
  layouts: { id: string; name: string; hint: string; items: unknown[] }[];
}
const EMPTY: Doc = { version: 2, active: null, layouts: [] };
const WITH_CARD: Doc = {
  version: 2,
  active: "health",
  layouts: [
    {
      id: "health",
      name: "Test health",
      hint: "Yours",
      items: [{ id: "tests-1", widget: "tests", x: 0, y: 0, w: 6, h: 5 }],
    },
  ],
};

async function restore(request: APIRequestContext, document: Doc): Promise<void> {
  const response = await request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: document,
  });
  expect(response.ok()).toBe(true);
}

test.beforeEach(async ({ request }) => {
  await restore(request, WITH_CARD);
});
test.afterEach(async ({ request }) => {
  await restore(request, EMPTY);
});

const card = (page: Page) => page.getByRole("region", { name: "Build and test health" });

async function openCard(page: Page, theme: "dark" | "light", width: number): Promise<void> {
  await openApp(page, { theme, keepSaved: true, viewport: { width, height: 1000 } });
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Test health");
  await expect(card(page).getByText("2 projects")).toBeVisible();
}

for (const theme of ["dark", "light"] as const) {
  for (const width of WIDTHS) {
    test(`the card on the demo records (${theme}, ${String(width)} px)`, async ({ page }) => {
      await openCard(page, theme, width);
      const region = card(page);
      await expect(region.getByRole("img", { name: "passed" })).toHaveCount(4);
      await expect(region.getByRole("img", { name: "failed" })).toHaveCount(1);
      await expect(region.getByRole("img", { name: "cut short" })).toHaveCount(1);
      await expect(region.getByText("30 passed · 2 failed")).toBeVisible();
      await expect(region.getByText("cut short: 1 this week")).toBeVisible();
      await expect(region.getByText(/^\d+ min ago$/).first()).toBeVisible();
      await page.screenshot({ path: path.join(SHOTS, `card-${theme}-${String(width)}.png`) });
      if (width === 1440) {
        const results = await new AxeBuilder({ page }).analyze();
        const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      }
    });
  }
}

for (const theme of ["dark", "light"] as const) {
  test(`the flaky popover opens by keyboard, is solid and lists the test id; axe with it open (${theme})`, async ({
    page,
  }) => {
    await openCard(page, theme, 1440);
    const chip = card(page).getByRole("button", { name: "flaky: 1" });
    await chip.focus();
    await page.keyboard.press("Enter");
    const list = page.getByRole("region", { name: "Flaky pytest tests" });
    await expect(list.getByText("tests/test_stream.py::test_reconnect_after_drop")).toBeVisible();
    // the fill under the card tint is the page colour, fully opaque: the card's text never shows through (R-D1)
    const fill = await list.evaluate((element) => getComputedStyle(element).backgroundColor);
    expect(fill).toMatch(/^rgb\(\d+, \d+, \d+\)$/);
    await page.screenshot({ path: path.join(SHOTS, `flaky-popover-${theme}-1440.png`) });
    const results = await new AxeBuilder({ page }).analyze();
    expect(results.violations.filter((v) => v.impact === "serious" || v.impact === "critical")).toEqual([]);
    await page.keyboard.press("Escape");
    await expect(list).toHaveCount(0);
    await expect(chip).toBeFocused();
  });
}

test("project names are masked from semi up; test ids and counts stay", async ({ page }) => {
  await openCard(page, "dark", 1440);
  await expect(card(page).getByText("Mission Control (demo)")).toBeVisible();
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expectNoPrivateText(page, level);
    await expect(card(page).getByRole("button", { name: "flaky: 1" })).toBeVisible();
    await expect(card(page).getByText("30 passed · 2 failed")).toBeVisible();
  }
  await page.screenshot({ path: path.join(SHOTS, "card-full-privacy-dark-1440.png") });
});

test("the route answers ids, names and suites, never a path or a commit", async ({ request }) => {
  const answer = await request.get(`${DEMO_URL}/api/test-health`, { headers: ONE_SHOT });
  expect(answer.ok()).toBe(true);
  const body = (await answer.json()) as { projects: { name: string; bad_lines: number }[] };
  expect(body.projects.map((p) => p.name)).toEqual(["Mission Control (demo)", "Website (demo)"]);
  expect(body.projects.every((p) => p.bad_lines === 0)).toBe(true);
  const text = await answer.text();
  expect(text).not.toMatch(/dashboard-demo-|\\\\|[A-Z]:\/|d3a0c0ffeed3a0c0ffee|c0ffeed3a0c0ffeed3a0/);
});
