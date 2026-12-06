import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Widget improvements wi-j1 (docs/briefs/wi-j1-stage-signals.md): on the Stage progress and Build and test health cards,
// each broken case says what is wrong in plain words, and only a true "not set up" keeps "Not set up" and the Copy setup
// prompt button. The demo repos are both set up, so the spec answers both routes with the demo's own answer plus one
// project per case (the demo server is not edited). Then the narrow Stage progress header: at the card's minimum width
// the "N projects" label wraps under the title instead of running past the card's edge.
const SHOTS = shotsDir("wi-j1");
const COPY = "Copy setup prompt";

type Json = Record<string, unknown>;

const NONE = {
  source: "none",
  stage: null,
  sub_stage: null,
  step: null,
  state: null,
  updated: null,
  strip: null,
};
/** Each Stage progress case: its project name (names data, masked from semi up), its fields, and the card's words. */
const STAGE_CASES = [
  {
    name: "Folder Missing (wi-j1)",
    over: { ...NONE, error: "no project", progress_file: null },
    words: ["Project folder not found."],
  },
  {
    name: "Docs Link (wi-j1)",
    over: { ...NONE, error: "docs refused", progress_file: null },
    words: ["docs is not a plain folder."],
  },
  {
    name: "Docs Unreadable (wi-j1)",
    over: { ...NONE, error: "unreadable", progress_file: null },
    words: ["This project's docs could not be read."],
  },
  {
    name: "No Block (wi-j1)",
    over: { ...NONE, error: "no block", progress_file: "no block" },
    words: ["progress.md has no progress block.", "Add a progress block to it."],
  },
  {
    name: "Progress Link (wi-j1)",
    over: { ...NONE, error: "progress refused", progress_file: "refused" },
    words: ["progress.md is not a plain file."],
  },
  {
    name: "Not Set Up (wi-j1)",
    over: { ...NONE, error: "no docs", progress_file: "missing" },
    words: ["Not set up", "No progress file or briefs found."],
  },
] as const;
const BRIEFS_NAME = "Website (demo)"; // tools/demo_server.py DEMO_REPOS: the second repo, read from its briefs
const BRIEFS_NOTE = "progress.md has no progress block: add one.";

const NO_SUITES = { suites: { pytest: null, vitest: null, playwright: null }, recorded: false, bad_lines: 0 };
const HEALTH_CASES = [
  {
    name: "Folder Missing (wi-j1)",
    over: { ...NO_SUITES, present: false, error: "no project" },
    words: ["Project folder not found."],
  },
  {
    name: "Recorder Only (wi-j1)",
    over: { ...NO_SUITES, present: true, error: null },
    words: ["Recorder set up, no runs yet."],
  },
  {
    name: "Not Set Up (wi-j1)",
    over: { ...NO_SUITES, present: false, error: null },
    words: [
      "Not set up",
      "No test runs recorded yet",
      "Runs are recorded in .mc/test-runs.jsonl at the repo's root.",
    ],
  },
] as const;
const ADDED_NAMES = [...new Set([...STAGE_CASES, ...HEALTH_CASES].map((c) => c.name))];

/** The demo's own answer with one project added per case (copies of its first project) and `edit` applied to it. */
function withCases(
  cases: readonly { name: string; over: Json }[],
  edit: (projects: Json[]) => Json[] = (p) => p,
) {
  return async (route: Route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const real = await route.fetch();
    const body = (await real.json()) as { projects: Json[] };
    expect(body.projects).toHaveLength(2); // the demo's two repos
    const [first] = body.projects as [Json];
    const added = cases.map((c, i) => ({
      ...first,
      ...c.over,
      id: `${String(first["id"])}-wi-j1-${String(i)}`,
      name: c.name,
    }));
    return route.fulfill({ response: real, json: { ...body, projects: [...edit(body.projects), ...added] } });
  };
}

async function routeCases(page: Page): Promise<void> {
  // the briefs repo's progress.md has no block: the brief still shows, with the file's problem below it
  await page.route(
    /\/api\/stage-progress$/,
    withCases(STAGE_CASES, (projects) =>
      projects.map((p) => (p["name"] === BRIEFS_NAME ? { ...p, progress_file: "no block" } : p)),
    ),
  );
  await page.route(/\/api\/test-health$/, withCases(HEALTH_CASES));
}

// (deadlines.spec A8) a route mid-fetch when its test ends must not fail the test; a narrow-header test saves a layout
// on the shared demo server: put "nothing saved" back after every test (as wi-g)
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await page.request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: { version: 2, active: null, layouts: [] },
  });
});

const stages = (page: Page) => page.getByRole("region", { name: "Stage progress" });
const health = (page: Page) => page.getByRole("region", { name: "Build and test health" });
const entries = (card: Locator) => card.getByRole("list", { name: "Projects" }).locator(":scope > li");

async function openWithCases(page: Page, theme: "dark" | "light"): Promise<void> {
  await routeCases(page);
  await openApp(page, { layout: "focus", theme, viewport: { width: 1440, height: 1000 } });
  await expect(entries(stages(page))).toHaveCount(2 + STAGE_CASES.length);
  await expect(entries(health(page))).toHaveCount(2 + HEALTH_CASES.length);
}

/** Each paragraph's text in one entry (the name is a heading or a div, so it is left out). */
const lines = (entry: Locator) => entry.locator("p").allInnerTexts();

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page })
    .include('[data-widget="stages"]')
    .include('[data-widget="tests"]')
    .analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

test("each Stage progress case says its own words, and only the unset one has the button", async ({
  page,
}) => {
  await openWithCases(page, "light");
  const rows = entries(stages(page));
  for (const [i, c] of STAGE_CASES.entries()) {
    const row = rows.nth(2 + i);
    await expect(row.getByRole("heading", { name: c.name })).toBeVisible();
    expect(await lines(row)).toEqual([...c.words]);
    await expect(row.getByRole("button", { name: COPY })).toHaveCount(c.over.error === "no docs" ? 1 : 0);
    await row.screenshot({
      path: path.join(SHOTS, `stages-${c.over.error.replace(/ /g, "-")}-light-1440.png`),
      animations: "disabled",
    });
  }
  await expect(stages(page).getByRole("button", { name: COPY })).toHaveCount(1);
  const briefs = rows.filter({ has: page.getByRole("heading", { name: BRIEFS_NAME }) });
  await expect(briefs.getByText("from the briefs")).toBeVisible();
  await expect(briefs.getByText(BRIEFS_NOTE)).toBeVisible();
  await expect(briefs.getByRole("button", { name: COPY })).toHaveCount(0);
  await briefs.screenshot({
    path: path.join(SHOTS, "stages-briefs-no-block-light-1440.png"),
    animations: "disabled",
  });
});

test("each Build and test health case says its own words, and only the unset one has the button", async ({
  page,
}) => {
  await openWithCases(page, "light");
  const rows = entries(health(page));
  for (const [i, c] of HEALTH_CASES.entries()) {
    const row = rows.nth(2 + i);
    expect(await lines(row)).toEqual([...c.words]);
    const unset = c.over.error === null && !c.over.present;
    await expect(row.getByRole("button", { name: COPY })).toHaveCount(unset ? 1 : 0);
    const label = c.over.error ?? (c.over.present ? "recorder-only" : "not-set-up");
    await row.screenshot({
      path: path.join(SHOTS, `tests-${label.replace(/ /g, "-")}-light-1440.png`),
      animations: "disabled",
    });
  }
  await expect(health(page).getByRole("button", { name: COPY })).toHaveCount(1);
});

test("each card's button copies the prompt for its own file only", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await openWithCases(page, "light");
  const read = async () => (await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n");
  for (const [card, has, hasNot] of [
    [stages(page), "docs/progress.md", ".mc/"],
    [health(page), ".mc/", "docs/progress.md"],
  ] as const) {
    await page.evaluate(() => navigator.clipboard.writeText("before"));
    await card.getByRole("button", { name: COPY }).click();
    await expect.poll(read).toContain(has);
    const copied = await read();
    expect(copied).not.toContain(hasNot);
    expect(copied).toMatch(/^Set this repo up for my Mission Control dashboard/);
    expect(copied).toMatch(/Tell me what\nyou added and the branch\.$/);
  }
});

test("at semi and full the cases' words stay and nothing private shows", async ({ page }) => {
  await openWithCases(page, "dark");
  await expect(stages(page).getByRole("heading", { name: STAGE_CASES[0].name })).toBeVisible();
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, ADDED_NAMES)).toEqual([]);
    for (const c of STAGE_CASES)
      for (const word of c.words) await expect(stages(page).getByText(word, { exact: true })).toBeVisible();
    for (const c of HEALTH_CASES)
      await expect(health(page).getByText(c.words[0], { exact: true })).toBeVisible();
    await expect(stages(page).getByText(BRIEFS_NOTE)).toBeVisible();
  }
});

for (const theme of ["light", "dark"] as const) {
  test(`axe finds nothing serious with every case showing (${theme})`, async ({ page }) => {
    await openWithCases(page, theme);
    expect(await axeProblems(page)).toEqual([]);
    if (theme === "light")
      await page.screenshot({
        path: path.join(SHOTS, "focus-cases-light-1440.png"),
        fullPage: true,
        animations: "disabled",
      });
  });
}

// --- the narrow header (item 3) -------------------------------------------------------------------------------------

/** The header row of each card: whether the label is inside it, and whether it sits on the title's line. */
async function headers(page: Page) {
  return page.locator("[data-widget]").evaluateAll((cards) =>
    cards.map((card) => {
      const title = card.querySelector("h2") as HTMLElement;
      const header = title.parentElement as HTMLElement;
      const label = title.nextElementSibling as HTMLElement | null;
      const text = label?.querySelector<HTMLElement>("[class*='meta-text']") ?? null;
      const h = header.getBoundingClientRect();
      const t = title.getBoundingClientRect();
      const l = label?.getBoundingClientRect();
      return {
        title: title.textContent,
        hasText: text !== null,
        text: text?.textContent ?? "",
        // the label text's box inside the header's box, and the text not cut (a settings or refresh icon beside it has a
        // -6 px margin by design, Panel.module.css .small-icon, so only the label itself is measured)
        inside:
          text === null ||
          (text.getBoundingClientRect().left >= h.left - 0.5 &&
            text.getBoundingClientRect().right <= h.right + 0.5),
        uncut: text === null || text.scrollWidth <= text.clientWidth,
        wrapped: l !== undefined && l.top >= t.bottom - 1,
        // what the label needs beside the title: the title, the gap and the label at its full width
        needs: l === undefined ? 0 : t.width + 12 + (label?.scrollWidth ?? 0),
        width: h.width,
      };
    }),
  );
}

async function openNarrow(page: Page, theme: "light" | "dark", width: number): Promise<void> {
  // the registry's minSize for stages is 3 by 3 (widgets/stages/index.ts): the card at that size, three projects
  await page.route(/\/api\/stage-progress$/, withCases([{ name: "Third Project (wi-j1)", over: {} }]));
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
            // wi-k: the real minSize (3 by 3): the body scrolls, and a scrolling body is now a tab stop (ui/Card), so axe's
            // scrollable-region-focusable passes without the taller layout wi-j1 used
            { id: "stages-1", widget: "stages", x: 0, y: 0, w: 3, h: 3 },
            { id: "tests-1", widget: "tests", x: 3, y: 0, w: 3, h: 3 },
            { id: "deadlines-1", widget: "deadlines", x: 6, y: 0, w: 6, h: 8 },
          ],
        },
      ],
    },
  });
  await openApp(page, { layout: "focus", theme, viewport: { width, height: 900 }, keepSaved: true });
  await expect(entries(stages(page))).toHaveCount(3);
}

for (const theme of ["light", "dark"] as const) {
  // 1101 px is the narrowest window with the layout's 12 columns (LayoutGrid useColumnMode), so the narrowest card
  test(`the narrow Stage progress header keeps "3 projects" whole, under the title (${theme})`, async ({
    page,
  }) => {
    await openNarrow(page, theme, 1101);
    const label = stages(page).getByText("3 projects", { exact: true });
    await expect(label).toBeVisible();
    const all = await headers(page);
    const own = all.find((h) => h.title === "Stage progress");
    expect(own).toMatchObject({ text: "3 projects", inside: true, uncut: true, wrapped: true });
    // the label's own box: scrollWidth <= clientWidth (nothing cut), and its box inside the header's
    expect(await label.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
    const header = stages(page).locator("h2").locator("..");
    const [hb, lb] = [await header.boundingBox(), await label.boundingBox()];
    expect(hb !== null && lb !== null && lb.x >= hb.x && lb.x + lb.width <= hb.x + hb.width + 0.5).toBe(true);
    await stages(page).screenshot({
      path: path.join(SHOTS, `narrow-header-${theme}.png`),
      animations: "disabled",
    });
    // (wi-k) at 3 by 3 the body scrolls with nothing focusable (three set-up projects): it is the tab stop axe needs
    const body = stages(page).locator("[data-card-body]");
    expect(await body.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
    await expect(body).toHaveAttribute("tabindex", "0");
    expect(await axeProblems(page)).toEqual([]);
  });
}

test("at its usual width the Stage progress header is one line, as before", async ({ page }) => {
  await routeCases(page);
  await openApp(page, { layout: "focus", theme: "light", viewport: { width: 1440, height: 1000 } });
  const own = (await headers(page)).find((h) => h.title === "Stage progress");
  expect(own).toMatchObject({ inside: true, uncut: true, wrapped: false });
});

// No other card's header changes at its usual sizes: on every built-in layout, at the review widths and the narrowest
// 12-column width, a label moves under its title only when it could not fit beside it, and every label stays inside.
for (const layout of ["overview", "focus", "markets"] as const) {
  test(`every header on ${layout} fits, and wraps only when it must`, async ({ page }) => {
    for (const width of [1440, 1101, 1100, 720]) {
      await openApp(page, { layout, theme: "light", viewport: { width, height: 900 } });
      await expect(page.locator("[data-widget] h2").first()).toBeVisible();
      await expect.poll(async () => (await headers(page)).filter((h) => h.hasText).length).toBeGreaterThan(0);
      for (const h of await headers(page)) {
        const where = `${layout} ${String(width)} px, ${h.title}`;
        expect(h.inside, where).toBe(true);
        expect(h.uncut, where).toBe(true);
        if (h.wrapped) expect(h.needs, where).toBeGreaterThan(h.width + 8); // (8 px: the title's slack, Panel.module.css)
      }
    }
  });
}
