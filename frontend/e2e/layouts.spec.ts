import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { shotsDir } from "./helpers/shots";

// Stage 2, G4: your layouts. The sidebar lists the presets and yours; New layout, rename, duplicate, delete with Undo,
// reorder and reset all save the whole document on the backend (`PUT /api/layouts`) and survive a reload.
const SHOTS = shotsDir("fe2-g4");
const { demoPort, vitePort } = ports();
const API = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = `http://localhost:${String(vitePort)}`;

interface Doc {
  version: 2;
  active: string | null;
  layouts: { id: string; name: string; hint: string; builtin?: string; items: unknown[] }[];
}
const EMPTY: Doc = { version: 2, active: null, layouts: [] };

/** The demo server is shared by every spec: put the layouts document back to "nothing saved" (a PUT, as the app does). */
async function restore(request: APIRequestContext, document: Doc = EMPTY): Promise<void> {
  const response = await request.put(`${API}/api/layouts`, {
    headers: { Origin: ORIGIN, ...ONE_SHOT },
    data: document,
  });
  expect(response.ok()).toBe(true);
}
async function saved(request: APIRequestContext): Promise<Doc> {
  return (await (await request.get(`${API}/api/layouts`, { headers: ONE_SHOT })).json()) as Doc;
}
const mine = (id: string, name: string): Doc["layouts"][number] => ({
  id,
  name,
  hint: "Yours",
  items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 }],
});

test.beforeEach(async ({ request }) => {
  await restore(request);
});
test.afterEach(async ({ request }) => {
  await restore(request);
});

const nav = (page: Page) => page.getByRole("navigation", { name: "Main" });
const row = (page: Page, name: string) => nav(page).getByRole("button", { name, exact: true });
const options = (page: Page, name: string) =>
  nav(page).getByRole("button", { name: `Options for ${name}`, exact: true });
const dialog = (page: Page) => page.getByRole("dialog");
const heading = (page: Page) => page.getByRole("heading", { level: 1 });

/** The names in "Your layouts" (and the presets before them), top to bottom. */
async function order(page: Page): Promise<string[]> {
  return nav(page)
    .locator("[data-layout-id]")
    .evaluateAll((rows) => rows.map((r) => r.querySelector("[data-layout-focus]")?.textContent ?? ""));
}

async function createLayout(
  page: Page,
  name: string,
  from: "Blank" | "Current layout" = "Current layout",
): Promise<void> {
  await nav(page).getByRole("button", { name: "New layout" }).click();
  await dialog(page).getByRole("textbox", { name: "Name" }).fill(name);
  await dialog(page)
    .getByRole("radio", { name: new RegExp(`^${from}`) })
    .check();
  await dialog(page).getByRole("button", { name: "Create" }).click();
  await expect(dialog(page)).toHaveCount(0);
}

async function ready(page: Page, options: Parameters<typeof openApp>[1] = {}): Promise<void> {
  await openApp(page, { ...options, keepSaved: true });
  await expect(nav(page).getByRole("button", { name: "New layout" })).toBeEnabled();
}

test.describe("a new layout", () => {
  test("from the current layout: it is shown, active, saved on the backend, and still there after a reload", async ({
    page,
    request,
  }) => {
    await ready(page, { layout: "focus" });
    await createLayout(page, "Morning");
    await expect(heading(page)).toHaveText("Morning");
    await expect(row(page, "Morning")).toHaveAttribute("aria-current", "page");
    await expect(page.locator("[data-widget]")).toHaveCount(4); // wi-e: Focus has Stage progress; wi-d: Build and test health
    await expect(row(page, "Morning")).toBeFocused();
    await expect.poll(async () => (await saved(request)).active).toBe("morning");
    expect((await saved(request)).layouts.map((l) => l.name)).toEqual(["Morning"]);
    await page.reload();
    await expect(heading(page)).toHaveText("Morning");
    await expect(row(page, "Morning")).toHaveAttribute("aria-current", "page");
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Morning"]);
  });

  test("blank starts with no cards; a name that exists is refused with a message", async ({ page }) => {
    await ready(page);
    await createLayout(page, "Empty", "Blank");
    await expect(heading(page)).toHaveText("Empty");
    await expect(page.locator("[data-widget]")).toHaveCount(0);
    await nav(page).getByRole("button", { name: "New layout" }).click();
    await dialog(page).getByRole("textbox", { name: "Name" }).fill("empty");
    await dialog(page).getByRole("button", { name: "Create" }).click();
    await expect(dialog(page).getByRole("alert")).toHaveText("A layout with this name already exists.");
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toHaveCount(0);
  });

  test("the active layout is what the backend says on the next start, even with nothing stored locally", async ({
    page,
    request,
  }) => {
    await restore(request, { version: 2, active: "mine", layouts: [mine("mine", "Mine")] });
    await openApp(page, { keepSaved: true });
    await expect(heading(page)).toHaveText("Mine");
    await page.evaluate(() => {
      localStorage.clear();
    });
    await page.reload();
    await expect(heading(page)).toHaveText("Mine");
  });

  test("switching layouts is saved too", async ({ page, request }) => {
    await ready(page);
    await row(page, "Markets").click();
    await expect.poll(async () => (await saved(request)).active).toBe("markets");
  });
});

test.describe("a saved card of a removed widget (W0: GCP usage)", () => {
  test("is dropped on load with no placeholder; the backend keeps it until the next normal save", async ({
    page,
    request,
  }) => {
    const withGcp = {
      ...mine("a", "Morning routine"),
      items: [
        { id: "system-1", widget: "system", x: 0, y: 0, w: 6, h: 4 },
        { id: "gcp-1", widget: "gcp", x: 6, y: 0, w: 6, h: 4 },
      ],
    };
    await restore(request, { version: 2, active: "a", layouts: [withGcp] });
    await ready(page);
    await expect(heading(page)).toHaveText("Morning routine");
    await expect(page.locator("[data-widget]")).toHaveCount(1);
    await expect(page.getByText("Widget not available")).toHaveCount(0);
    expect(JSON.stringify(await saved(request))).toContain('"gcp-1"'); // nothing was saved at startup
    await createLayout(page, "After W0"); // the next normal save writes the whole document
    await expect.poll(async () => (await saved(request)).layouts.map((l) => l.name)).toContain("After W0");
    expect(JSON.stringify(await saved(request))).not.toContain('"gcp');
  });
});

test.describe("rename", () => {
  test("inline: Enter saves, Escape cancels, and a taken name is refused", async ({ page, request }) => {
    await restore(request, { version: 2, active: null, layouts: [mine("a", "Alpha"), mine("b", "Beta")] });
    await ready(page);
    await options(page, "Alpha").click();
    await page.getByRole("menuitem", { name: "Rename" }).click();
    const field = nav(page).getByRole("textbox", { name: "Name of Alpha" });
    await expect(field).toBeFocused();
    await field.fill("beta");
    await page.keyboard.press("Enter");
    await expect(nav(page).getByRole("alert")).toHaveText("A layout with this name already exists.");
    await field.fill("Omega");
    await page.keyboard.press("Escape");
    await expect(row(page, "Alpha")).toBeFocused();
    await options(page, "Alpha").click();
    await page.getByRole("menuitem", { name: "Rename" }).click();
    await nav(page).getByRole("textbox", { name: "Name of Alpha" }).fill("Omega");
    await page.keyboard.press("Enter");
    await expect(row(page, "Omega")).toBeFocused();
    await expect
      .poll(async () => (await saved(request)).layouts.map((l) => l.name))
      .toEqual(["Omega", "Beta"]);
    await page.reload();
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Omega", "Beta"]);
  });
});

test.describe("duplicate", () => {
  test("a preset becomes your own copy and the preset stays as it was", async ({ page, request }) => {
    await ready(page);
    await options(page, "Focus").click();
    await page.getByRole("menuitem", { name: "Duplicate" }).click();
    await expect(heading(page)).toHaveText("Focus copy");
    await expect(page.locator("[data-widget]")).toHaveCount(4); // wi-e: Focus has Stage progress; wi-d: Build and test health
    await expect.poll(async () => (await saved(request)).layouts.map((l) => l.name)).toEqual(["Focus copy"]);
    await page.reload();
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Focus copy"]);
    await options(page, "Focus").click();
    await expect(page.getByRole("menuitem")).toHaveText(["Duplicate"]);
  });
});

test.describe("delete", () => {
  test("goes at once with an Undo; Undo brings it back, in place and active", async ({ page, request }) => {
    await restore(request, {
      version: 2,
      active: "b",
      layouts: [mine("a", "Alpha"), mine("b", "Beta"), mine("c", "Gamma")],
    });
    await ready(page);
    await expect(heading(page)).toHaveText("Beta");
    await options(page, "Beta").click();
    await page.getByRole("menuitem", { name: "Delete" }).click();
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha", "Gamma"]);
    await expect(heading(page)).toHaveText("Overview");
    await expect(page.getByRole("status", { name: "Layout changes" })).toHaveText(/Deleted “Beta”/);
    await expect(row(page, "Gamma")).toBeFocused();
    await expect
      .poll(async () => (await saved(request)).layouts.map((l) => l.name))
      .toEqual(["Alpha", "Gamma"]);
    await page.getByRole("button", { name: "Undo" }).click();
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha", "Beta", "Gamma"]);
    await expect(heading(page)).toHaveText("Beta");
    await expect
      .poll(async () => (await saved(request)).layouts.map((l) => l.name))
      .toEqual(["Alpha", "Beta", "Gamma"]);
    expect((await saved(request)).active).toBe("b");
  });

  test("the Undo bar goes away by itself after about 6 seconds and the delete stays", async ({
    page,
    request,
  }) => {
    await restore(request, { version: 2, active: null, layouts: [mine("a", "Alpha")] });
    await ready(page);
    await options(page, "Alpha").click();
    await page.getByRole("menuitem", { name: "Delete" }).click();
    await expect(page.getByRole("button", { name: "Undo" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Undo" })).toHaveCount(0, { timeout: 9000 });
    expect((await saved(request)).layouts).toEqual([]);
  });

  test("a preset has no Delete", async ({ page }) => {
    await ready(page);
    await options(page, "Overview").click();
    await expect(page.getByRole("menuitem", { name: "Delete" })).toHaveCount(0);
  });
});

test.describe("reorder", () => {
  const three: Doc = {
    version: 2,
    active: null,
    layouts: [mine("a", "Alpha"), mine("b", "Beta"), mine("c", "Gamma")],
  };

  test("Move up and Move down from the keyboard", async ({ page, request }) => {
    await restore(request, three);
    await ready(page);
    await options(page, "Gamma").focus();
    await page.keyboard.press("Enter");
    await page.getByRole("menuitem", { name: "Move up" }).press("Enter");
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha", "Gamma", "Beta"]);
    await expect(options(page, "Gamma")).toBeFocused();
    await expect
      .poll(async () => (await saved(request)).layouts.map((l) => l.name))
      .toEqual(["Alpha", "Gamma", "Beta"]);
    await page.reload();
    // waits for the saved layouts to load (read straight after the reload, it could see the presets alone)
    await expect.poll(() => order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha", "Gamma", "Beta"]);
  });

  test("dragging a row onto another moves it there", async ({ page, request }) => {
    await restore(request, three);
    await ready(page);
    await nav(page).locator('[data-layout-id="c"]').dragTo(nav(page).locator('[data-layout-id="a"]'));
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Gamma", "Alpha", "Beta"]);
    await expect.poll(async () => (await saved(request)).layouts.map((l) => l.id)).toEqual(["c", "a", "b"]);
    await nav(page).locator('[data-layout-id="c"]').dragTo(nav(page).locator('[data-layout-id="b"]'));
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha", "Beta", "Gamma"]);
  });

  test("a preset row can't be dragged into your layouts", async ({ page, request }) => {
    await restore(request, three);
    await ready(page);
    await nav(page).locator('[data-layout-id="focus"]').dragTo(nav(page).locator('[data-layout-id="a"]'));
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha", "Beta", "Gamma"]);
  });
});

test.describe("reset a preset", () => {
  async function editedOverview(request: APIRequestContext): Promise<void> {
    await restore(request, {
      version: 2,
      active: null,
      layouts: [
        {
          id: "overview",
          name: "Overview",
          hint: "Everything at a glance",
          builtin: "overview",
          items: [{ id: "system-1", widget: "system", x: 0, y: 0, w: 12, h: 4 }],
        },
      ],
    });
  }

  test("an edited preset offers Reset to default, which removes the override (SS: no sidebar dot for a saved edit)", async ({
    page,
    request,
  }) => {
    await editedOverview(request);
    await ready(page);
    await expect(page.locator("[data-widget]")).toHaveCount(1);
    // SS: the sidebar's dot means unsaved edits only; "Edited from the default" lives in the Layouts manager
    await expect(row(page, "Overview")).not.toHaveAccessibleDescription("Edited from the default");
    await expect(nav(page).locator("[data-edited], [data-unsaved]")).toHaveCount(0);
    await options(page, "Overview").click();
    // saved before versions were recorded and missing built-in cards: the way to SS's offer in the manager is here too
    await expect(page.getByRole("menuitem")).toHaveText(["Duplicate", "Reset to default", "Manage layouts…"]);
    await page.getByRole("menuitem", { name: "Reset to default" }).click();
    await expect(page.locator("[data-widget]")).toHaveCount(8); // wi-c: Git and projects
    await expect.poll(async () => (await saved(request)).layouts).toEqual([]);
    await page.reload();
    await expect(page.locator("[data-widget]")).toHaveCount(8); // wi-c: Git and projects
  });

  test("an unedited preset offers no Reset", async ({ page }) => {
    await ready(page);
    await options(page, "Markets").click();
    await expect(page.getByRole("menuitem")).toHaveText(["Duplicate"]);
  });
});

test.describe("collapsed sidebar and top bar", () => {
  test("at 1000 px your layouts are icons; New layout and Manage layouts work", async ({ page, request }) => {
    await restore(request, { version: 2, active: null, layouts: [mine("a", "Alpha")] });
    await ready(page, { viewport: { width: 1000, height: 800 } });
    await expect(row(page, "Alpha")).toBeVisible();
    await expect(nav(page).getByRole("button", { name: /^Options for/ })).toHaveCount(0);
    await createLayout(page, "Narrow");
    await expect(heading(page)).toHaveText("Narrow");
    await nav(page).getByRole("button", { name: "Manage layouts" }).click();
    await dialog(page).getByRole("button", { name: "Options for Alpha" }).click();
    await page.getByRole("menuitem", { name: "Rename" }).click();
    await dialog(page).getByRole("textbox", { name: "Name of Alpha" }).fill("Alpha 2");
    await page.keyboard.press("Enter");
    await expect(dialog(page).getByRole("button", { name: "Alpha 2", exact: true })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toHaveCount(0);
    await expect
      .poll(async () => (await saved(request)).layouts.map((l) => l.name))
      .toEqual(["Alpha 2", "Narrow"]);
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets", "Alpha 2", "Narrow"]);
  });

  test("at 600 px the menu lists yours, and New layout and Manage layouts open dialogs", async ({
    page,
    request,
  }) => {
    await restore(request, { version: 2, active: null, layouts: [mine("a", "Alpha")] });
    await openApp(page, { viewport: { width: 600, height: 800 }, keepSaved: true });
    await page.getByRole("button", { name: "Menu" }).click();
    await expect(page.getByRole("menuitem", { name: "New layout…" })).toBeEnabled();
    await expect(page.getByRole("menuitem", { name: "Alpha" })).toBeVisible();
    await page.getByRole("menuitem", { name: "New layout…" }).click();
    await dialog(page).getByRole("textbox", { name: "Name" }).fill("Phone");
    await dialog(page).getByRole("button", { name: "Create" }).click();
    await expect(heading(page)).toHaveText("Phone");
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: "Manage layouts…" }).click();
    await dialog(page).getByRole("button", { name: "Options for Alpha" }).click();
    await page.getByRole("menuitem", { name: "Delete" }).click();
    // the Undo bar is inside the open dialog, so it can be reached there
    await expect(dialog(page).getByRole("status", { name: "Layout changes" })).toHaveText(/Deleted “Alpha”/);
    await expect.poll(async () => (await saved(request)).layouts.map((l) => l.name)).toEqual(["Phone"]);
    await dialog(page).getByRole("button", { name: "Undo" }).click();
    await expect
      .poll(async () => (await saved(request)).layouts.map((l) => l.name))
      .toEqual(["Alpha", "Phone"]);
  });
});

test.describe("when saving fails", () => {
  test("the change goes back and an error shows near the sidebar", async ({ page }) => {
    await ready(page);
    await page.route("**/api/layouts", async (route) => {
      if (route.request().method() === "PUT")
        await route.fulfill({ status: 500, json: { error: "disk_full" } });
      else await route.continue();
    });
    await options(page, "Focus").click();
    await page.getByRole("menuitem", { name: "Duplicate" }).click();
    await expect(page.getByRole("alert")).toContainText("Couldn't save your layouts");
    expect(await order(page)).toEqual(["Overview", "Focus", "Markets"]);
    await page.getByRole("button", { name: "Dismiss" }).click();
    await expect(page.getByRole("alert")).toHaveCount(0);
  });
});

async function expectNoSeriousViolations(page: Page): Promise<void> {
  const results = await new AxeBuilder({ page }).analyze();
  const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
}

for (const theme of ["dark", "light"] as const) {
  test.describe(`axe and pictures (${theme})`, () => {
    test("the ⋯ menu, the New layout dialog and the rename field have no serious violations", async ({
      page,
      request,
    }) => {
      await restore(request, { version: 2, active: null, layouts: [mine("a", "Alpha"), mine("b", "Beta")] });
      await ready(page, { theme });
      await options(page, "Alpha").click();
      await expect(page.getByRole("menuitem", { name: "Rename" })).toBeVisible();
      await expectNoSeriousViolations(page);
      await page.screenshot({ path: path.join(SHOTS, `menu-${theme}.png`) });
      await page.getByRole("menuitem", { name: "Rename" }).click();
      await expect(nav(page).getByRole("textbox", { name: "Name of Alpha" })).toBeFocused();
      await expectNoSeriousViolations(page);
      await page.keyboard.press("Escape");
      await nav(page).getByRole("button", { name: "New layout" }).click();
      await dialog(page).getByRole("textbox", { name: "Name" }).fill("alpha");
      await dialog(page).getByRole("button", { name: "Create" }).click();
      await expect(dialog(page).getByRole("alert")).toBeVisible();
      await expectNoSeriousViolations(page);
      await page.screenshot({ path: path.join(SHOTS, `dialog-${theme}.png`) });
    });

    test("the sidebar with an edited preset and the Undo bar", async ({ page, request }) => {
      await restore(request, {
        version: 2,
        active: "a",
        layouts: [
          {
            id: "focus",
            name: "Focus",
            hint: "Deadlines and agents front and centre",
            builtin: "focus",
            items: [{ id: "deadlines-1", widget: "deadlines", x: 0, y: 0, w: 12, h: 7 }],
          },
          mine("a", "Morning routine"),
          mine("b", "Markets only"),
        ],
      });
      await ready(page, { theme });
      await nav(page).getByRole("button", { name: "Options for Morning routine" }).hover();
      await nav(page).getByRole("button", { name: "Options for Morning routine" }).focus();
      await page.screenshot({ path: path.join(SHOTS, `sidebar-${theme}.png`) });
      await options(page, "Markets only").click();
      await page.getByRole("menuitem", { name: "Delete" }).click();
      await expect(page.getByRole("button", { name: "Undo" })).toBeVisible();
      await expectNoSeriousViolations(page);
      await page.screenshot({ path: path.join(SHOTS, `undo-${theme}.png`) });
    });

    test("collapsed and top bar", async ({ page, request }) => {
      await restore(request, { version: 2, active: null, layouts: [mine("a", "Alpha")] });
      await ready(page, { theme, viewport: { width: 1000, height: 700 } });
      await page.screenshot({ path: path.join(SHOTS, `collapsed-${theme}.png`) });
      await nav(page).getByRole("button", { name: "Manage layouts" }).click();
      await expect(dialog(page)).toBeVisible();
      await expectNoSeriousViolations(page);
      await page.screenshot({ path: path.join(SHOTS, `manage-${theme}.png`) });
      await page.keyboard.press("Escape");
      await page.setViewportSize({ width: 600, height: 700 });
      await page.getByRole("button", { name: "Menu" }).click();
      await expectNoSeriousViolations(page);
      await page.screenshot({ path: path.join(SHOTS, `topbar-${theme}.png`) });
    });
  });
}
