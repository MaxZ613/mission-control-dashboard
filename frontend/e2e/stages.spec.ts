import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Widget improvements W4 (docs/briefs/wi-e-stage-progress.md): the Stage progress card on Focus against the demo's two
// temp repos (one with a docs/progress.md, one with only briefs), in both themes at the three review widths; axe; the
// project and step names masked from semi up while the stage numbers and the state stay; no path in the answer.
const SHOTS = shotsDir("wi-e");
const WIDTHS = [1440, 1100, 720] as const;
const NAMES = ["Mission Control (demo)", "Website (demo)"]; // tools/demo_server.py DEMO_REPOS
const STEPS = ["Demo Secret Step Kilo", "demo-b-secret-redesign"]; // tools/demo_server.py DEMO_STEP_NAMES

const card = (page: Page) => page.getByRole("region", { name: "Stage progress" });

/** Waits until no card moves between two looks 150 ms apart (the grid's layout animation has ended). */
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

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).include('[data-widget="stages"]').analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

for (const theme of ["dark", "light"] as const) {
  for (const width of WIDTHS) {
    test(`focus (${theme}, ${String(width)} px): the stage progress card shows both demo projects`, async ({
      page,
    }) => {
      await openApp(page, { layout: "focus", theme, viewport: { width, height: 1000 } });
      await expect(page.locator("[data-widget]")).toHaveCount(4); // wi-d: Build and test health shares the row
      const stages = card(page);
      await expect(stages.getByRole("listitem")).toHaveCount(2);
      await expect(stages.getByText("Stage 5 · 5.2")).toBeVisible();
      await expect(stages.getByText("building", { exact: true })).toBeVisible();
      await expect(stages.getByText("built", { exact: true })).toBeVisible();
      await expect(
        stages.getByRole("img", { name: "brief written, report not yet, review not yet" }),
      ).toBeVisible();
      await expect(
        stages.getByRole("img", { name: "brief written, report written, review not yet" }),
      ).toBeVisible();
      for (const text of [...NAMES, ...STEPS])
        await expect(stages.getByText(text, { exact: true })).toBeVisible();
      await expect(stages.getByText("2 projects")).toBeVisible();
      expect(await axeProblems(page)).toEqual([]);
      await settled(page);
      await page.screenshot({
        path: path.join(SHOTS, `focus-${theme}-${String(width)}.png`),
        fullPage: true,
        animations: "disabled", // the layout settles first (review R-E3)
      });
    });
  }
}

test("from semi up the project and step names are masked; the stage, state and strip stay", async ({
  page,
}) => {
  await openApp(page, { layout: "focus" });
  const stages = card(page);
  await expect(stages.getByText(STEPS[0] ?? "")).toBeVisible();
  for (const level of ["semi", "full"] as const) {
    await setPrivacy(page, level);
    await expect(stages.getByRole("img", { name: "hidden" })).toHaveCount(4);
    expect(await findLeaks(page, [...NAMES, ...STEPS])).toEqual([]);
    await expect(stages.getByText("Stage 5 · 5.2")).toBeVisible();
    await expect(stages.getByText("building", { exact: true })).toBeVisible();
    await expect(stages.getByRole("img", { name: /^brief written/ })).toHaveCount(2);
  }
  await settled(page);
  await page.screenshot({
    path: path.join(SHOTS, "focus-full-privacy.png"),
    fullPage: true,
    animations: "disabled",
  });
});

/** How far the page scrolls sideways, and the widest elements past the right edge (for the report). */
async function overflow(page: Page): Promise<{ extra: number; culprits: string[] }> {
  return page.evaluate(() => {
    const width = window.innerWidth;
    const visible = document.documentElement.clientWidth; // without the vertical scrollbar: nothing may end under it
    const culprits = [...document.querySelectorAll("body *")]
      .map((el) => ({ el, right: el.getBoundingClientRect().right }))
      .filter((x) => x.right > visible + 0.5)
      .slice(0, 6)
      .map(
        (x) =>
          `${x.el.tagName.toLowerCase()}${x.el.getAttribute("data-widget") ? `[${x.el.getAttribute("data-widget") ?? ""}]` : ""} right=${String(Math.round(x.right))}`,
      );
    return { extra: document.documentElement.scrollWidth - width, culprits };
  });
}

test("at 720 px Focus never scrolls sideways, with the stage progress card and without it", async ({
  page,
  request,
}) => {
  await openApp(page, { layout: "focus", viewport: { width: 720, height: 1000 } });
  await expect(card(page).getByRole("listitem")).toHaveCount(2);
  const withCard = await overflow(page);
  // the comparison: Focus edited to drop the card (a saved, edited preset), everything else the same
  await request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: new URL(page.url()).origin, ...ONE_SHOT },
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
            { id: "deadlines-1", widget: "deadlines", x: 0, y: 0, w: 4, h: 6 },
            { id: "log-1", widget: "log", x: 4, y: 0, w: 8, h: 6 },
          ],
        },
      ],
    },
  });
  await openApp(page, { layout: "focus", viewport: { width: 720, height: 1000 }, keepSaved: true });
  await expect(page.locator("[data-widget]")).toHaveCount(2);
  const without = await overflow(page);
  test.info().annotations.push({ type: "overflow", description: JSON.stringify({ withCard, without }) });
  // scrollWidth <= innerWidth (innerWidth counts the vertical scrollbar, so `extra` is about -15 here), and nothing
  // ends past the viewport's right edge
  for (const measured of [withCard, without]) {
    expect(measured.extra).toBeLessThanOrEqual(0);
    expect(measured.culprits).toEqual([]);
  }
});

test("the stage progress answer has ids, names and progress, and no path", async ({ request }) => {
  const answer = await request.get(`${DEMO_URL}/api/stage-progress`, { headers: ONE_SHOT });
  expect(answer.status()).toBe(200);
  const body = (await answer.json()) as { projects: Record<string, unknown>[]; reason: string | null };
  expect(body.reason).toBeNull();
  expect(body.projects.map((p) => [p["name"], p["source"], p["state"]])).toEqual([
    [NAMES[0], "progress", "building"],
    [NAMES[1], "briefs", "built"],
  ]);
  expect(body.projects.every((p) => !("path" in p))).toBe(true);
  expect(await answer.text()).not.toMatch(/dashboard-demo-|\\\\|[A-Z]:\//);
});
