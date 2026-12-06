import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type APIRequestContext, type Locator, type Page } from "@playwright/test";
import { APP_ORIGIN, DEMO_URL, ONE_SHOT, openApp } from "./helpers/app";
import { expectNoPrivateText, findLeaks, setPrivacy } from "./helpers/privacy";
import { shotsDir } from "./helpers/shots";

// Stage 2, G5: settings per card. Two Markets cards show different stocks and two Weather cards different places; the
// backend fetches the union (capped at 16 symbols and 4 places); the dialog saves the card's own settings with the layout.
const SHOTS = shotsDir("fe2-g5");
const shot = (page: Page, name: string) =>
  page.screenshot({ path: path.join(SHOTS, `${name}.png`), animations: "disabled" });

const API = DEMO_URL;
const ORIGIN = APP_ORIGIN;
const headers = { Origin: ORIGIN, ...ONE_SHOT };
const EMPTY = { version: 2, active: null, layouts: [] };
const DEFAULT_MARKETS = { symbols: ["VOO", "SCHD"] };
const BOSTON = { name: "Boston, MA", latitude: 42.37, longitude: -71.11, station: "KBOS" };
const PARIS = { name: "Paris, Ile-de-France, France", latitude: 48.8534, longitude: 2.3488 };
const LONDON = { name: "London, England, United Kingdom", latitude: 51.5085, longitude: -0.1257 };
const TOKYO = { name: "Tokyo, Tokyo, Japan", latitude: 35.6895, longitude: 139.6917 };

interface Card {
  id: string;
  widget: "markets" | "weather";
  x: number;
  y?: number;
  w: number;
  settings?: unknown;
}
const markets = (id: string, x: number, symbols: string[], w = 4): Card => ({
  id,
  widget: "markets",
  x,
  w,
  settings: { symbols },
});
const weatherAt = (id: string, x: number, location: object, w = 2): Card => ({
  id,
  widget: "weather",
  x,
  w,
  settings: { location },
});

async function seed(request: APIRequestContext, cards: Card[]): Promise<void> {
  const items = cards.map((card) => ({ y: 0, h: 4, ...card }));
  const response = await request.put(`${API}/api/layouts`, {
    headers,
    data: { version: 2, active: "pair", layouts: [{ id: "pair", name: "Pair", hint: "", items }] },
  });
  expect(response.ok()).toBe(true);
}
async function savedItems(request: APIRequestContext): Promise<{ id: string; settings?: unknown }[]> {
  const body = (await (await request.get(`${API}/api/layouts`, { headers: ONE_SHOT })).json()) as {
    layouts: { id: string; items: { id: string; settings?: unknown }[] }[];
  };
  return body.layouts.find((layout) => layout.id === "pair")?.items ?? [];
}

test.afterEach(async ({ request }) => {
  await request.put(`${API}/api/layouts`, { headers, data: EMPTY });
  await request.put(`${API}/api/widget-settings/markets`, { headers, data: DEFAULT_MARKETS });
  await request.put(`${API}/api/widget-settings/weather`, { headers, data: { location: BOSTON } });
});

const cardsOf = (page: Page, title: string): Locator => page.getByRole("region", { name: title });
const rows = (card: Locator) => card.getByRole("list", { name: "Tickers" }).getByRole("listitem");
const dialog = (page: Page) => page.getByRole("dialog");
const openPair = (page: Page, options: Parameters<typeof openApp>[1] = {}) =>
  openApp(page, { keepSaved: true, layout: "pair", ...options });

test.describe("two Markets cards", () => {
  test("each shows its own stocks, and they survive a reload", async ({ page, request }) => {
    await seed(request, [markets("m1", 0, ["VOO"]), markets("m2", 4, ["AAPL", "MSFT"])]);
    await openPair(page);
    const [first, second] = [cardsOf(page, "Markets").nth(0), cardsOf(page, "Markets").nth(1)];
    await expect(rows(first)).toHaveCount(1, { timeout: 15_000 });
    await expect(first).toContainText("VOO");
    await expect(first).not.toContainText("AAPL");
    await expect(rows(second)).toHaveCount(2);
    await expect(second).toContainText("AAPL");
    await expect(second).toContainText("MSFT");
    await expect(second).not.toContainText("VOO");
    await page.reload();
    await expect(rows(cardsOf(page, "Markets").nth(1))).toHaveCount(2, { timeout: 15_000 });
    await expect(cardsOf(page, "Markets").nth(0)).toContainText("VOO");
    await expect(cardsOf(page, "Markets").nth(0)).not.toContainText("SCHD");
    // the backend fetched the union of both cards (plus the default)
    const body = (await (await request.get(`${API}/api/finance`, { headers: ONE_SHOT })).json()) as {
      tickers: object;
      capped: string[];
    };
    expect(Object.keys(body.tickers).sort()).toEqual(["AAPL", "MSFT", "SCHD", "VOO"]);
    expect(body.capped).toEqual([]);
    await shot(page, "two-markets-dark");
  });

  test("the gear on one card changes that card only, and 'Set as default for new cards' also saves the default", async ({
    page,
    request,
  }) => {
    await seed(request, [markets("m1", 0, ["VOO"]), markets("m2", 4, ["AAPL"])]);
    await openPair(page);
    const second = cardsOf(page, "Markets").nth(1);
    await expect(rows(second)).toHaveCount(1, { timeout: 15_000 });
    await second.getByRole("button", { name: "Markets settings" }).click();
    await expect(dialog(page)).toContainText("Applies to this card only");
    await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(1);
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).fill("goog");
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).press("Enter");
    await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(2);
    await dialog(page).getByRole("checkbox", { name: "Set as default for new cards" }).check();
    await shot(page, "dialog-card-dark");
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(second).toContainText("GOOG", { timeout: 15_000 });
    await expect(cardsOf(page, "Markets").nth(0)).not.toContainText("GOOG");
    const items = await savedItems(request);
    expect(items.map((item) => item.settings)).toEqual([{ symbols: ["VOO"] }, { symbols: ["AAPL", "GOOG"] }]);
    const settings = (await (
      await request.get(`${API}/api/widget-settings`, { headers: ONE_SHOT })
    ).json()) as {
      settings: { markets: unknown };
    };
    expect(settings.settings.markets).toEqual({ symbols: ["AAPL", "GOOG"] });
    await page.reload();
    await expect(cardsOf(page, "Markets").nth(1)).toContainText("GOOG", { timeout: 15_000 });
  });

  test("a second card added in edit mode starts from the default, takes its own stocks, and Done saves both", async ({
    page,
    request,
  }) => {
    await openApp(page);
    await expect(rows(cardsOf(page, "Markets"))).toHaveCount(2, { timeout: 15_000 });
    await page.getByRole("button", { name: "Edit layout" }).click();
    await page.getByRole("button", { name: "Add widget" }).click();
    await page
      .getByRole("dialog", { name: "Add a widget" })
      .getByRole("button", { name: /Markets/ })
      .click();
    await expect(page.locator('[data-widget="markets"]')).toHaveCount(2);
    const added = cardsOf(page, "Markets").nth(1);
    await added.getByRole("button", { name: "Markets settings" }).click();
    await expect(dialog(page).getByRole("list", { name: "Symbols" }).getByRole("listitem")).toHaveCount(2); // the default
    await dialog(page).getByRole("button", { name: "Remove SCHD" }).click();
    await dialog(page).getByRole("button", { name: "Remove VOO" }).click();
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).fill("nvda");
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).press("Enter");
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    // nothing is saved until Done
    expect(
      (await (await request.get(`${API}/api/layouts`, { headers: ONE_SHOT })).json()) as {
        layouts: unknown[];
      },
    ).toEqual(EMPTY);
    await page.getByRole("button", { name: "Done" }).click();
    await expect(page.getByRole("button", { name: "Done" })).toHaveCount(0);
    await page.reload();
    await expect(page.locator('[data-widget="markets"]')).toHaveCount(2);
    // web-first: a card shows its symbols once the backend has fetched them (a new symbol takes a moment under load)
    await expect(cardsOf(page, "Markets").filter({ hasText: "NVDA" })).toHaveCount(1, { timeout: 20_000 });
    await expect(cardsOf(page, "Markets").filter({ hasText: /VOO/ }).filter({ hasText: /SCHD/ })).toHaveCount(
      1,
      {
        timeout: 20_000,
      },
    );
  });

  test("the first save writes the type-level settings into the cards (the migration), and nothing is written before", async ({
    page,
    request,
  }) => {
    // a stage 1 layout: Markets and Weather cards with no settings of their own
    const items = [
      { id: "m1", widget: "markets", x: 0, y: 0, w: 4, h: 4 },
      { id: "w1", widget: "weather", x: 4, y: 0, w: 3, h: 4 },
    ];
    await request.put(`${API}/api/layouts`, {
      headers,
      data: { version: 2, active: "pair", layouts: [{ id: "pair", name: "Pair", hint: "", items }] },
    });
    await request.put(`${API}/api/widget-settings/markets`, { headers, data: { symbols: ["AAPL", "MSFT"] } });
    await openPair(page);
    await expect(rows(cardsOf(page, "Markets"))).toHaveCount(2, { timeout: 15_000 });
    await expect(cardsOf(page, "Markets")).toContainText("AAPL"); // the card follows the type-level settings
    expect(await savedItems(request)).toEqual(items); // opening the app wrote nothing
    // a save of something else (a rename through the sidebar's menu is another spec's business: a settings change is enough)
    await cardsOf(page, "Weather").getByRole("button", { name: "Weather settings" }).click();
    await dialog(page).getByRole("checkbox", { name: "Set as default for new cards" }).check();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect
      .poll(async () => (await savedItems(request)).map((item) => item.settings), { timeout: 10_000 })
      .toEqual([{ symbols: ["AAPL", "MSFT"] }, { location: BOSTON }]);
  });
});

test.describe("two Weather cards", () => {
  test("each shows its own place, with its own station, and they survive a reload", async ({
    page,
    request,
  }) => {
    await seed(request, [weatherAt("w1", 0, BOSTON, 3), weatherAt("w2", 3, PARIS, 3)]);
    await openPair(page);
    const [first, second] = [cardsOf(page, "Weather").nth(0), cardsOf(page, "Weather").nth(1)];
    await expect(first).toContainText("Boston, MA", { timeout: 15_000 });
    await expect(second).toContainText("Paris, Ile-de-France, France", { timeout: 15_000 });
    await expect(second).toContainText("LFPG");
    await expect(first).toContainText("KBOS");
    const temperature = async (card: Locator) =>
      (await card.locator('[class*="temp-value"]').textContent()) ?? "";
    expect(await temperature(first)).not.toBe(await temperature(second));
    await page.reload();
    await expect(cardsOf(page, "Weather").nth(1)).toContainText("Paris", { timeout: 15_000 });
    await expect(cardsOf(page, "Weather").nth(0)).toContainText("Boston");
    const body = (await (await request.get(`${API}/api/weather`, { headers: ONE_SHOT })).json()) as {
      locations: Record<string, unknown>;
      default: string;
      temperature: number;
    };
    expect(Object.keys(body.locations).sort()).toEqual(["4237_-7111", "4885_235"]);
    expect(body.default).toBe("4237_-7111");
    await shot(page, "two-weather-dark");
  });

  test("picking a place in one card's dialog changes that card only", async ({ page, request }) => {
    await seed(request, [weatherAt("w1", 0, BOSTON, 3), weatherAt("w2", 3, BOSTON, 3)]);
    await openPair(page);
    await expect(cardsOf(page, "Weather").nth(1)).toContainText("KBOS", { timeout: 15_000 });
    await cardsOf(page, "Weather").nth(1).getByRole("button", { name: "Weather settings" }).click();
    await dialog(page).getByRole("combobox", { name: "Location" }).fill("lond");
    await dialog(page).getByRole("option", { name: "London, England, United Kingdom" }).click();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(cardsOf(page, "Weather").nth(1)).toContainText("London", { timeout: 15_000 });
    await expect(cardsOf(page, "Weather").nth(1)).toContainText("EGLL");
    await expect(cardsOf(page, "Weather").nth(0)).toContainText("Boston, MA");
  });
});

test.describe("the caps", () => {
  const many = (prefix: string) => Array.from({ length: 8 }, (_, n) => `${prefix}${String(n + 1)}`);

  test("the dialog refuses a change past 16 symbols, with a message, and nothing is saved", async ({
    page,
    request,
  }) => {
    await seed(request, [markets("m1", 0, many("A")), markets("m2", 4, many("B")), markets("m3", 8, ["A1"])]);
    await openPair(page);
    const third = cardsOf(page, "Markets").nth(2);
    await expect(rows(third)).toHaveCount(1, { timeout: 15_000 });
    await third.getByRole("button", { name: "Markets settings" }).click();
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).fill("aapl");
    await dialog(page).getByRole("textbox", { name: "Add a symbol" }).press("Enter");
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page).getByRole("alert")).toContainText("at most 16 different symbols");
    await expect(dialog(page)).toBeVisible();
    await shot(page, "cap-message-markets-dark");
    expect((await savedItems(request)).map((item) => item.settings)).toEqual([
      { symbols: many("A") },
      { symbols: many("B") },
      { symbols: ["A1"] },
    ]);
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
    await expect(dialog(page)).toHaveCount(0);
  });

  test("the dialog refuses a fifth place", async ({ page, request }) => {
    await seed(request, [
      weatherAt("w1", 0, BOSTON),
      weatherAt("w2", 2, PARIS),
      weatherAt("w3", 4, LONDON),
      weatherAt("w4", 6, TOKYO),
      weatherAt("w5", 8, BOSTON),
    ]);
    await openPair(page);
    await expect(cardsOf(page, "Weather").nth(3)).toContainText("Tokyo", { timeout: 15_000 });
    await cardsOf(page, "Weather").nth(4).getByRole("button", { name: "Weather settings" }).click();
    await dialog(page).getByRole("combobox", { name: "Location" }).fill("reyk");
    await dialog(page)
      .getByRole("option", { name: /Reykjavik/ })
      .click();
    await dialog(page).getByRole("button", { name: "Save" }).click();
    await expect(dialog(page).getByRole("alert")).toContainText("at most 4 different places");
    await shot(page, "cap-message-weather-dark");
    await dialog(page).getByRole("button", { name: "Cancel" }).click();
  });

  test("the backend caps too: a layout saved past 16 symbols is fetched in part, and the card says so", async ({
    page,
    request,
  }) => {
    // a client that skips the dialog's check (another version, a hand edit): the backend still bounds what it fetches
    await seed(request, [
      markets("m1", 0, many("A")),
      markets("m2", 4, many("B")),
      markets("m3", 8, ["ZEBRA"]),
    ]);
    await openPair(page);
    const third = cardsOf(page, "Markets").nth(2);
    await expect(third.getByRole("note")).toContainText("Not tracked: too many symbols", { timeout: 15_000 });
    await expect(rows(third)).toHaveCount(0);
    await expect(cardsOf(page, "Markets").nth(0).getByRole("note")).toHaveCount(0);
    await expect
      .poll(
        async () => {
          const body = (await (await request.get(`${API}/api/finance`, { headers: ONE_SHOT })).json()) as {
            tickers: object;
            capped: string[];
          };
          return [Object.keys(body.tickers).length, body.capped];
        },
        { timeout: 15_000 },
      )
      .toEqual([16, ["ZEBRA"]]);
    await shot(page, "not-tracked-dark");
  });
});

test.describe("privacy and accessibility with two cards", () => {
  for (const level of ["semi", "full"] as const) {
    test(`two Markets and two Weather cards at ${level}: no symbol, place or station anywhere`, async ({
      page,
      request,
    }) => {
      await seed(request, [
        markets("m1", 0, ["VOO"], 3),
        markets("m2", 3, ["NVDA", "AMD"], 3),
        weatherAt("w1", 6, BOSTON, 3),
        weatherAt("w2", 9, PARIS, 3),
      ]);
      await openPair(page);
      await expect(cardsOf(page, "Weather").nth(1).locator('[class*="temp-value"]')).toBeVisible({
        timeout: 15_000,
      });
      await expect(rows(cardsOf(page, "Markets").nth(1))).toHaveCount(2, { timeout: 15_000 });
      await setPrivacy(page, level);
      await expectNoPrivateText(page, level);
      expect(
        await findLeaks(page, ["NVDA", "AMD", "Paris", "Boston", "KBOS", "LFPG", "Ile-de-France"]),
      ).toEqual([]);
      await shot(page, `two-cards-${level}`);
      // the settings dialog of a card is masked too
      await cardsOf(page, "Markets").nth(1).getByRole("button", { name: "Markets settings" }).click();
      await expect(dialog(page).getByRole("button", { name: "Show values" })).toBeVisible();
      expect(await findLeaks(page, ["NVDA", "AMD"])).toEqual([]);
      await dialog(page).getByRole("button", { name: "Cancel" }).click();
    });
  }

  test("the card dialog and the not-tracked note have nothing serious or critical (axe)", async ({
    page,
    request,
  }) => {
    await seed(request, [markets("m1", 0, ["VOO"]), markets("m2", 4, ["AAPL"])]);
    await openPair(page);
    await expect(rows(cardsOf(page, "Markets").nth(1))).toHaveCount(1, { timeout: 15_000 });
    await cardsOf(page, "Markets").nth(1).getByRole("button", { name: "Markets settings" }).click();
    await expect(dialog(page).getByRole("checkbox", { name: "Set as default for new cards" })).toBeVisible();
    const results = await new AxeBuilder({ page }).analyze();
    const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  });

  test("light theme screenshot of two cards", async ({ page, request }) => {
    await seed(request, [
      markets("m1", 0, ["VOO"], 3),
      markets("m2", 3, ["NVDA", "AMD"], 3),
      weatherAt("w1", 6, BOSTON, 3),
      weatherAt("w2", 9, PARIS, 3),
    ]);
    await openPair(page, { theme: "light" });
    await expect(rows(cardsOf(page, "Markets").nth(1))).toHaveCount(2, { timeout: 15_000 });
    await expect(cardsOf(page, "Weather").nth(1)).toContainText("Paris", { timeout: 15_000 });
    await shot(page, "two-cards-light");
  });
});
