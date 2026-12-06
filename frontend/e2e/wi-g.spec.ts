import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Widget improvements wi-g (docs/briefs/wi-g-stage-type.md): the Stage progress card with three projects whose stage
// lines are words, as the user's screenshot showed. The spec answers /api/stage-progress with the demo's own answer, its
// two projects given the long values and a third project added (the demo server is not edited). Bounding boxes then check
// that both lines are at most two lines tall, that no entry ends outside the card body unless the body scrolls to it, and
// that nothing scrolls sideways, at Focus (6 columns), at 3 and 2 columns' worth and at the review widths.
const SHOTS = shotsDir("wi-g");
const WIDTHS = [1440, 1100, 720] as const;

const LONG = [
  {
    stage: "Step 7 — README and write-up",
    sub_stage: "held-out results in",
    step: "Write the README results section with the held-out numbers, the caveats and the plots in plain words",
    state: "building",
  },
  {
    stage: "Training labels and evaluation",
    sub_stage: "Features judged by the D108 yardstick",
    step: "Judge every candidate feature against the D108 yardstick and keep only the ones that beat the baseline",
    state: "reviewing",
  },
  {
    stage: "5",
    sub_stage: "held-out results in",
    step: "Collect the held-out results from every run and compare them with the training scores per label",
    state: "built",
  },
] as const;
const THIRD_NAME = "Third Long Project (wi-g)";
const LONG_TEXTS = [
  ...LONG.flatMap((p) => [p.stage, p.sub_stage, p.step]).filter((t) => t !== "5"),
  THIRD_NAME,
];

type Json = Record<string, unknown>;

/** (review R3) A free-text state, as a planner may write: masked from semi up, cut with an ellipsis, never past the card. */
const FREE_STATE = "waiting on the planner's answer about the D108 yardstick";

const longAnswer = (thirdState: string) => async (route: Route) => {
  if (route.request().method() !== "GET") return route.fallback();
  const real = await route.fetch();
  const body = (await real.json()) as { projects: Json[] };
  expect(body.projects).toHaveLength(2); // the demo's two repos (tools/demo_server.py DEMO_REPOS)
  const [first, second] = body.projects as [Json, Json];
  const projects = [
    { ...first, ...LONG[0] },
    { ...second, ...LONG[1] },
    { ...first, ...LONG[2], state: thirdState, id: `${String(first["id"])}-wi-g`, name: THIRD_NAME },
  ];
  return route.fulfill({ response: real, json: { ...body, projects } });
};

// (deadlines.spec A8) a route mid-fetch when its test ends must not fail the test
// (review R8) a column test saves a layout on the shared demo server: put "nothing saved" back after every test
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await page.request.put(`${DEMO_URL}/api/layouts`, {
    headers: { Origin: APP_ORIGIN, ...ONE_SHOT },
    data: { version: 2, active: null, layouts: [] },
  });
});

const card = (page: Page) => page.getByRole("region", { name: "Stage progress" });

/** Focus, or a saved layout with the card `w` columns wide (Build and test health takes the rest of the row). */
async function open(
  page: Page,
  options: { theme?: "dark" | "light"; width?: number; columns?: number; thirdState?: string } = {},
): Promise<void> {
  await page.route(/\/api\/stage-progress$/, longAnswer(options.thirdState ?? LONG[2].state));
  const viewport = { width: options.width ?? 1440, height: 1000 };
  if (options.columns === undefined) {
    await openApp(page, { layout: "focus", theme: options.theme ?? "dark", viewport });
  } else {
    const w = options.columns;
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
              { id: "stages-1", widget: "stages", x: 0, y: 0, w, h: 5 },
              { id: "tests-1", widget: "tests", x: w, y: 0, w: 12 - w, h: 5 },
            ],
          },
        ],
      },
    });
    await openApp(page, { layout: "focus", theme: options.theme ?? "dark", viewport, keepSaved: true });
  }
  await expect(card(page).getByRole("listitem")).toHaveCount(3);
  await expect(card(page).getByText(LONG[0].stage, { exact: false })).toBeVisible();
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

interface Measure {
  /** The body scrolls (its content is taller than it). */
  scrolls: boolean;
  /** (R-G3) the body's computed overflow-y: setting scrollTop from code works even when the user cannot scroll. */
  overflowY: string;
  /** Each entry's bottom minus the body's inner bottom, after scrolling the body to its end (<= 0: reachable). */
  lastBottomAfterScroll: number;
  /** Each entry's bottom minus the body's bottom before scrolling (<= 0: in view without scrolling). */
  bottoms: number[];
  /** Sideways: the body's scrollWidth minus its clientWidth, and how far any entry ends past the body's right edge. */
  sideways: number;
  rightPast: number;
  /** Per entry: [stage line height / its line-height, step height / its line-height, the step's content is clamped]. */
  lines: [number, number, boolean][];
}

async function measure(stages: Locator): Promise<Measure> {
  const body = stages.locator("[data-card-body]");
  return body.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const entries = [...el.querySelectorAll("li")];
    const bottoms = entries.map((li) => li.getBoundingClientRect().bottom - box.bottom);
    // (review R2) every element inside the entries, not only the entry boxes (an li never grows; its content overflows),
    // against the body's content edge; plus any entry part whose own content is wider than it
    const inner = box.right - parseFloat(getComputedStyle(el).paddingRight);
    const parts = entries.flatMap((li) => [...li.querySelectorAll<HTMLElement>("*")]);
    const rightPast = Math.max(
      ...parts.map((part) => part.getBoundingClientRect().right - inner),
      ...entries.flatMap((li) =>
        [...li.querySelectorAll<HTMLElement>("p")].map((p) => p.scrollWidth - p.clientWidth),
      ),
    );
    const lines = entries.map((li): [number, number, boolean] => {
      // the stage line is the entry's first paragraph; the step is the first child of the second (the chip follows it)
      const ps = li.querySelectorAll("p");
      const stage = ps[0] as HTMLElement;
      const stepLine = ps[1] as HTMLElement;
      const stepEl = stepLine.firstElementChild as HTMLElement;
      const lh = (e: HTMLElement) => parseFloat(getComputedStyle(e).lineHeight);
      return [
        stage.getBoundingClientRect().height / lh(stage),
        stepEl.getBoundingClientRect().height / lh(stepEl),
        stepEl.scrollHeight > stepEl.clientHeight + 1,
      ];
    });
    const scrolls = el.scrollHeight > el.clientHeight + 1;
    el.scrollTop = el.scrollHeight;
    const after = el.getBoundingClientRect();
    const last = entries[entries.length - 1]?.getBoundingClientRect().bottom ?? 0;
    const lastBottomAfterScroll = last - (after.bottom - parseFloat(getComputedStyle(el).paddingBottom));
    el.scrollTop = 0;
    return {
      scrolls,
      overflowY: getComputedStyle(el).overflowY,
      lastBottomAfterScroll,
      bottoms,
      sideways: el.scrollWidth - el.clientWidth,
      rightPast,
      lines,
    };
  });
}

/** How far the page scrolls sideways, and what ends past the right edge (as stages.spec). */
async function pageOverflow(page: Page): Promise<{ extra: number; culprits: string[] }> {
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

async function expectFits(
  page: Page,
  {
    noScroll,
    states = ["building", "reviewing", "built"],
  }: { noScroll: boolean; states?: readonly string[] },
): Promise<Measure> {
  await settled(page);
  const m = await measure(card(page));
  test.info().annotations.push({ type: "measure", description: JSON.stringify(m) });
  for (const [stageLines, stepLines] of m.lines) {
    expect(stageLines).toBeLessThanOrEqual(2.05);
    expect(stepLines).toBeLessThanOrEqual(2.05);
  }
  if (noScroll) {
    expect(m.scrolls).toBe(false);
    for (const bottom of m.bottoms) expect(bottom).toBeLessThanOrEqual(0.5);
  }
  // every entry is in view or the body scrolls to it: after scrolling, the last entry ends inside the body
  if (m.scrolls) {
    expect(["auto", "scroll"]).toContain(m.overflowY); // the user can scroll it too, not only code
    expect(m.lastBottomAfterScroll).toBeLessThanOrEqual(0.5);
  } else for (const bottom of m.bottoms) expect(bottom).toBeLessThanOrEqual(0.5);
  expect(m.sideways).toBeLessThanOrEqual(0);
  expect(m.rightPast).toBeLessThanOrEqual(0.5);
  const overflow = await pageOverflow(page);
  expect(overflow.extra).toBeLessThanOrEqual(0);
  expect(overflow.culprits).toEqual([]);
  // the state chips are never swallowed by the step's clamp: each is shown, whole, inside the card's width
  const cardBox = await card(page).boundingBox();
  for (const state of states) {
    const chip = card(page).getByText(state, { exact: true });
    await expect(chip).toBeVisible();
    const fits = await chip.evaluate((el) => el.scrollWidth <= el.clientWidth); // no ellipsis on a known state
    expect(fits).toBe(true);
    const box = await chip.boundingBox();
    expect((box?.x ?? 0) + (box?.width ?? 0)).toBeLessThanOrEqual((cardBox?.x ?? 0) + (cardBox?.width ?? 0));
  }
  return m;
}

async function axeProblems(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).include('[data-widget="stages"]').analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

test("the stage line is a calm size: words in the UI font, numbers mono, no Stage before words", async ({
  page,
}) => {
  await open(page);
  const stages = card(page);
  const line = (text: string) => stages.locator("p").filter({ hasText: text }).first();
  await expect(line(LONG[0].stage)).toHaveText(`${LONG[0].stage} · ${LONG[0].sub_stage}`);
  await expect(line(LONG[1].stage)).toHaveText(`${LONG[1].stage} · ${LONG[1].sub_stage}`);
  await expect(stages.getByText(/Stage Step|Stage Training/)).toHaveCount(0);
  const mixed = stages.getByRole("listitem").nth(2).locator("p").first();
  await expect(mixed).toHaveText(`Stage 5 · ${LONG[2].sub_stage}`);
  const font = (el: Locator) =>
    el.evaluate((e) => {
      const s = getComputedStyle(e);
      return { family: s.fontFamily, size: s.fontSize };
    });
  const number = await font(mixed.getByText("5", { exact: true }));
  const words = await font(mixed.getByText(LONG[2].sub_stage, { exact: true }));
  expect(number.family).toContain("JetBrains Mono");
  expect(words.family).toContain("Inter");
  expect(words.family).not.toContain("JetBrains Mono");
  expect(number.size).toBe("18px"); // --fs-price, one step above the 14 px step text
  // (R-G1) the name anchors the entry: name semibold, stage line medium, the sub-stage regular
  const weight = (el: Locator) => el.evaluate((e) => Number(getComputedStyle(e).fontWeight));
  const entry = stages.getByRole("listitem").nth(2);
  expect(await weight(entry.getByRole("heading", { level: 3 }))).toBe(600);
  expect(await weight(mixed)).toBe(500);
  expect(await weight(mixed.getByText(LONG[2].sub_stage, { exact: true }))).toBe(400);
  const stepSize = await font(stages.getByText(LONG[0].step, { exact: true }));
  expect(stepSize.size).toBe("14px");
  // the full text is in the tooltip at privacy off
  await expect(line(LONG[1].stage)).toHaveAttribute("title", `${LONG[1].stage} · ${LONG[1].sub_stage}`);
  await expect(stages.locator(`[title="${LONG[1].step}"]`)).toHaveCount(1);
});

for (const width of WIDTHS) {
  test(`focus at ${String(width)} px: every entry fits or scrolls, two lines at most, nothing sideways`, async ({
    page,
  }) => {
    await open(page, { width });
    await expectFits(page, { noScroll: width === 1440 });
  });
}

for (const columns of [3, 2]) {
  test(`with the card ${String(columns)} columns wide the list scrolls inside the body to its last entry`, async ({
    page,
  }) => {
    await open(page, { columns });
    const m = await expectFits(page, { noScroll: false });
    expect(m.scrolls).toBe(true); // three stacked entries are taller than 5 rows: the body scrolls, nothing is cut
    expect(m.lines.some(([, , clamped]) => clamped)).toBe(true); // the long steps really are cut to two lines
    await settled(page);
    await page.screenshot({
      path: path.join(SHOTS, `columns-${String(columns)}-dark-1440.png`),
      fullPage: true,
      animations: "disabled",
    });
  });
}

test("a free-text state is cut inside the entry at a narrow card, at every privacy level (review R3)", async ({
  page,
}) => {
  await open(page, { columns: 3, thirdState: FREE_STATE });
  await expect(card(page).getByText(FREE_STATE, { exact: true })).toBeAttached();
  for (const level of ["off", "semi", "full"] as const) {
    if (level !== "off") {
      await setPrivacy(page, level);
      expect(await findLeaks(page, [...LONG_TEXTS, FREE_STATE])).toEqual([]);
    }
    await expectFits(page, { noScroll: false, states: ["building", "reviewing"] });
  }
});

// (review R1, R2) the masked bars have their own widths (up to 40ch): the fit is checked at semi and full on the wide card,
// at 720 px and on a 3-column card, not only where privacy off fits
for (const where of [{ width: 1440 }, { width: 720 }, { columns: 3 }] as const) {
  const label = "columns" in where ? `${String(where.columns)} columns` : `${String(where.width)} px`;
  test(`from semi up (${label}) the long words are masked everywhere, tooltips included; the layout still fits`, async ({
    page,
  }) => {
    await open(page, where);
    await expect(card(page).getByText(LONG[1].step, { exact: true })).toBeAttached();
    for (const level of ["semi", "full"] as const) {
      await setPrivacy(page, level);
      await expectNoPrivateText(page, level);
      expect(await findLeaks(page, LONG_TEXTS)).toEqual([]);
      await expect(card(page).getByText("5", { exact: true })).toBeAttached();
      await expectFits(page, { noScroll: "width" in where && where.width === 1440 });
    }
    await settled(page);
    const name =
      "columns" in where
        ? `columns-3-full-privacy-dark-1440`
        : `focus-full-privacy-dark-${String(where.width)}`;
    await page.screenshot({ path: path.join(SHOTS, `${name}.png`), fullPage: true, animations: "disabled" });
  });
}

for (const theme of ["dark", "light"] as const) {
  for (const width of WIDTHS) {
    test(`focus with three long projects (${theme}, ${String(width)} px)`, async ({ page }) => {
      await open(page, { theme, width });
      if (width === 1440) expect(await axeProblems(page)).toEqual([]);
      await settled(page);
      await page.screenshot({
        path: path.join(SHOTS, `focus-${theme}-${String(width)}.png`),
        fullPage: true,
        animations: "disabled",
      });
    });
  }
}
