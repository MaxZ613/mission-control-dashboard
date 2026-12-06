import { expect, test, type Page } from "@playwright/test";
import { ports } from "../../scripts/lib.mjs";

export interface OpenOptions {
  theme?: "dark" | "light" | "system";
  accent?: "cyan" | "violet" | "emerald" | "amber";
  density?: "comfortable" | "compact";
  privacyAtLaunch?: "off" | "semi" | "full";
  /** The layout to open on (`overview`, `focus`, `markets`). */
  layout?: string;
  /**
   * Default: a size the spec set before calling openApp (`page.setViewportSize`), else 1440 × 980. (5.2 UV, VP: openApp
   * used to set 1440 × 980 whatever the spec had set, so phone-width specs that set their size first ran at desktop
   * width.)
   */
  viewport?: { width: number; height: number };
  /** Leave the layouts document on the demo server as it is (default: reset it to "nothing saved"). */
  keepSaved?: boolean;
  /** Where the app is served; default the project's Vite (`baseURL`). */
  baseUrl?: string;
}

/**
 * HC-flake: put on every call a spec makes to the demo server through Playwright's `request` / `page.request`. Those
 * contexts keep their sockets alive (a Node `http.Agent({ keepAlive: true })` per context), and uvicorn closes a socket
 * that has been idle for its `timeout_keep_alive` (5 s). A call that reuses a socket at that moment meets the close and
 * fails with "socket hang up (ECONNRESET)": openApp's PUT, then a spec's next call about 5 s later (agents-alerts'
 * `start()` takes about that long), hit it. With `Connection: close` a call's socket is closed after its answer instead
 * of going back to the pool. That only helps if EVERY call on a context carries it (a plain call leaves an idle socket
 * the next call takes, whatever its headers), so every e2e call to the demo server, GETs too, spreads this in.
 * (e2e/demo-requests.spec.ts checks all three cases.)
 */
export const ONE_SHOT = { Connection: "close" } as const;

/** s4-fix2: the demo server and the app origin of this run, from the one `ports()` helper the Playwright config and
 * `pnpm demo` use (8100 / 5173 with no env, or the slot's DEMO_PORT / VITE_PORT). A spec never hard-codes a port. */
export const DEMO_URL = `http://127.0.0.1:${String(ports().demoPort)}`;
export const APP_ORIGIN = `http://localhost:${String(ports().vitePort)}`;

/** Adds `ms` to the running test's budget for a wait the test makes on purpose; no timeout (0, as in --debug) stays none. */
export function extendTimeout(ms: number): void {
  const current = test.info().timeout;
  if (current > 0) test.setTimeout(current + ms);
}

/**
 * Opens the app with the given saved settings: it loads the page once, writes `mc.settings.v1` and the active layout to
 * `localStorage`, and reloads (so the app starts from them the way a returning user's would). Waits for the layout's
 * heading.
 */
export async function openApp(page: Page, options: OpenOptions = {}): Promise<void> {
  // Choosing a layout is saved on the demo server (shared by every spec): start each page from "nothing saved", so one
  // spec's last choice never decides the next spec's layout. (A spec that needs saved layouts puts them back after.)
  const { demoPort, vitePort } = ports();
  if (options.keepSaved !== true)
    await page.request.put(`http://127.0.0.1:${String(demoPort)}/api/layouts`, {
      headers: { Origin: `http://localhost:${String(vitePort)}`, ...ONE_SHOT },
      data: { version: 2, active: null, layouts: [] },
    });
  const size = openSize(page, options.viewport);
  await page.setViewportSize(size);
  const url = options.baseUrl ?? "/";
  await page.goto(url);
  await page.evaluate(
    ({ settings, layout }) => {
      localStorage.setItem("mc.settings.v1", JSON.stringify({ state: settings, version: 1 }));
      if (layout !== undefined)
        localStorage.setItem(
          "mc.layout-active.v1",
          JSON.stringify({ state: { activeId: layout }, version: 1 }),
        );
    },
    {
      settings: {
        theme: options.theme ?? "dark",
        accent: options.accent ?? "cyan",
        density: options.density ?? "comfortable",
        privacyAtLaunch: options.privacyAtLaunch ?? "off",
        animateNumbers: true,
      },
      layout: options.layout,
    },
  );
  await page.reload();
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  // VP: the page really is as wide as asked (a phone-width spec that silently ran at desktop width checked nothing)
  expect(await page.evaluate(() => window.innerWidth), "the page's width after openApp").toBe(size.width);
}

/** openApp's size when the spec asks for none and set none before calling it. */
export const DESKTOP_DEFAULT = { width: 1440, height: 980 } as const;

/**
 * VP: the size openApp opens at: the one passed, else the one the spec set before calling it (any size other than the
 * project's preset, which is what a fresh page has), else 1440 × 980.
 */
export function openSize(
  page: Page,
  asked: { width: number; height: number } | undefined,
): { width: number; height: number } {
  if (asked !== undefined) return asked;
  const now = page.viewportSize();
  const preset = test.info().project.use.viewport;
  const changed =
    now !== null &&
    (preset === null || preset === undefined || now.width !== preset.width || now.height !== preset.height);
  return changed ? now : DESKTOP_DEFAULT;
}

/**
 * 5.2 UV: opens the Agents page from the sidebar, or (at 720 px and below, where the sidebar is a top bar) from its
 * Menu. Specs that run at their real phone width since VP use it.
 */
export async function goToAgents(page: Page): Promise<void> {
  if ((await page.evaluate(() => window.innerWidth)) <= 720) {
    await page.getByRole("button", { name: "Menu" }).click();
    await page.getByRole("menuitem", { name: /^Agents/ }).click();
  } else
    await page
      .getByRole("navigation", { name: "Main" })
      .getByRole("button", { name: /^Agents/ })
      .click();
}

/** B6a: the sidebar's Agents entry opens the Agents page; the Agents grid preset is its "Grid layout" button. HC-app: the
 * entry opens the one chosen last, so after an earlier "Grid layout" in the same page it is the grid already. */
export async function openAgentsGrid(page: Page): Promise<void> {
  await page
    .getByRole("navigation", { name: "Main" })
    .getByRole("button", { name: /^Agents/ })
    .click();
  const grid = page.getByRole("button", { name: "Grid layout" });
  const back = page.getByRole("button", { name: "Agents page" });
  await expect(grid.or(back)).toBeVisible();
  if (await grid.isVisible()) await grid.click();
  await expect(page.getByRole("region", { name: "Needs attention" })).toBeVisible();
}

/** The connection pill (the header's `role=status`). */
export const connectionPill = (page: Page) => page.getByRole("status", { name: "Connection" });
