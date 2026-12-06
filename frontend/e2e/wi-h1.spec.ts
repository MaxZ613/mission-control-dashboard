import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { approveLaunchSettings } from "./helpers/launch";
import { openSettingsTab } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

// wi-h1 on the demo server: the saved jobs' minutes stepper as one grouped control with a typed field (type, clamp,
// revert, then the keys), shot in both themes at three widths with axe on the dialog; and the native dropdowns, whose
// open list can't be screenshotted, proved readable by their computed styles: every select names the theme's colour
// scheme, and every option has a solid fill and text at 4.5:1 or more, in both themes.
const SHOTS = shotsDir("wi-h1");
const HEADERS = { Origin: APP_ORIGIN, ...ONE_SHOT };
const THEMES = ["dark", "light"] as const;
const WIDTHS = [1440, 1100, 720] as const;

const PAD_LAYOUT = {
  version: 2,
  active: "pad",
  layouts: [
    {
      id: "pad",
      name: "Pad check",
      hint: "Yours",
      items: [{ id: "pad-1", widget: "quick-launch", x: 0, y: 0, w: 4, h: 3 }],
    },
  ],
};
const EMPTY = { version: 2, active: null, layouts: [] };

async function enrolAndApprove(page: Page) {
  await openApp(page, { theme: "dark" });
  await openSettingsTab(page, "Launch & approvals");
  const security = page.locator("section", { has: page.getByRole("heading", { name: "Security" }) });
  await security.scrollIntoViewIfNeeded();
  await security.getByRole("button", { name: "Enrol Hello key" }).click();
  await expect(security.getByText("Enrolled", { exact: true })).toBeVisible();
  await approveLaunchSettings(page);
}

async function openSavedJobs(page: Page) {
  await page
    .locator("aside")
    .getByRole("button", { name: /^Agents/ })
    .click();
  const launched = page.getByRole("region", { name: "Launched" });
  await expect(launched).toBeVisible();
  await launched.getByRole("button", { name: "Saved jobs" }).click();
  const dialog = page.getByRole("dialog", { name: "Saved jobs" });
  await dialog.getByRole("radio", { name: "Real-agent soak" }).click();
  return dialog;
}

async function axe(page: Page) {
  const result = await new AxeBuilder({ page }).include("[role=dialog]").analyze();
  expect(
    result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`),
  ).toEqual([]);
}

interface SelectLook {
  colorScheme: string;
  /** the select's own background-color is solid (the open list's frame takes it) */
  ownFillOpaque: boolean;
  options: { text: string; ratio: number; opaque: boolean }[];
}

/**
 * The select's computed colour scheme and whether its own fill is solid, and each option's text-on-fill contrast and
 * whether its fill is solid. The contrast is taken against the fill as the popup paints it: composited over white,
 * which is what made the old see-through fills unreadable.
 */
function look(select: Locator): Promise<SelectLook> {
  return select.evaluate((element) => {
    const channels = (css: string) => {
      const match = /rgba?\(([^)]+)\)/.exec(css);
      if (match === null) throw new Error(`unexpected colour ${css}`);
      const [r = 0, g = 0, b = 0, a = 1] = (match[1] ?? "")
        .split(/[\s,/]+/)
        .filter(Boolean)
        .map(Number);
      return { r, g, b, a };
    };
    const luminance = ({ r, g, b }: { r: number; g: number; b: number }) => {
      const lin = (c: number) => {
        const s = c / 255;
        return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      };
      return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
    };
    const overWhite = ({ r, g, b, a }: { r: number; g: number; b: number; a: number }) => ({
      r: r * a + 255 * (1 - a),
      g: g * a + 255 * (1 - a),
      b: b * a + 255 * (1 - a),
    });
    const options = [...(element as HTMLSelectElement).options].map((option) => {
      const style = getComputedStyle(option);
      const text = channels(style.color);
      const fill = overWhite(channels(style.backgroundColor));
      const [hi, lo] = [luminance(text), luminance(fill)].sort((x, y) => y - x) as [number, number];
      return {
        text: option.text,
        ratio: (hi + 0.05) / (lo + 0.05),
        opaque: channels(style.backgroundColor).a === 1 && text.a === 1,
      };
    });
    const own = getComputedStyle(element);
    return { colorScheme: own.colorScheme, ownFillOpaque: channels(own.backgroundColor).a === 1, options };
  });
}

async function expectReadable(select: Locator, theme: "dark" | "light") {
  const seen = await look(select);
  // colorScheme is inherited from <html>, so it matched even before the fix: it only guards a later override. The real
  // guards are the solid fills (the select's own, for the list's frame, and each option's) and the contrast below.
  expect(seen.colorScheme).toBe(theme);
  expect(seen.ownFillOpaque, "the select's own fill is solid").toBe(true);
  expect(seen.options.length).toBeGreaterThan(0);
  for (const option of seen.options) {
    expect(option.opaque, `option "${option.text}" has a solid fill`).toBe(true);
    expect(option.ratio, `option "${option.text}" contrast`).toBeGreaterThanOrEqual(4.5);
  }
}

test.beforeEach(async ({ request }) => {
  await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
});

test.afterEach(async ({ request }) => {
  await request.put(`${DEMO_URL}/api/layouts`, { headers: HEADERS, data: EMPTY });
  expect((await request.post(`${DEMO_URL}/api/demo/agents/reset-launches`, { headers: HEADERS })).ok()).toBe(
    true,
  );
  await request.post(`${DEMO_URL}/api/demo/presence/reset`, { headers: HEADERS });
});

test("the minutes stepper: type, clamp and revert, then the keys; shots and axe in both themes", async ({
  page,
}) => {
  test.slow();
  await enrolAndApprove(page);
  for (const theme of THEMES) {
    await openApp(page, { theme });
    const dialog = await openSavedJobs(page);
    const minutes = dialog.getByRole("spinbutton", { name: /Minutes/ });
    await expect(minutes).toHaveValue("60");

    // typing inside the range, then Enter: kept (and the dialog's form isn't submitted: no Hello step)
    await minutes.fill("45");
    await minutes.press("Enter");
    await expect(minutes).toHaveAttribute("aria-valuenow", "45");
    await expect(page.getByRole("dialog", { name: /^Start / })).toHaveCount(0);
    // above the range, then blur: clamped to the stepper's own top
    await minutes.fill("500");
    await minutes.blur();
    await expect(minutes).toHaveValue("110");
    await expect(dialog.getByRole("button", { name: "Minutes: +10" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    // garbage, then Enter: back to the last good value
    await minutes.fill("abc");
    await minutes.press("Enter");
    await expect(minutes).toHaveValue("110");
    // the keys while the field has focus
    await minutes.press("PageDown");
    await expect(minutes).toHaveAttribute("aria-valuenow", "100");
    await minutes.press("ArrowDown");
    await minutes.press("ArrowDown");
    await expect(minutes).toHaveValue("98");
    // Left / Right are the text field's own: they move the caret and never step
    await minutes.press("End"); // (End is a step here: to 110)
    await minutes.press("ArrowLeft");
    await minutes.press("ArrowRight");
    await expect(minutes).toHaveValue("110");
    await minutes.fill("98");
    await minutes.press("ArrowLeft");
    expect(await minutes.evaluate((input) => (input as HTMLInputElement).selectionStart)).toBe(1);
    await minutes.press("Enter");
    await expect(minutes).toHaveValue("98");
    await minutes.press("Home");
    await expect(minutes).toHaveValue("1");
    await expect(dialog.getByRole("button", { name: "Minutes: one less" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    await minutes.press("End");
    await minutes.press("PageDown");
    await minutes.press("PageDown");
    await minutes.press("PageDown");
    await expect(minutes).toHaveValue("80");
    await dialog.getByRole("button", { name: "Minutes: −10" }).click();
    await dialog.getByRole("button", { name: "Minutes: one less" }).click();
    await expect(minutes).toHaveValue("69");
    await axe(page);

    // the resting look first: nothing in the group focused
    await page.evaluate(() => {
      (document.activeElement as HTMLElement | null)?.blur();
    });
    const field = dialog.locator("[data-job-field=minutes]");
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: 900 });
      await field.scrollIntoViewIfNeeded();
      // the field fits its dialog: nothing is cut off or wraps out of it
      const [fieldBox, dialogBox] = await Promise.all([field.boundingBox(), dialog.boundingBox()]);
      expect(fieldBox).not.toBeNull();
      expect(dialogBox).not.toBeNull();
      if (fieldBox !== null && dialogBox !== null) {
        expect(fieldBox.x).toBeGreaterThanOrEqual(dialogBox.x);
        expect(fieldBox.x + fieldBox.width).toBeLessThanOrEqual(dialogBox.x + dialogBox.width);
      }
      await field.screenshot({
        path: path.join(SHOTS, `stepper-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
      await page.screenshot({
        path: path.join(SHOTS, `jobs-${theme}-${String(width)}.png`),
        animations: "disabled",
      });
    }
    // focus on the field: the group's border and the inset ring
    await page.setViewportSize({ width: 1440, height: 900 });
    await minutes.focus();
    await field.screenshot({ path: path.join(SHOTS, `stepper-${theme}-focus.png`), animations: "disabled" });
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
  }
});

test("every native dropdown reads well in both themes: the pad settings, a shell select, the job form", async ({
  page,
  request,
}) => {
  test.slow();
  await enrolAndApprove(page);
  for (const theme of THEMES) {
    // the quick launch pad's settings: the selects the user saw as a white list with pale options
    expect((await request.put(`${DEMO_URL}/api/layouts`, { headers: HEADERS, data: PAD_LAYOUT })).ok()).toBe(
      true,
    );
    await openApp(page, { theme, keepSaved: true });
    // (the app reopens the page seen last: on the second round that is the Agents page, so pick the layout)
    await page.locator("aside").getByRole("button", { name: "Pad check", exact: true }).click();
    await page.getByRole("button", { name: "Quick launch pad settings" }).click();
    const settings = page.getByRole("dialog", { name: "Quick launch pad settings" });
    const padSelects = settings.getByRole("combobox");
    await expect(padSelects.first()).toBeVisible();
    // the saved jobs arrive after the dialog opens: check the options the user saw ("None" and the jobs), not just "None"
    await expect.poll(() => padSelects.first().locator("option").count()).toBeGreaterThan(1);
    for (const select of await padSelects.all()) await expectReadable(select, theme);
    await page.screenshot({ path: path.join(SHOTS, `pad-settings-${theme}.png`), animations: "disabled" });
    await page.keyboard.press("Escape");
    await expect(settings).toBeHidden();

    // a shell select: Settings' "Section" dropdown, on a narrow window
    await page.setViewportSize({ width: 720, height: 900 });
    await openSettingsTab(page, "General");
    await expectReadable(page.getByRole("combobox", { name: "Section" }), theme);
    await page.screenshot({
      path: path.join(SHOTS, `settings-section-${theme}-720.png`),
      animations: "disabled",
    });
    await page.setViewportSize({ width: 1440, height: 980 });

    // the job form's commit select
    const dialog = await openSavedJobs(page);
    await dialog.getByRole("radio", { name: "Full test run" }).click();
    await expectReadable(dialog.getByRole("combobox", { name: "Commit" }), theme);
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
  }
});
