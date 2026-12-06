import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// Widget improvements wi-h2 (docs/briefs/wi-h2-pad-overnight.md) on the demo server: the quick launch pad's tiles (the
// demo's soak, full test run and collector restart, and one job no longer offered), an empty pad, and the overnight
// report grouped by how the runs went, on a busy night (the demo's planted job runs). Both themes at 1440, 1100 and
// 720 px, with shots; no sideways scroll at 720; axe in both themes; nothing private at semi and full. Nothing is ever
// approved or started: the pad's tile only opens the job form, which is cancelled.
const SHOTS = shotsDir("wi-h2");
const WIDTHS = [1440, 1100, 720] as const;
const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };

interface Doc {
  version: 2;
  active: string | null;
  layouts: { id: string; name: string; hint: string; items: unknown[] }[];
}
const EMPTY: Doc = { version: 2, active: null, layouts: [] };
const jobs = (...ids: string[]) =>
  Object.fromEntries(Array.from({ length: 6 }, (_, i) => [`job${String(i + 1)}`, ids[i] ?? ""]));
const NIGHT: Doc = {
  version: 2,
  active: "night",
  layouts: [
    {
      id: "night",
      name: "Morning check",
      hint: "Yours",
      items: [
        {
          id: "pad-1",
          widget: "quick-launch",
          x: 0,
          y: 0,
          w: 4,
          h: 3,
          settings: jobs("soak", "full-tests", "restart-collector", "release-checks"),
        },
        { id: "night-1", widget: "overnight-report", x: 4, y: 0, w: 5, h: 4, settings: { since_hour: "18" } },
        { id: "pad-2", widget: "quick-launch", x: 9, y: 0, w: 3, h: 3, settings: jobs() },
      ],
    },
  ],
};

async function putLayouts(request: APIRequestContext, document: Doc): Promise<void> {
  const response = await request.put(`${DEMO_URL}/api/layouts`, { headers: HEADERS, data: document });
  expect(response.ok()).toBe(true);
}

const pads = (page: Page) => page.getByRole("region", { name: "Quick launch pad" });
const pad = (page: Page) =>
  pads(page).filter({ has: page.getByRole("list", { name: "Saved jobs to start" }) });
const emptyPad = (page: Page) => pads(page).filter({ hasText: "No buttons yet" });
const night = (page: Page) => page.getByRole("region", { name: "Overnight report" });
const words = (page: Page) => night(page).getByRole("button", { name: "In words" });
const fold = (page: Page, title: string) =>
  night(page).getByRole("button", { name: new RegExp(`^${title} \\d+$`) });

async function axe(page: Page): Promise<string[]> {
  const results = await new AxeBuilder({ page }).analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

/** How far the page scrolls sideways, and what ends past the right edge (as wi-f.spec). */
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

/** (follow-up) The tiles whose bottom is below the card body's visible area: at the default size with 4 tiles, none. */
async function tilesCutAtBottom(page: Page): Promise<string[]> {
  return pad(page)
    .getByRole("list", { name: "Saved jobs to start" })
    .evaluate((list) => {
      let body: HTMLElement | null = list.parentElement;
      while (body !== null && !["auto", "scroll"].includes(getComputedStyle(body).overflowY))
        body = body.parentElement;
      if (body === null) return ["no scrolling card body"];
      const bottom = body.getBoundingClientRect().bottom;
      return [...list.querySelectorAll("li")]
        .filter((li) => li.getBoundingClientRect().bottom > bottom + 0.5)
        .map(
          (li) =>
            `${li.textContent} bottom=${String(Math.round(li.getBoundingClientRect().bottom))} > ${String(Math.round(bottom))}`,
        );
    });
}

/** Every tile stays inside its card (no tile cut off at the side). */
async function tilesInside(page: Page): Promise<string[]> {
  return pad(page).evaluate((region) => {
    const box = region.getBoundingClientRect();
    return [...region.querySelectorAll("li")]
      .filter((li) => {
        const r = li.getBoundingClientRect();
        return r.left < box.left - 0.5 || r.right > box.right + 0.5;
      })
      .map((li) => li.textContent);
  });
}

test.afterEach(async ({ page, request }) => {
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await putLayouts(request, EMPTY);
  expect((await request.post(`${DEMO_URL}/api/demo/agents/reset-launches`, { headers: HEADERS })).ok()).toBe(
    true,
  );
  await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
});

test("the pad's tiles and the grouped overnight report: both themes at three widths, axe, privacy", async ({
  page,
  request,
}) => {
  test.slow();
  await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
  // the demo Hello key and approved launch settings, as a real user has them (as c8-widgets.spec)
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
  await approveLaunchSettings(page);
  expect((await request.post(`${DEMO_URL}/api/demo/agents/plant-jobs`, { headers: HEADERS })).ok()).toBe(
    true,
  );
  await putLayouts(request, NIGHT);

  for (const theme of ["dark", "light"] as const) {
    for (const width of WIDTHS) {
      await openApp(page, { theme, keepSaved: true, viewport: { width, height: 1000 } });
      await expect(page.getByRole("heading", { level: 1 })).toHaveText("Morning check");

      // the pad: three tiles with an icon each, and the job no longer offered as a placeholder
      const tiles = pad(page).getByRole("list", { name: "Saved jobs to start" }).getByRole("listitem");
      await expect(tiles).toHaveCount(4);
      const soak = pad(page).getByRole("button", { name: "Real-agent soak" });
      await expect(soak).toBeEnabled();
      await expect(soak).toHaveAttribute("title", /Watches the running app/);
      await expect(pad(page).getByRole("button", { name: "Full test run" })).toBeEnabled();
      await expect(pad(page).getByRole("button", { name: "Restart the collector" })).toBeEnabled();
      await expect(pad(page).getByRole("button", { name: "Saved job not found" })).toBeDisabled();
      await expect(
        pad(page).getByText("No longer offered: pick another job in this card's settings."),
      ).toBeVisible();
      expect(
        await pad(page)
          .locator("[data-icon]")
          .evaluateAll((icons) => icons.map((i) => i.getAttribute("data-icon"))),
      ).toEqual(["check", "check", "restart"]);
      expect(await tilesInside(page)).toEqual([]);
      // the pad is at its default size (4 × 3) with 4 tiles: every tile is whole, nothing cut at the bottom
      expect(await tilesCutAtBottom(page)).toEqual([]);
      await expect(emptyPad(page).getByText("No buttons yet")).toBeVisible();

      // the overnight report: a headline, Failed and Waiting on you open, the others and "In words" folded
      await expect(night(page).getByText(/^\d+ runs? · /)).toBeVisible();
      await expect(fold(page, "Failed")).toHaveAttribute("aria-expanded", "true");
      await expect(night(page).getByRole("list", { name: "Failed" })).toBeVisible();
      await expect(fold(page, "Waiting on you")).toHaveAttribute("aria-expanded", "true");
      await expect(fold(page, "Done")).toHaveAttribute("aria-expanded", "false");
      await expect(words(page)).toHaveAttribute("aria-expanded", "false");
      // a saved job's row shows its title (fix round): a soak ran and failed in the planted night
      await expect(night(page).getByText("Real-agent soak").first()).toBeAttached();

      if (width === 1440) expect(await axe(page)).toEqual([]);
      if (width === 720) {
        const measured = await overflow(page);
        test.info().annotations.push({ type: "overflow", description: JSON.stringify(measured) });
        expect(measured.extra).toBeLessThanOrEqual(0);
        expect(measured.culprits).toEqual([]);
      }
      await page.screenshot({
        path: path.join(SHOTS, `cards-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
      await pad(page).screenshot({
        path: path.join(SHOTS, `pad-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
      await night(page).screenshot({
        path: path.join(SHOTS, `overnight-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
    }
  }

  // a fold opens by click and by keyboard; a Done row then shows
  await openApp(page, { theme: "dark", keepSaved: true });
  await fold(page, "Done").click();
  await expect(fold(page, "Done")).toHaveAttribute("aria-expanded", "true");
  // (review R1) an opened lower fold is scrolled into the card's view
  await expect(
    night(page).getByRole("list", { name: "Done" }).getByRole("listitem").first(),
  ).toBeInViewport();
  await night(page).screenshot({
    path: path.join(SHOTS, "overnight-done-open-dark.png"),
    animations: "disabled",
  });
  await fold(page, "Failed").focus();
  await page.keyboard.press("Enter");
  await expect(fold(page, "Failed")).toHaveAttribute("aria-expanded", "false");
  await expect(night(page).getByRole("list", { name: "Failed" })).toBeHidden();
  await page.keyboard.press("Space");
  await expect(fold(page, "Failed")).toHaveAttribute("aria-expanded", "true");
  expect(await axe(page)).toEqual([]);

  // the sentences: in the last fold, "In words"; opening it scrolls the card body only, never the page (fix round)
  const pageY = await page.evaluate(() => window.scrollY);
  await words(page).click();
  const report = night(page).getByRole("list", { name: "Overnight report" });
  await expect(report.getByRole("listitem")).toHaveCount(5);
  await expect(report.getByRole("listitem").last()).toBeInViewport();
  await expect(report.getByText(/^Saved jobs: \d+ ran \(.*\d+ failed.*\)\.$/)).toBeVisible();
  expect(await page.evaluate(() => window.scrollY)).toBe(pageY);
  await night(page).screenshot({
    path: path.join(SHOTS, "overnight-in-words-open-dark.png"),
    animations: "disabled",
  });
  expect(await axe(page)).toEqual([]);

  // a click on the tile's line (not its name) opens the job form too; cancelled, nothing approved
  const soakTile = pad(page).getByRole("listitem").filter({ hasText: "Real-agent soak" });
  // (the tile's button stretches over its line, so the click lands on the button: a real mouse click at the line)
  const line = await soakTile.getByText(/Watches the running app/).boundingBox();
  if (line === null) throw new Error("the soak tile's line is not on screen");
  await page.mouse.click(line.x + line.width / 2, line.y + line.height / 2);
  const dialog = page.getByRole("dialog", { name: "Saved jobs" });
  await expect(dialog.getByRole("radio", { name: "Real-agent soak" })).toBeChecked();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // privacy: semi and full leak nothing (the cost, an amount, is hidden at full)
  await setPrivacy(page, "semi");
  await expectNoPrivateText(page, "semi");
  await setPrivacy(page, "full");
  await expectNoPrivateText(page, "full");
  await expect(night(page).getByText(/^\d+ runs? · /)).not.toContainText(/\$\d/);
  await page.screenshot({ path: path.join(SHOTS, "cards-full-privacy-dark.png"), animations: "disabled" });
  await setPrivacy(page, "off");

  // light theme axe, with the folds open
  await openApp(page, { theme: "light", keepSaved: true });
  await fold(page, "Done").click();
  await words(page).click();
  await expect(night(page).getByRole("list", { name: "Overnight report" })).toBeVisible();
  await night(page).screenshot({
    path: path.join(SHOTS, "overnight-in-words-open-light.png"),
    animations: "disabled",
  });
  expect(await axe(page)).toEqual([]);

  // a row opens its page: with no Agents page opener from the shell yet, the Agents grid layout
  await night(page)
    .getByRole("list", { name: "Failed" })
    .getByRole("button")
    .and(page.locator('[title="Opens the Agents grid layout"]'))
    .first()
    .click();
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
});
