import path from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { connectionPill, openApp } from "./helpers/app";
import { expectNoPrivateText, setPrivacy } from "./helpers/privacy";
import { startStack, type Stack } from "./helpers/servers";
import { openSettingsTab, type SettingsTabName } from "./helpers/settings";
import { shotsDir } from "./helpers/shots";

const SHOTS = shotsDir("fe1-04");
const SETTINGS_TABS: SettingsTabName[] = [
  "General",
  "Data sources",
  "Agents",
  "Notifications",
  "Launch & approvals",
];
const LAYOUTS = [
  { id: "overview", name: "Overview", panels: 8, first: /system/i }, // W0 removed GCP usage; wi-c added Git
  { id: "focus", name: "Focus", panels: 4, first: /deadline/i },
  { id: "markets", name: "Markets", panels: 3, first: /markets/i },
] as const;

const html = (page: Page) => page.locator("html");
const privacyButton = (page: Page) => page.getByRole("button", { name: /^Privacy:/ });
/** The shell is up and the first health answer is in (the pill has left "Connecting…"). */
const live = (page: Page) => expect(connectionPill(page)).toHaveText("All sources live");

test.describe("layouts", () => {
  test("switching layouts changes the heading and which panels show", async ({ page }) => {
    await openApp(page);
    for (const layout of LAYOUTS) {
      await page
        .getByRole("navigation", { name: "Main" })
        .getByRole("button", { name: layout.name, exact: true })
        .click();
      await expect(page.getByRole("heading", { level: 1, name: layout.name })).toBeVisible();
      await expect(page.getByRole("region")).toHaveCount(layout.panels);
      await expect(page.getByRole("region").first()).toHaveAccessibleName(layout.first);
    }
    // The choice is remembered across a reload.
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "Markets" })).toBeVisible();
  });

  // Stage 3 (A3) made the Agents entry real: it opens the Agents preset (it was a greyed-out "Stage 3" placeholder).
  test("Agents opens the Agents preset, and Settings opens the settings view", async ({ page }) => {
    await openApp(page);
    const agents = page.getByRole("navigation", { name: "Main" }).getByRole("button", { name: /^Agents/ });
    await expect(agents).toBeEnabled();
    await expect(page.getByText("Stage 3")).toHaveCount(0);
    await agents.click();
    await expect(page.getByRole("heading", { level: 1, name: "Agents" })).toBeVisible();
    await openSettingsTab(page, "Data sources");
    await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
    await expect(page.getByRole("region", { name: "Data sources" }).getByRole("listitem")).toHaveCount(6); // W0: no GCP; wi-c: git (six sources)
    await expect(page.getByRole("region", { name: "Data sources" }).getByText("Live")).toHaveCount(6); // W0: no GCP; wi-c: git (six sources)
  });
});

test.describe("settings and privacy", () => {
  test("settings survive a reload, and the privacy level does not (it resets to the launch level)", async ({
    page,
  }) => {
    await openApp(page);
    await openSettingsTab(page, "General");
    await page.getByRole("radiogroup", { name: "Theme" }).getByRole("radio", { name: "Light" }).click();
    await page.getByRole("radiogroup", { name: "Accent" }).getByRole("radio", { name: "Violet" }).click();
    await page.getByRole("radiogroup", { name: "Density" }).getByRole("radio", { name: "Compact" }).click();
    await page.getByRole("switch", { name: "Animations" }).click();
    await expect(html(page)).toHaveAttribute("data-theme", "light");
    await expect(html(page)).toHaveAttribute("data-accent", "violet");
    await expect(html(page)).toHaveAttribute("data-density", "compact");

    await page.getByRole("button", { name: "Markets", exact: true }).click();
    await setPrivacy(page, "full");
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "Markets" })).toBeVisible();
    await expect(html(page)).toHaveAttribute("data-theme", "light");
    await expect(html(page)).toHaveAttribute("data-accent", "violet");
    await expect(html(page)).toHaveAttribute("data-density", "compact");
    await expect(privacyButton(page)).toHaveText("Privacy: off"); // not remembered
    await openSettingsTab(page, "General");
    await expect(page.getByRole("switch", { name: "Animations" })).not.toBeChecked();

    // "Privacy at launch" is what a reload starts at, and the level itself is still never stored.
    await page
      .getByRole("radiogroup", { name: "Privacy at launch" })
      .getByRole("radio", { name: "Semi" })
      .click();
    await page.reload();
    await page.getByRole("button", { name: "Overview", exact: true }).click();
    await expect(privacyButton(page)).toHaveText("Privacy: semi");
    const stored = await page.evaluate(() => localStorage.getItem("mc.settings.v1") ?? "");
    expect(JSON.parse(stored)).toEqual({
      state: {
        theme: "light",
        accent: "violet",
        density: "compact",
        privacyAtLaunch: "semi",
        animateNumbers: false,
        // Stage 3 A4: the notification switches, at their defaults (the field has a zod .catch default, no version bump)
        notifications: {
          enabled: true,
          approval: true,
          input: true,
          failed: true,
          finished: true,
          stuck: true,
          cost: true, // B7: the cost-rate alert switch
          request: true, // B8c: the launch request switch
        }, // B4
      },
      version: 1,
    });
  });

  test("the P key and the header button both cycle privacy off → semi → full → off", async ({ page }) => {
    await openApp(page);
    await expect(privacyButton(page)).toHaveText("Privacy: off");
    await expect(privacyButton(page)).toHaveAttribute("aria-pressed", "false");
    await page.keyboard.press("p");
    await expect(privacyButton(page)).toHaveText("Privacy: semi");
    await expect(privacyButton(page)).toHaveAttribute("aria-pressed", "true");
    await privacyButton(page).click();
    await expect(privacyButton(page)).toHaveText("Privacy: full");
    await page.keyboard.press("Shift+P");
    await expect(privacyButton(page)).toHaveText("Privacy: off");
    await page.keyboard.press("Control+p"); // not ours
    await expect(privacyButton(page)).toHaveText("Privacy: off");
  });

  test("the header theme button switches dark and light", async ({ page }) => {
    await openApp(page);
    await page.getByRole("button", { name: "Switch to light theme" }).click();
    await expect(html(page)).toHaveAttribute("data-theme", "light");
    await page.getByRole("button", { name: "Switch to dark theme" }).click();
    await expect(html(page)).toHaveAttribute("data-theme", "dark");
  });

  test("the privacy scan finds none of the demo's private strings at semi and full, on every layout", async ({
    page,
  }) => {
    await openApp(page);
    await live(page);
    for (const layout of LAYOUTS) {
      await page.getByRole("button", { name: layout.name, exact: true }).click();
      for (const level of ["off", "semi", "full"] as const) {
        await setPrivacy(page, level);
        await expectNoPrivateText(page, level);
      }
    }
    // The settings view too (its source list names the finance symbols).
    await page.getByRole("button", { name: "Overview", exact: true }).click();
    for (const level of ["semi", "full", "off"] as const) {
      await setPrivacy(page, level);
      await openSettingsTab(page, "Data sources");
      await expect(page.getByRole("region", { name: "Data sources" }).getByText("Live")).toHaveCount(6);
      await expectNoPrivateText(page, level);
      await page.getByRole("button", { name: "Overview", exact: true }).click();
    }
  });

  test("at 720 px every panel is full width, and at 1100 px the medium spans pair up", async ({ page }) => {
    await openApp(page, { viewport: { width: 720, height: 900 } });
    const widths = async () =>
      await page
        .getByRole("region")
        .evaluateAll((els) => els.map((el) => Math.round(el.getBoundingClientRect().width)));
    // Widths that differ by a pixel (half-pixel columns rounded two ways) are the same width.
    const distinct = (list: number[]) =>
      [...list].sort((a, b) => a - b).filter((w, i, all) => i === 0 || w - (all[i - 1] ?? 0) > 2).length;
    const phone = await widths();
    expect(distinct(phone)).toBe(1);
    await page.setViewportSize({ width: 1100, height: 900 });
    // the grid learns its new width from a ResizeObserver, a frame after the window changes: wait for the two columns (and for the glide to end)
    await expect.poll(async () => distinct(await widths())).toBe(2);
    // one column's width and both columns' (polled: the cards glide to their new places for about 340 ms, and a read in
    // the middle of the glide sees widths in between)
    await expect
      .poll(async () => {
        const narrow = await widths();
        return distinct(narrow) <= 2 && Math.max(...narrow) > Math.min(...narrow);
      })
      .toBe(true);
  });
});

test.describe("accessibility", () => {
  for (const theme of ["dark", "light"] as const) {
    for (const view of [...LAYOUTS.map((l) => l.name), "Settings"]) {
      test(`axe finds nothing serious or critical on ${view} (${theme})`, async ({ page }) => {
        await openApp(page, { theme });
        await page.getByRole("button", { name: view, exact: true }).click();
        await expect(page.getByRole("heading", { level: 1, name: view })).toBeVisible();
        const check = async (where: string) => {
          const results = await new AxeBuilder({ page }).analyze();
          const bad = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical");
          expect(
            bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`),
            where,
          ).toEqual([]);
        };
        if (view === "Settings") {
          // s4-ui: Settings is in tabs; every tab is checked (before, every card was on the one page)
          for (const tab of SETTINGS_TABS) {
            await openSettingsTab(page, tab);
            if (tab === "Data sources")
              await expect(page.getByRole("region", { name: "Data sources" }).getByText("Live")).toHaveCount(
                6, // W0: no GCP; wi-c: git (six sources)
              );
            await check(tab);
          }
        } else {
          await live(page);
          await check(view);
        }
      });
    }
  }

  async function focusRing(page: Page) {
    return page.evaluate(() => {
      const el = document.activeElement;
      if (el === null || el === document.body) return null;
      const style = getComputedStyle(el);
      return {
        // the name as assistive tech reads it: the aria-label, else the text outside aria-hidden parts (the Agents
        // entry's visible "Agents" and badge are hidden; a visually hidden text names it)
        name:
          el.getAttribute("aria-label") ??
          (() => {
            const copy = el.cloneNode(true) as Element;
            for (const hidden of copy.querySelectorAll("[aria-hidden=true]")) hidden.remove();
            return copy.textContent.trim();
          })(),
        style: style.outlineStyle,
        width: parseFloat(style.outlineWidth),
        // The Radix switch and radios draw their ring on the control or its wrapper: same rule, same width.
      };
    });
  }

  test("keyboard only: Tab reaches the sidebar, the header and Settings, each with a visible focus ring", async ({
    page,
  }) => {
    await openApp(page);
    const seen: string[] = [];
    for (let i = 0; i < 12; i++) {
      await page.keyboard.press("Tab");
      const ring = await focusRing(page);
      expect(ring, `focus after Tab ${String(i + 1)}`).not.toBeNull();
      expect(ring?.style).toBe("solid");
      expect(ring?.width).toBeGreaterThanOrEqual(2);
      seen.push(ring?.name ?? "");
    }
    expect(seen).toEqual([
      "Overview",
      "Options for Overview", // the ⋯ menu of each layout is a tab stop (stage 2, G4)
      "Focus",
      "Options for Focus",
      "Markets",
      "Options for Markets",
      "New layout",
      "Agents, 3 need attention", // stage 3: the Agents entry is a real tab stop, named with its badge count
      "Settings",
      "Edit layout",
      "Privacy: off",
      "Switch to light theme",
    ]);

    // Activate Settings from the keyboard, then Tab through its controls. (s4-ui: the tab list comes first, one tab stop
    // on the chosen tab, General on a fresh start; Tab from it reaches the General panel's controls.)
    await page.getByRole("button", { name: "Settings", exact: true }).focus();
    await page.keyboard.press("Enter");
    await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
    const controls: string[] = [];
    for (let i = 0; i < 6; i++) {
      await page.keyboard.press("Tab");
      const ring = await page.evaluate(() => {
        const el = document.activeElement as HTMLElement;
        const group = el.closest("[role=radiogroup]")?.getAttribute("aria-label");
        const style = getComputedStyle(el);
        const tab = el.getAttribute("role") === "tab" ? el.textContent : null;
        return {
          name: group ?? el.getAttribute("aria-label") ?? tab ?? "",
          role: el.getAttribute("role"),
          style: style.outlineStyle,
          width: parseFloat(style.outlineWidth),
        };
      });
      expect(ring.style, `outline of ${ring.name}`).toBe("solid");
      expect(ring.width).toBeGreaterThanOrEqual(2);
      controls.push(ring.name);
    }
    expect(controls.slice(0, 5)).toEqual(["General", "Theme", "Accent", "Density", "Privacy at launch"]);
    await expect(page.getByRole("switch", { name: "Animations" })).toBeFocused();
  });

  test("arrow keys inside a group select (a radio group), and Tab leaves it", async ({ page }) => {
    await openApp(page);
    await openSettingsTab(page, "General");
    await page.getByRole("radiogroup", { name: "Theme" }).getByRole("radio", { name: "Dark" }).focus();
    await page.keyboard.press("ArrowRight");
    await expect(html(page)).toHaveAttribute("data-theme", "light");
    await expect(page.getByRole("radio", { name: "Light" })).toBeFocused();
  });
});

test.describe("the connection pill", () => {
  test("is green 'All sources live' against the demo server (scenario ok), through CORS", async ({
    page,
  }) => {
    await openApp(page);
    await expect(connectionPill(page)).toHaveText("All sources live");
    await expect(connectionPill(page)).toHaveAttribute("data-tone", "ok");
  });

  test.describe("against a demo server in scenario stale", () => {
    let stack: Stack;
    test.beforeAll(async () => {
      stack = await startStack("stale"); // its own demo server and Vite on free ports; stopped in afterAll
    });
    test.afterAll(async () => {
      await stack.stop();
    });

    test("is amber 'N sources stale'", async ({ page }) => {
      await openApp(page, { baseUrl: stack.url });
      // The stale scenario lets every source succeed once, then fail: the pill turns amber after the next refresh
      // (5 s) and health poll (5 s).
      await expect(connectionPill(page)).toHaveText(/^[1-6] sources? stale$/, { timeout: 30_000 });
      await expect(connectionPill(page)).toHaveAttribute("data-tone", "warn");
      await openSettingsTab(page, "Data sources");
      await expect(
        page.getByRole("region", { name: "Data sources" }).getByText("Stale").first(),
      ).toBeVisible();
    });
  });
});

test.describe("screenshots", () => {
  for (const theme of ["dark", "light"] as const) {
    for (const layout of LAYOUTS) {
      test(`${layout.name} at 1440 (${theme})`, async ({ page }) => {
        await openApp(page, { theme, layout: layout.id });
        await live(page);
        await page.screenshot({
          path: path.join(SHOTS, `${layout.id}-1440-${theme}.png`),
          animations: "disabled",
        });
      });
    }
    test(`Settings at 1440 (${theme})`, async ({ page }) => {
      await openApp(page, { theme });
      await openSettingsTab(page, "Data sources");
      await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
      await expect(page.getByRole("region", { name: "Data sources" }).getByText("Live")).toHaveCount(6);
      await page.screenshot({ path: path.join(SHOTS, `settings-1440-${theme}.png`), animations: "disabled" });
    });
  }

  for (const width of [1100, 720]) {
    test(`Overview at ${String(width)} (dark)`, async ({ page }) => {
      await openApp(page, { viewport: { width, height: 900 } });
      await live(page);
      await page.screenshot({
        path: path.join(SHOTS, `overview-${String(width)}-dark.png`),
        fullPage: true,
        animations: "disabled",
      });
    });
  }
});
