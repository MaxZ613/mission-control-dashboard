import { readFileSync } from "node:fs";
import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page, type Route } from "@playwright/test";
import { openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Widget improvements wi-f (docs/briefs/wi-f-setup-hint.md): a project that is not set up says "Not set up" on the
// Stage progress and the Build and test health cards, with a "Copy setup prompt" button. Both demo repos are set up, so
// the spec answers /api/stage-progress and /api/test-health with the demo's own answer, the second project changed to the
// unset shape (the demo server is not edited). The button's copy is read back from the real clipboard and compared with
// section 3 of docs/dashboard-conventions.md: (wi-j1) its opening, the part for that card's own file, and its closing.
const SHOTS = shotsDir("wi-f");
const WIDTHS = [1440, 1100, 720] as const;
const UNSET_NAME = "Website (demo)"; // tools/demo_server.py DEMO_REPOS, the second one
const COPY = "Copy setup prompt";

/** (wi-j1) The prompt for one missing file from section 3's four ```text blocks of the conventions doc (the opening,
 * stage progress, test runs, the closing; Playwright runs from frontend/), with CRLF made LF. */
function docPrompt(missing: "progress" | "record" | "both"): string {
  // The doc names its path on the author's machine; the app's prompt names this checkout's (setupPrompt.ts).
  const docPath = path.resolve("..", "docs", "dashboard-conventions.md");
  const doc = readFileSync(docPath, "utf8")
    .replace(/\r\n/g, "\n")
    .replace(/[A-Z]:\\[^\n]*?\\docs\\dashboard-conventions\.md/g, () => docPath);
  const section = doc.split(/^## /m).find((part) => part.startsWith("3. ")) ?? "";
  const blocks = [...section.matchAll(/^```text\n([\s\S]*?)\n```$/gm)].map((m) => m[1] ?? "");
  if (blocks.length !== 4)
    throw new Error("section 3 of docs/dashboard-conventions.md should have four ```text blocks");
  const [opening, progress, record, closing] = blocks as [string, string, string, string];
  const parts = missing === "both" ? [progress, record] : [missing === "progress" ? progress : record];
  return [opening, ...parts, closing].join("\n");
}

/** The clipboard as the page reads it back. Windows' clipboard stores text with CRLF line ends, so they are made LF (the
 * written text is LF: the component test checks it is exactly setupPrompt(missing)). */
async function readClipboard(page: Page): Promise<string> {
  return (await page.evaluate(() => navigator.clipboard.readText())).replace(/\r\n/g, "\n");
}

type Json = Record<string, unknown>;

/** Answers a GET with the demo's own answer, its project named `UNSET_NAME` changed by `unset`. */
function withUnset(unset: (project: Json) => Json) {
  return async (route: Route) => {
    if (route.request().method() !== "GET") return route.fallback();
    const real = await route.fetch();
    const body = (await real.json()) as { projects: Json[] };
    const projects = body.projects.map((p) => (p["name"] === UNSET_NAME ? unset(p) : p));
    expect(projects.filter((p) => p["name"] === UNSET_NAME)).toHaveLength(1); // the demo still has that repo
    return route.fulfill({ response: real, json: { ...body, projects } });
  };
}

async function routeUnset(page: Page): Promise<void> {
  // the unset stage progress shape (core/stage_progress.py: docs/ with no progress file and no briefs)
  await page.route(
    /\/api\/stage-progress$/,
    withUnset((p) => ({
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
      progress_file: "missing", // wi-j1
    })),
  );
  // the unset test health shape (core/test_health.py: no .mc/test-runs.jsonl)
  await page.route(
    /\/api\/test-health$/,
    withUnset((p) => ({
      ...p,
      suites: { pytest: null, vitest: null, playwright: null },
      recorded: false,
      present: false, // wi-j1: no record file
      bad_lines: 0,
      error: null,
    })),
  );
}

// (deadlines.spec A8) a route mid-fetch when its test ends must not fail the test
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
});

const stages = (page: Page) => page.getByRole("region", { name: "Stage progress" });
const health = (page: Page) => page.getByRole("region", { name: "Build and test health" });

async function openWithHints(page: Page, theme: "dark" | "light", width: number): Promise<void> {
  await routeUnset(page);
  await openApp(page, { layout: "focus", theme, viewport: { width, height: 1000 } });
  await expect(stages(page).getByText("Not set up")).toBeVisible();
  await expect(health(page).getByText("Not set up")).toBeVisible();
}

/** Waits until no card moves between two looks 150 ms apart (as stages.spec). */
async function settled(page: Page): Promise<void> {
  let previous = "";
  await expect
    .poll(
      async () => {
        const now = JSON.stringify(
          await page.locator("[data-widget]").evaluateAll((cards) =>
            cards.map((c) => {
              const r = c.getBoundingClientRect();
              return [r.x, r.y, r.width, r.height];
            }),
          ),
        );
        const same = now === previous;
        previous = now;
        return same;
      },
      { intervals: [150] },
    )
    .toBe(true);
}

/** How far the page scrolls sideways, and what ends past the right edge (as stages.spec). */
async function overflow(page: Page): Promise<{ extra: number; culprits: string[] }> {
  return page.evaluate(() => {
    const visible = document.documentElement.clientWidth;
    const culprits = [...document.querySelectorAll("body *")]
      .filter((el) => el.getBoundingClientRect().right > visible + 0.5)
      .slice(0, 6)
      .map(
        (el) => `${el.tagName.toLowerCase()} right=${String(Math.round(el.getBoundingClientRect().right))}`,
      );
    return { extra: document.documentElement.scrollWidth - window.innerWidth, culprits };
  });
}

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page })
    .include('[data-widget="stages"]')
    .include('[data-widget="tests"]')
    .analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

// (wi-k) the routes make the same project unset on both cards, so each card's button now asks for both files at once
test("each card's button copies exactly the conventions doc's setup prompt for both files to the clipboard", async ({
  page,
  context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await openWithHints(page, "dark", 1440);
  for (const [card, missing] of [
    [stages(page), "both"],
    [health(page), "both"],
  ] as const) {
    // only the unset project has the button; the other demo project is set up
    await expect(card.getByRole("button", { name: COPY })).toHaveCount(1);
    await page.evaluate(() => navigator.clipboard.writeText("before"));
    await card.getByRole("button", { name: COPY }).click();
    await expect(card.getByRole("status").filter({ hasText: "Copied" })).toBeVisible();
    expect(await readClipboard(page)).toBe(docPrompt(missing));
    await expect(card.getByText("Mission Control dashboard")).toHaveCount(0); // the prompt is never on screen
  }
  await expect(stages(page).getByText("No progress file or briefs found.")).toBeVisible();
  await expect(health(page).getByText("No test runs recorded yet")).toBeVisible();
  await expect(health(page).getByText(".mc/test-runs.jsonl")).toBeVisible();
  // (R-F5) "Not set up" looks the same on both cards: body size, semibold, the text colour
  const look = (card: ReturnType<typeof stages>) =>
    card.getByText("Not set up").evaluate((el) => {
      const s = getComputedStyle(el);
      return [s.fontSize, s.fontWeight, s.color];
    });
  const [onStages, onHealth] = [await look(stages(page)), await look(health(page))];
  expect(onStages).toEqual(onHealth);
  expect(onStages[0]).toBe("14px");
  expect(Number(onStages[1])).toBeGreaterThanOrEqual(600);
});

test("by keyboard: Enter on the focused button copies the prompt", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await openWithHints(page, "light", 1440);
  const button = health(page).getByRole("button", { name: COPY });
  await button.focus();
  await page.keyboard.press("Enter");
  await expect(health(page).getByRole("status").filter({ hasText: "Copied" })).toBeVisible();
  expect(await readClipboard(page)).toBe(docPrompt("both")); // (wi-k) unset on both cards
});

test("from semi up the hints and the buttons stay, and nothing private shows", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await openWithHints(page, "dark", 1440);
  await expect(stages(page).getByText(UNSET_NAME)).toBeVisible();
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expectNoPrivateText(page, level);
    expect(await findLeaks(page, [UNSET_NAME])).toEqual([]);
    for (const card of [stages(page), health(page)]) {
      await expect(card.getByText("Not set up")).toBeVisible();
      await expect(card.getByRole("button", { name: COPY })).toBeVisible();
    }
    // (review R4) reset first, so the read-back proves this level's click copied (the last note may still show)
    await page.evaluate(() => navigator.clipboard.writeText("before"));
    await health(page).getByRole("button", { name: COPY }).click();
    await expect.poll(() => readClipboard(page)).toBe(docPrompt("both")); // (wi-k) unset on both cards
    await expect(health(page).getByRole("status").filter({ hasText: "Copied" })).toBeVisible();
  }
  await settled(page);
  await page.screenshot({
    path: path.join(SHOTS, "focus-full-privacy-dark-1440.png"),
    fullPage: true,
    animations: "disabled",
  });
});

for (const theme of ["dark", "light"] as const) {
  for (const width of WIDTHS) {
    test(`focus with both hints (${theme}, ${String(width)} px)`, async ({ page }) => {
      await openWithHints(page, theme, width);
      if (width === 1440) expect(await axeProblems(page)).toEqual([]);
      if (width === 720) {
        const measured = await overflow(page);
        test.info().annotations.push({ type: "overflow", description: JSON.stringify(measured) });
        expect(measured.extra).toBeLessThanOrEqual(0);
        expect(measured.culprits).toEqual([]);
      }
      await settled(page);
      await page.screenshot({
        path: path.join(SHOTS, `focus-${theme}-${String(width)}.png`),
        fullPage: true,
        animations: "disabled",
      });
    });
  }
}
