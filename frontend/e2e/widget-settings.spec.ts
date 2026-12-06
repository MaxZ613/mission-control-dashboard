import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Page } from "@playwright/test";
import { ports } from "../scripts/lib.mjs";
import { ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-ws");
const { demoPort, vitePort } = ports();
const API = `http://127.0.0.1:${String(demoPort)}`;
const ORIGIN = `http://localhost:${String(vitePort)}`;

const markets = (page: Page) => page.getByRole("region", { name: "Markets" });
const weather = (page: Page) => page.getByRole("region", { name: "Weather" });
const dialog = (page: Page) => page.getByRole("dialog");
const tickers = (page: Page) => markets(page).getByRole("list", { name: "Tickers" }).getByRole("listitem");

const DEFAULT_MARKETS = { symbols: ["VOO", "SCHD"] };
const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };

/** The demo server is shared by every spec: put both widgets back to their defaults (a PUT, as the app does). */
async function restore(request: APIRequestContext): Promise<void> {
  const headers = { Origin: ORIGIN, ...ONE_SHOT };
  await request.put(`${API}/api/widget-settings/markets`, { headers, data: DEFAULT_MARKETS });
  await request.put(`${API}/api/widget-settings/weather`, { headers, data: { location: BOSTON } });
  // Since G5 a card's settings live in the layout (the dialog saves the layout): put the empty document back too.
  await request.put(`${API}/api/layouts`, { headers, data: { version: 2, active: null, layouts: [] } });
}

test.beforeEach(async ({ request }) => {
  await restore(request);
});
test.afterEach(async ({ request }) => {
  await restore(request);
});

async function openMarketsSettings(page: Page): Promise<void> {
  await markets(page).getByRole("button", { name: "Markets settings" }).click();
  await expect(dialog(page).getByRole("list", { name: "Symbols" })).toBeVisible();
}
async function openWeatherSettings(page: Page): Promise<void> {
  await weather(page).getByRole("button", { name: "Weather settings" }).click();
  await expect(dialog(page).getByRole("combobox", { name: "Location" })).toBeVisible();
}
async function pickParis(page: Page): Promise<void> {
  await dialog(page).getByRole("combobox", { name: "Location" }).fill("pari");
  await dialog(page).getByRole("option", { name: "Paris, Ile-de-France, France" }).click();
}

test.describe("the settings gear", () => {
  test("is on Markets and Weather and on no other card", async ({ page }) => {
    await openApp(page);
    await expect(tickers(page)).toHaveCount(2);
    await expect(page.getByRole("button", { name: /settings$/ })).toHaveCount(2);
    await expect(markets(page).getByRole("button", { name: "Markets settings" })).toBeVisible();
    await expect(weather(page).getByRole("button", { name: "Weather settings" })).toBeVisible();
  });
});

test.describe("choosing your stocks", () => {
  test("add one, remove one, Save: the card follows within the stream update, and it is still there after a reload", async ({
    page,
  }) => {
    await openApp(page);
    await expect(tickers(page)).toHaveCount(2);
    await openMarketsSettings(page);
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).fill("aapl");
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).press("Enter");
    await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(3);
    await dialog(page).getByRole("button", { name: "Remove SCHD" }).click();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(tickers(page)).toHaveCount(2);
    await expect(tickers(page).nth(1)).toContainText("AAPL");
    await expect(markets(page)).not.toContainText("SCHD");
    await expect(markets(page).getByRole("button", { name: "Markets settings" })).toBeFocused();
    await page.reload();
    await expect(tickers(page)).toHaveCount(2);
    await expect(markets(page)).toContainText("AAPL");
    await expect(markets(page)).not.toContainText("SCHD");
  });

  test("reordering moves the rows", async ({ page }) => {
    await openApp(page);
    await openMarketsSettings(page);
    await dialog(page).getByRole("button", { name: "Move SCHD up" }).click();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(tickers(page).first()).toContainText("SCHD");
    await expect(tickers(page).nth(1)).toContainText("VOO");
  });

  test("an unknown symbol is refused with a message and not added", async ({ page }) => {
    await openApp(page);
    await openMarketsSettings(page);
    const box = dialog(page).getByRole("textbox", { name: "Add a symbol" });
    await box.fill("zztop");
    await box.press("Enter");
    await expect(dialog(page).getByText("Couldn't find that symbol")).toBeVisible();
    await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(2);
    await expect(dialog(page).getByRole("button", { name: "Save" })).toBeDisabled();
  });

  test("Cancel and Esc throw the changes away", async ({ page }) => {
    await openApp(page);
    await openMarketsSettings(page);
    await dialog(page).getByRole("button", { name: "Remove SCHD" }).click();
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(tickers(page)).toHaveCount(2);
    await openMarketsSettings(page);
    await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(2);
    await dialog(page).getByRole("button", { name: "Remove VOO" }).click();
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toHaveCount(0);
    await expect(markets(page).getByRole("button", { name: "Markets settings" })).toBeFocused();
    await expect(tickers(page)).toHaveCount(2);
    await page.reload();
    await expect(markets(page)).toContainText("VOO");
  });

  test("a refused save shows the reason, keeps the dialog and changes nothing", async ({ page }) => {
    // Since G5 the dialog saves the card's settings with the layout (`PUT /api/layouts`).
    await page.route(`${API}/api/layouts`, async (route) => {
      if (route.request().method() !== "PUT") return route.fallback();
      return route.fulfill({
        status: 422,
        headers: { "access-control-allow-origin": ORIGIN, "content-type": "application/json" },
        body: JSON.stringify({ detail: { message: "invalid layouts", error: "invalid items" } }),
      });
    });
    await openApp(page);
    await openMarketsSettings(page);
    await dialog(page).getByRole("button", { name: "Remove SCHD" }).click();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page).getByRole("alert")).toContainText(
      "The backend refused your layouts (invalid items).",
    );
    await expect(dialog(page)).toBeVisible();
    await expect(tickers(page)).toHaveCount(2);
    await page.unroute(`${API}/api/layouts`);
    const saved = await page.request.get(`${API}/api/layouts`, { headers: ONE_SHOT });
    expect(((await saved.json()) as { layouts: unknown[] }).layouts).toEqual([]);
  });
});

test.describe("choosing your weather location", () => {
  test("search, pick, Save: the card shows the new place and its station, and it survives a reload", async ({
    page,
  }) => {
    await openApp(page);
    await expect(weather(page).getByText("Boston, MA")).toBeVisible();
    await expect(weather(page).getByText("KBOS")).toBeVisible();
    await openWeatherSettings(page);
    await expect(dialog(page).getByText("Boston, MA")).toBeVisible(); // the current location
    await pickParis(page);
    await expect(dialog(page).getByText("Paris, Ile-de-France, France")).toBeVisible();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(weather(page).getByText("Paris, Ile-de-France, France")).toBeVisible();
    await expect(weather(page).getByText("LFPG")).toBeVisible();
    await expect(weather(page).getByText("Boston, MA")).toHaveCount(0);
    await page.reload();
    await expect(weather(page).getByText("Paris, Ile-de-France, France")).toBeVisible();
  });

  test("a place with no station falls back to Open-Meteo", async ({ page }) => {
    await openApp(page);
    await openWeatherSettings(page);
    await dialog(page).getByRole("combobox", { name: "Location" }).fill("parisv");
    await dialog(page)
      .getByRole("option", { name: /Parisville/ })
      .click();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(weather(page).getByText("Parisville, Quebec, Canada")).toBeVisible();
    await expect(weather(page).getByText("Open-Meteo")).toBeVisible();
  });

  test("the results list works from the keyboard and Esc closes it before the dialog", async ({ page }) => {
    await openApp(page);
    await openWeatherSettings(page);
    const box = dialog(page).getByRole("combobox", { name: "Location" });
    await box.fill("pari");
    await expect(dialog(page).getByRole("option")).toHaveCount(2);
    await box.press("ArrowDown");
    await expect(dialog(page).getByRole("option").first()).toHaveAttribute("aria-selected", "true");
    await box.press("Escape");
    await expect(dialog(page).getByRole("option")).toHaveCount(0);
    await expect(dialog(page)).toBeVisible();
    await box.press("ArrowDown");
    await box.press("ArrowDown");
    await box.press("Enter");
    await expect(dialog(page).getByText("Parisville, Quebec, Canada")).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toHaveCount(0);
    await expect(weather(page).getByText("Boston, MA")).toBeVisible(); // discarded
  });
});

test.describe("privacy in the settings dialog", () => {
  test("at semi the weather card's place and the dialog's current values are masked until Show values", async ({
    page,
  }) => {
    await openApp(page);
    await expect(weather(page).getByText("Boston, MA")).toBeVisible();
    await setPrivacy(page, "semi");
    await expect(weather(page).getByText("Boston, MA")).toHaveCount(0);
    await expectNoPrivateText(page, "semi");
    await openWeatherSettings(page);
    await expect(dialog(page).getByText(/Current location:/)).toBeVisible();
    await expectNoPrivateText(page, "semi");
    await dialog(page).getByRole("button", { name: "Show values" }).click();
    await expect(dialog(page).getByText("Boston, MA")).toBeVisible();
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await openMarketsSettings(page);
    await expectNoPrivateText(page, "semi"); // the symbols are masked in the list too
    await expect(dialog(page).getByRole("button", { name: "Remove item 1" })).toBeVisible();
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await setPrivacy(page, "full");
    await openWeatherSettings(page);
    await expectNoPrivateText(page, "full");
  });
});

for (const theme of ["dark", "light"] as const) {
  test.describe(`axe on the open dialogs (${theme})`, () => {
    for (const which of ["markets", "weather"] as const) {
      test(`${which} settings has nothing serious or critical`, async ({ page }) => {
        await openApp(page, { theme });
        await expect(tickers(page)).toHaveCount(2);
        if (which === "markets") await openMarketsSettings(page);
        else {
          await openWeatherSettings(page);
          await dialog(page).getByRole("combobox", { name: "Location" }).fill("pari");
          await expect(dialog(page).getByRole("option")).toHaveCount(2);
        }
        const results = await new AxeBuilder({ page }).analyze();
        const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
        expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
      });
    }
  });
}

test.describe("screenshots", () => {
  for (const theme of ["dark", "light"] as const) {
    test(`the gear, the dialogs and the changed cards (${theme})`, async ({ page }) => {
      await openApp(page, { theme });
      await expect(tickers(page)).toHaveCount(2);
      await markets(page).screenshot({ path: path.join(SHOTS, `gear-markets-${theme}.png`) });
      await openMarketsSettings(page);
      await dialog(page).getByRole("textbox", { name: "Add a symbol" }).fill("aapl");
      await dialog(page).getByRole("textbox", { name: "Add a symbol" }).press("Enter");
      await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(3);
      await page.screenshot({ path: path.join(SHOTS, `dialog-markets-${theme}.png`) });
      await dialog(page).getByRole("button", { name: "Save" }).click();
      await expect(dialog(page)).toHaveCount(0);
      await expect(markets(page)).toContainText("AAPL");
      await page.screenshot({ path: path.join(SHOTS, `markets-changed-${theme}.png`) });

      await openWeatherSettings(page);
      await dialog(page).getByRole("combobox", { name: "Location" }).fill("pari");
      await expect(dialog(page).getByRole("option")).toHaveCount(2);
      await page.screenshot({ path: path.join(SHOTS, `dialog-weather-${theme}.png`) });
      await dialog(page).getByRole("option", { name: "Paris, Ile-de-France, France" }).click();
      await dialog(page).getByRole("button", { name: "Save" }).click();
      await expect(weather(page).getByText("Paris, Ile-de-France, France")).toBeVisible();
      await weather(page).screenshot({ path: path.join(SHOTS, `weather-paris-${theme}.png`) });
    });
  }

  test("privacy names: the dialogs with their values masked", async ({ page }) => {
    await openApp(page, { theme: "dark" });
    await expect(tickers(page)).toHaveCount(2);
    await setPrivacy(page, "semi");
    await openWeatherSettings(page);
    await page.screenshot({ path: path.join(SHOTS, "dialog-weather-semi-masked.png") });
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await openMarketsSettings(page);
    await page.screenshot({ path: path.join(SHOTS, "dialog-markets-semi-masked.png") });
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await page.screenshot({ path: path.join(SHOTS, "overview-semi-masked.png") });
  });
});
