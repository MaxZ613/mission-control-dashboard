import { readFileSync } from "node:fs";
import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Widget improvements wi-k (docs/briefs/wi-k-card-followups.md):
// 1. a repo missing both files gets one paste: each card's Copy setup prompt asks for both when the other card's answer
//    says the same project is missing its file too, and for its own file only when that answer fails;
// 2. (the header wrap now lives in ui/Card: the narrow header at the real minSize is e2e/wi-j1.spec.ts's test);
// 3. a card body that scrolls with nothing focusable in it is a tab stop with the app's focus ring, and axe's
//    scrollable-region-focusable passes.
// The demo repos are both set up, so the spec answers the routes with the demo's own answer, changed (the demo server is
// not edited).
const SHOTS = shotsDir("wi-k");
const UNSET_NAME = "Website (demo)"; // tools/demo_server.py DEMO_REPOS, the second one
const COPY = "Copy setup prompt";

type Json = Record<string, unknown>;

/** The prompt for both files from section 3's four ```text blocks of the conventions doc (Playwright runs from frontend/). */
function bothPrompt(): string {
  // The doc names its path on the author's machine; the app's prompt names this checkout's (setupPrompt.ts).
  const docPath = path.resolve("..", "docs", "dashboard-conventions.md");
  const doc = readFileSync(docPath, "utf8")
    .replace(/\r\n/g, "\n")
    .replace(/[A-Z]:\\[^\n]*?\\docs\\dashboard-conventions\.md/g, () => docPath);
  const section = doc.split(/^## /m).find((part) => part.startsWith("3. ")) ?? "";
  const blocks = [...section.matchAll(/^```text\n([\s\S]*?)\n```$/gm)].map((m) => m[1] ?? "");
  if (blocks.length !== 4)
    throw new Error("section 3 of docs/dashboard-conventions.md should have four ```text blocks");
  return blocks.join("\n");
}

async function readClipboard(page: Page): Promise<string> {
  return (await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n");
}

/** Answers a GET with the demo's own answer, `edit` applied to its project list. */
function edited(edit: (projects: Json[]) => Json[]) {
  return async (route: Route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const real = await route.fetch();
    const body = (await real.json()) as { projects: Json[] };
    return route.fulfill({ response: real, json: { ...body, projects: edit(body.projects) } });
  };
}
const unsetOne = (unset: (p: Json) => Json) =>
  edited((projects) => {
    expect(projects.filter((p) => p["name"] === UNSET_NAME)).toHaveLength(1); // the demo still has that repo
    return projects.map((p) => (p["name"] === UNSET_NAME ? unset(p) : p));
  });

// the unset shapes (core/stage_progress.py: docs/ with no progress file and no briefs; core/test_health.py: no record)
const UNSET_STAGES = unsetOne((p) => ({
  ...p,
  source: "none",
  stage: null,
  sub_stage: null,
  step: null,
  state: null,
  updated: null,
  strip: null,
  truncated: false,
  error: null,
  progress_file: "missing",
}));
const UNSET_HEALTH = unsetOne((p) => ({
  ...p,
  suites: { pytest: null, vitest: null, playwright: null },
  recorded: false,
  present: false,
  bad_lines: 0,
  error: null,
}));

// (deadlines.spec A8) a route mid-fetch when its test ends must not fail the test; the scroll tests save a layout on the
// shared demo server: put "nothing saved" back after every test (as wi-j1)
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await page.request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: { version: 2, active: null, layouts: [] },
  });
});

const stages = (page: Page) => page.getByRole("region", { name: "Stage progress" });
const health = (page: Page) => page.getByRole("region", { name: "Build and test health" });

// --- item 1: one paste --------------------------------------------------------------------------------------------

test("a project missing both files: either card's button copies the prompt for both, in one paste", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.route(/\/api\/stage-progress$/, UNSET_STAGES);
  await page.route(/\/api\/test-health$/, UNSET_HEALTH);
  await openApp(page, { layout: "focus", theme: "dark", viewport: { width: 1440, height: 1000 } });
  for (const card of [stages(page), health(page)]) {
    await expect(card.getByText("Not set up")).toBeVisible();
    await expect(card.getByRole("button", { name: COPY })).toHaveCount(1);
    await page.evaluate(() => navigator.clipboard.writeText("before"));
    await card.getByRole("button", { name: COPY }).click();
    await expect(card.getByRole("status").filter({ hasText: "Copied" })).toBeVisible();
    await expect.poll(() => readClipboard(page)).toBe(bothPrompt());
  }
});

test("the safe fallback: with the test-run records failing, Stage progress copies its own file only and looks as before", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.route(/\/api\/stage-progress$/, UNSET_STAGES);
  let failed = 0;
  await page.route(/\/api\/test-health$/, (route) => {
    failed += 1;
    return route.fulfill({ status: 500, json: { detail: { error: "boom" } } });
  });
  await openApp(page, { layout: "focus", theme: "light", viewport: { width: 1440, height: 1000 } });
  await expect(stages(page).getByText("Not set up")).toBeVisible();
  await expect.poll(() => failed).toBeGreaterThan(0);
  // the other card fails on its own; Stage progress shows no error and no stale pill from it
  await expect(health(page).getByText("Not available yet")).toBeVisible();
  await expect(stages(page).getByRole("button", { name: /^Stale/ })).toHaveCount(0);
  await expect(stages(page).getByText("Not available yet")).toHaveCount(0);
  await expect(stages(page).getByText(/^\d+ projects?$/)).toBeVisible();
  await page.evaluate(() => navigator.clipboard.writeText("before"));
  await stages(page).getByRole("button", { name: COPY }).click();
  await expect.poll(() => readClipboard(page)).toContain("docs/progress.md");
  const copied = await readClipboard(page);
  expect(copied).not.toContain(".mc/");
});

test("the mirror fallback: with the stage progress failing, Build and test health copies its own file only (R-K-2)", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.route(/\/api\/test-health$/, UNSET_HEALTH);
  let failed = 0;
  await page.route(/\/api\/stage-progress$/, (route) => {
    failed += 1;
    return route.fulfill({ status: 500, json: { detail: { error: "boom" } } });
  });
  await openApp(page, { layout: "focus", theme: "light", viewport: { width: 1440, height: 1000 } });
  await expect(health(page).getByText("Not set up")).toBeVisible();
  await expect.poll(() => failed).toBeGreaterThan(0);
  await expect(stages(page).getByText("Not available yet")).toBeVisible();
  await expect(health(page).getByRole("button", { name: /^Stale/ })).toHaveCount(0);
  await expect(health(page).getByText("Not available yet")).toHaveCount(0);
  await page.evaluate(() => navigator.clipboard.writeText("before"));
  await health(page).getByRole("button", { name: COPY }).click();
  await expect.poll(() => readClipboard(page)).toContain(".mc/");
  const copied = await readClipboard(page);
  expect(copied).not.toContain("docs/progress.md");
});

// --- item 3: a scrolling body with nothing focusable --------------------------------------------------------------

const EXTRA = 8;

/** Opens Focus with Stage progress short (4 by 3) and ten set-up projects, so its body scrolls with nothing focusable. */
async function openScrolling(page: Page, theme: "light" | "dark"): Promise<Locator> {
  await page.route(
    /\/api\/stage-progress$/,
    edited((projects) => {
      const [first] = projects as [Json];
      const extra = Array.from({ length: EXTRA }, (_, i) => ({
        ...first,
        id: `${String(first["id"])}-wi-k-${String(i)}`,
        name: `Project ${String(i + 3)} (wi-k)`,
      }));
      return [...projects, ...extra]; // all set up: nothing on the card is focusable
    }),
  );
  await page.request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: {
      version: 2,
      active: "focus",
      layouts: [
        {
          id: "focus",
          name: "Focus",
          hint: "Deadlines and agents front and centre",
          builtin: "focus",
          items: [
            { id: "stages-1", widget: "stages", x: 0, y: 0, w: 4, h: 3 },
            { id: "deadlines-1", widget: "deadlines", x: 4, y: 0, w: 8, h: 6 },
          ],
        },
      ],
    },
  });
  await openApp(page, { layout: "focus", theme, viewport: { width: 1440, height: 900 }, keepSaved: true });
  await expect(stages(page).getByRole("list", { name: "Projects" }).locator(":scope > li")).toHaveCount(
    2 + EXTRA,
  );
  return stages(page).locator("[data-card-body]");
}

for (const theme of ["light", "dark"] as const) {
  test(`a scrolling Stage progress body is a named tab stop with the focus ring, and axe passes (${theme})`, async ({
    page,
  }) => {
    const body = await openScrolling(page, theme);
    const measured = await body.evaluate((el) => ({
      overflows: el.scrollHeight > el.clientHeight,
      focusable: el.querySelectorAll("a[href], button, input, select, textarea, [tabindex]").length,
    }));
    expect(measured).toEqual({ overflows: true, focusable: 0 });
    await expect(body).toHaveAttribute("tabindex", "0");
    // a group named after the title (the card itself is the "Stage progress" region: no second region of that name)
    await expect(stages(page).getByRole("group", { name: "Stage progress content" })).toHaveCount(1);
    await expect(page.getByRole("region", { name: "Stage progress" })).toHaveCount(1);

    const axe = await new AxeBuilder({ page }).include('[data-widget="stages"]').analyze();
    expect(axe.violations.map((v) => v.id)).toEqual([]);
    const rule = await new AxeBuilder({ page })
      .include('[data-widget="stages"]')
      .withRules(["scrollable-region-focusable"])
      .analyze();
    expect(rule.passes.map((p) => p.id)).toContain("scrollable-region-focusable");

    // Tab reaches it (from the top of the page), and the ring shows
    await page.locator("body").click({ position: { x: 1, y: 1 } });
    let reached = false;
    for (let i = 0; i < 80 && !reached; i++) {
      await page.keyboard.press("Tab");
      reached = await body.evaluate((el) => document.activeElement === el);
    }
    expect(reached).toBe(true);
    const ring = await body.evaluate((el) => {
      const s = getComputedStyle(el);
      return { visible: el.matches(":focus-visible"), style: s.outlineStyle, width: s.outlineWidth };
    });
    expect(ring).toEqual({ visible: true, style: "solid", width: "2px" });
    // the arrow keys scroll it
    await page.keyboard.press("PageDown");
    await expect.poll(() => body.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
    await body.evaluate((el) => {
      el.scrollTop = 0;
    });
    await stages(page).screenshot({
      path: path.join(SHOTS, `focused-scroll-body-${theme}-1440.png`),
      animations: "disabled",
    });
  });
}

test("a body that fits gets no tab stop", async ({ page }) => {
  // the built-in Focus layout with the demo as it is: Stage progress's two set-up projects fit, nothing focusable
  await openApp(page, { layout: "focus", theme: "light", viewport: { width: 1440, height: 1000 } });
  const body = stages(page).locator("[data-card-body]");
  await expect(stages(page).getByRole("list", { name: "Projects" }).locator(":scope > li")).toHaveCount(2);
  expect(
    await body.evaluate((el) => ({
      overflows: el.scrollHeight > el.clientHeight,
      focusable: el.querySelectorAll("a[href], button, input, select, textarea, [tabindex]").length,
    })),
  ).toEqual({ overflows: false, focusable: 0 });
  await expect(body).not.toHaveAttribute("tabindex");
  await expect(body).not.toHaveAttribute("role");
});

test("a scrolling body with a control in it needs no tab stop of its own", async ({ page }) => {
  await page.route(/\/api\/stage-progress$/, UNSET_STAGES);
  await page.route(/\/api\/test-health$/, UNSET_HEALTH);
  // (R-K-1) Build and test health at its 3 by 3 minimum, so its body really scrolls; the unset project has the button
  await page.request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: {
      version: 2,
      active: "focus",
      layouts: [
        {
          id: "focus",
          name: "Focus",
          hint: "Deadlines and agents front and centre",
          builtin: "focus",
          items: [
            { id: "tests-1", widget: "tests", x: 0, y: 0, w: 3, h: 3 },
            { id: "stages-1", widget: "stages", x: 3, y: 0, w: 4, h: 6 },
          ],
        },
      ],
    },
  });
  await openApp(page, {
    layout: "focus",
    theme: "light",
    viewport: { width: 1440, height: 900 },
    keepSaved: true,
  });
  const body = health(page).locator("[data-card-body]");
  await expect(health(page).getByRole("button", { name: COPY })).toHaveCount(1);
  expect(await body.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
  await expect(body).not.toHaveAttribute("tabindex");
  await expect(body).not.toHaveAttribute("role");
});
